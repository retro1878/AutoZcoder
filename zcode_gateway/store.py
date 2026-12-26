"""Persistence: SQLite usage ledger + JSONL exchange capture (Phase-1 shape)."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            REAL    NOT NULL,
    account_id    TEXT,
    client_key    TEXT,
    dialect       TEXT,
    model         TEXT,
    variant       TEXT,
    stream        INTEGER,
    status        INTEGER,
    duration_ms   REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens  INTEGER,
    error_code    TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage(ts);
CREATE INDEX IF NOT EXISTS idx_usage_account ON usage(account_id);
CREATE INDEX IF NOT EXISTS idx_usage_model ON usage(model);
-- successful durations by time: the latency reports (overview, /metrics)
-- rank exactly these rows, so they walk this index instead of the table
CREATE INDEX IF NOT EXISTS idx_usage_duration ON usage(ts, duration_ms)
    WHERE status = 200 AND duration_ms >= 0;
"""


def _latency_percentiles(values: list, fractions=(("p50", .50), ("p95", .95), ("p99", .99))) -> dict:
    """Nearest-rank percentiles of sorted durations — one convention for
    every latency report, so two screens never disagree on one ledger."""
    out = {"samples": len(values)}
    for key, fraction in fractions:
        out[key] = round(values[_nearest_rank(len(values), fraction)], 1) if values else None
    return out


def _nearest_rank(n: int, fraction: float) -> int:
    """Rank of a nearest-rank percentile among `n` sorted samples: the one
    formula behind `_latency_percentiles` and `Store._latency`, so the
    in-memory and the SQL-side reader agree on the same ledger."""
    return max(0, math.ceil(n * fraction) - 1) if n else 0


class _Snapshot:
    """The report lock held across one read transaction on the report
    connection: `BEGIN` (deferred) so the first read pins a snapshot, then
    COMMIT. Reports queue with each other here; nothing takes the writer's
    lock, and nothing is written."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.Lock) -> None:
        self._conn = conn
        self._lock = lock

    def __enter__(self) -> sqlite3.Connection:
        self._lock.acquire()
        try:
            self._conn.execute("BEGIN")
        except BaseException:
            self._lock.release()
            raise
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self._conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
        finally:
            self._lock.release()


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        # WAL: the request path commits one row per request; with the default
        # journal every commit fsyncs and blocks readers. WAL keeps commits
        # cheap and lets /metrics summaries read without stalling writes.
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            pass  # e.g. a WAL-less network filesystem; keep the default journal
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        # Reports read on their own connection. WAL lets one reader run beside
        # the writer, so an all-history overview never holds the lock that
        # `record()` needs: a usage write no longer waits behind a report.
        # The dashboard polls several reports at once, so the one report
        # connection has its own lock: reports take turns with each other,
        # never with the writer. query_only makes it read-only at the engine.
        self._read_lock = threading.Lock()
        self._read = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._read.execute("PRAGMA query_only=ON")
        # A query_only connection cannot create the temp file a large sort or
        # GROUP BY spills to (SQLITE_CANTOPEN, seen at 60k rows on by_client_key
        # and the 30d/all overview): keep sorts in memory and give the reports a
        # page cache that fits the ledger
        self._read.execute("PRAGMA temp_store=MEMORY")
        self._read.execute("PRAGMA cache_size=-65536")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
        with self._read_lock:
            self._read.close()

    def _report(self):
        """Context manager: the report lock and one consistent read snapshot
        on the report connection — never the writer's lock."""
        return _Snapshot(self._read, self._read_lock)

    _COLS = ("ts", "account_id", "client_key", "dialect", "model", "variant",
             "stream", "status", "duration_ms", "prompt_tokens",
             "completion_tokens", "total_tokens", "error_code")

    def record(self, **row: Any) -> None:
        row.setdefault("ts", time.time())
        cols = self._COLS
        unknown = set(row) - set(cols)
        if unknown:
            # a typo'd column used to be silently dropped; say so
            raise TypeError(f"unknown usage column(s): {sorted(unknown)}")
        values = [row.get(c) for c in cols]
        with self._lock:
            self._conn.execute(
                f"INSERT INTO usage ({','.join(cols)}) "
                f"VALUES ({','.join('?' for _ in cols)})",
                values,
            )
            self._conn.commit()

    # ------------------------------------------------------------------ #

    def summary(self, since_seconds: int | None = None) -> dict:
        where = ""
        params: tuple = ()
        if since_seconds:
            where = "WHERE ts >= ?"
            params = (time.time() - since_seconds,)
        with self._report() as conn:
            cur = conn.execute(
                f"""SELECT COUNT(*), SUM(total_tokens), SUM(prompt_tokens),
                           SUM(completion_tokens),
                           AVG(duration_ms),
                           SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END),
                           SUM(CASE WHEN status = 402 THEN 1 ELSE 0 END),
                           SUM(CASE WHEN status = 429 THEN 1 ELSE 0 END)
                    FROM usage {where}""", params)
            row = cur.fetchone()

            # INDEXED BY idx_usage_ts: within a time window the planner picks
            # the narrow account/model index and fetches every row to test ts
            # — a full-table walk per GROUP BY, 2.5 s at 80k rows, and this
            # feeds /metrics. The ts index is the right one for a ts window.
            hint = "INDEXED BY idx_usage_ts " if since_seconds else ""
            by_model = conn.execute(
                f"""SELECT model, COUNT(*), SUM(total_tokens)
                    FROM usage {hint}{where} GROUP BY model ORDER BY COUNT(*) DESC""",
                params).fetchall()
            by_account = conn.execute(
                f"""SELECT account_id, COUNT(*), SUM(total_tokens)
                    FROM usage {hint}{where} GROUP BY account_id ORDER BY COUNT(*) DESC""",
                params).fetchall()

        return {
            "requests": row[0] or 0,
            "total_tokens": row[1] or 0,
            "prompt_tokens": row[2] or 0,
            "completion_tokens": row[3] or 0,
            "avg_duration_ms": round(row[4], 1) if row[4] else 0,
            "ok": row[5] or 0,
            "insufficient_credits": row[6] or 0,
            "rate_limited": row[7] or 0,
            "by_model": [
                {"model": m, "requests": c, "tokens": t or 0} for m, c, t in by_model
            ],
            "by_account": [
                {"account_id": a, "requests": c, "tokens": t or 0}
                for a, c, t in by_account
            ],
        }

    def daily_buckets(self, days: int = 14) -> list[dict]:
        '''Per-day request/token counts for the usage dashboard.

        Grouped by SQLite on the local calendar day (the label the old Python
        loop built with strftime), so one row per day/model/status crosses
        into Python instead of every request of the window.'''
        import datetime as _dt
        since = time.time() - days * 86400
        try:
            with self._report() as conn:
                rows = conn.execute(
                    '''SELECT strftime('%m-%d', ts, 'unixepoch', 'localtime') AS day,
                              model, status, COUNT(*), COALESCE(SUM(total_tokens), 0), MIN(ts)
                       FROM usage WHERE ts >= ?
                       GROUP BY day, model, status ORDER BY MIN(ts)''', (since,)).fetchall()
        except Exception:
            return []
        buckets: dict[str, dict] = {}
        for day, model, status, count, tokens, _first in rows:
            b = buckets.setdefault(day, {'day': day, 'requests': 0,
                                         'ok': 0, 'tokens': 0, 'models': {}})
            b['requests'] += count
            if status == 200:
                b['ok'] += count
            b['tokens'] += tokens
            b['models'][model] = b['models'].get(model, 0) + count
        out = []
        for i in range(days - 1, -1, -1):
            day = (_dt.datetime.now() - _dt.timedelta(days=i)).strftime('%m-%d')
            b = buckets.get(day, {'day': day, 'requests': 0, 'ok': 0,
                                  'tokens': 0, 'models': {}})
            b['models'] = sorted(b['models'].items(), key=lambda kv: -kv[1])[:5]
            out.append(b)
        return out

    # ------------------------------------------------------------------ #
    # analytics (pro dashboard)
    # ------------------------------------------------------------------ #

    def hourly_series(self, hours: int = 24) -> list[dict]:
        '''Per-hour requests/tokens/errors for the analytics chart.

        Grouped by SQLite on the local clock hour, the label the old Python
        loop built with strftime.'''
        import datetime as _dt
        since = time.time() - hours * 3600
        with self._report() as conn:
            rows = conn.execute(
                '''SELECT strftime('%m-%d %H:00', ts, 'unixepoch', 'localtime') AS hr,
                          status, COUNT(*), COALESCE(SUM(total_tokens), 0)
                   FROM usage WHERE ts >= ? GROUP BY hr, status''', (since,)).fetchall()
        buckets: dict[str, dict] = {}
        for hr, status, count, tokens in rows:
            b = buckets.setdefault(hr, {'hour': hr, 'requests': 0, 'ok': 0,
                                        'errors': 0, 'tokens': 0})
            b['requests'] += count
            if status == 200:
                b['ok'] += count
            else:
                b['errors'] += count
            b['tokens'] += tokens
        out = []
        now = _dt.datetime.now()
        for i in range(hours - 1, -1, -1):
            hr = (now - _dt.timedelta(hours=i)).strftime('%m-%d %H:00')
            out.append(buckets.get(hr, {'hour': hr, 'requests': 0, 'ok': 0,
                                        'errors': 0, 'tokens': 0}))
        return out

    def _latency(self, conn: sqlite3.Connection, condition: str, params: tuple,
                 fractions=(("p50", .50), ("p95", .95), ("p99", .99))) -> dict:
        """Nearest-rank percentiles computed by SQLite instead of by loading
        every duration into Python. Same convention as `_latency_percentiles`
        (sorted, rank ceil(n * fraction) - 1), so the numbers agree with the
        in-memory version on the same rows; at 80k rows it reads three values
        instead of 74k and keeps the read snapshot short."""
        n = conn.execute(f"SELECT COUNT(*) FROM usage WHERE {condition}", params).fetchone()[0]
        out = {"samples": n}
        for key, fraction in fractions:
            value = None
            if n:
                k = _nearest_rank(n, fraction)
                value = conn.execute(
                    f"SELECT duration_ms FROM usage WHERE {condition} "
                    "ORDER BY duration_ms LIMIT 1 OFFSET ?", (*params, k)).fetchone()[0]
            out[key] = round(value, 1) if value is not None else None
        return out

    def analytics_overview(self, period: str = "24h", *, now: float | None = None) -> dict:
        """One consistent ledger window, including both partial edge buckets.

        The ledger records attempts, not unique client requests. Epoch-aligned
        buckets avoid local DST collisions; the browser formats their labels.
        """
        windows = {"1h": 3600, "6h": 21600, "24h": 86400,
                   "7d": 7 * 86400, "30d": 30 * 86400, "all": None}
        if period not in windows:
            raise ValueError("unsupported analytics range")
        until = time.time() if now is None else now
        window = windows[period]
        aggregate = """COUNT(*) AS requests,
            COALESCE(SUM(total_tokens),0) AS total_tokens,
            COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,
            COALESCE(SUM(completion_tokens),0) AS completion_tokens,
            AVG(duration_ms) AS avg_duration_ms,
            COALESCE(SUM(CASE WHEN status=200 THEN 1 ELSE 0 END),0) AS ok,
            COALESCE(SUM(CASE WHEN status=402 THEN 1 ELSE 0 END),0) AS insufficient_credits,
            COALESCE(SUM(CASE WHEN status=429 THEN 1 ELSE 0 END),0) AS rate_limited"""

        def query(conn, sql, params):
            cursor = conn.execute(sql, params)
            names = [c[0] for c in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

        with self._report() as conn:
            first = conn.execute("SELECT MIN(ts) FROM usage WHERE ts < ?", (until,)).fetchone()[0]
            since = until - window if window else (first if first is not None else until)
            bounds = (since, until)
            window_clause = "ts >= ? AND ts < ?"
            where = f"WHERE {window_clause}"
            summary = query(conn, f"SELECT {aggregate} FROM usage {where}", bounds)[0]
            previous = query(conn, f"SELECT {aggregate} FROM usage {where}",
                             (since - window, since))[0] if window else None
            span = until - since
            bucket = 300 if span <= 3600 else 3600 if span <= 86400 else 86400
            if span / bucket > 180:
                bucket = math.ceil(span / (180 * 86400)) * 86400
            grouped = query(conn, f"""SELECT CAST(ts / ? AS INTEGER) * ? AS ts,
                COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens,
                SUM(CASE WHEN status=200 THEN 1 ELSE 0 END) AS ok,
                SUM(CASE WHEN status=200 THEN 0 ELSE 1 END) AS errors
                FROM usage {where} GROUP BY CAST(ts / ? AS INTEGER) ORDER BY ts""",
                (bucket, bucket, *bounds, bucket))
            indexed = {int(row["ts"]): row for row in grouped}
            start = math.floor(since / bucket) * bucket
            stop = math.floor(math.nextafter(until, -math.inf) / bucket) * bucket
            series = [indexed.get(ts, {"ts": ts, "requests": 0, "tokens": 0, "ok": 0, "errors": 0})
                      for ts in range(start, stop + 1, bucket)]
            latency = self._latency(conn, f"{window_clause} AND status=200 AND duration_ms >= 0", bounds)
            errors = query(conn, f"""SELECT status, COALESCE(error_code,'') AS code,
                COUNT(*) AS count, MAX(ts) AS last_ts FROM usage {where}
                AND (status IS NULL OR status != 200)
                GROUP BY status,error_code ORDER BY count DESC,code""", bounds)
            result = {"range": {"id": period, "since": since, "until": until,
                                "bucket_seconds": bucket}, "summary": summary,
                      "previous": previous, "latency": latency, "series": series, "errors": errors}
            for dimension, column in (("model", "model"), ("account", "account_id"), ("key", "client_key")):
                # Columns are internal constants, never interpolated user input.
                rows = query(conn, f"""SELECT {column}, {aggregate}, MAX(ts) AS last_ts
                    FROM usage {where} GROUP BY {column}
                    ORDER BY total_tokens DESC, requests DESC, {column}""", bounds)
                for row in rows:
                    row["tokens"] = row.pop("total_tokens")
                result["by_" + dimension] = rows
        return result

    def latency_percentiles(self, since_seconds: int = 86400) -> dict:
        """p50/p90/p99 duration of successful requests. Same window (half-open
        `[since, now)`), same valid-sample rule and same nearest-rank formula
        as analytics_overview, so both reports agree on the same rows."""
        until = time.time()
        since = until - since_seconds
        with self._report() as conn:
            out = self._latency(conn, "status = 200 AND duration_ms >= 0 AND ts >= ? AND ts < ?",
                                (since, until), (("p50", .50), ("p90", .90), ("p99", .99)))
        if not out["samples"]:
            return {"p50": 0, "p90": 0, "p99": 0, "samples": 0}
        return {"p50": out["p50"], "p90": out["p90"], "p99": out["p99"],
                "samples": out["samples"]}

    def error_breakdown(self, since_seconds: int = 86400) -> list[dict]:
        """Top error codes with counts + last seen."""
        since = time.time() - since_seconds
        with self._report() as conn:
            rows = conn.execute(
                """SELECT status, error_code, COUNT(*), MAX(ts) FROM usage
                   WHERE status != 200 AND ts >= ?
                   GROUP BY status, error_code ORDER BY COUNT(*) DESC
                   LIMIT 12""", (since,)).fetchall()
        return [{"status": s, "code": c or "", "count": n, "last_ts": t}
                for s, c, n, t in rows]

    def by_client_key(self, since_seconds: int = 86400 * 30) -> list[dict]:
        """Per-API-key usage (analytics + key manager stats)."""
        since = time.time() - since_seconds
        with self._report() as conn:
            rows = conn.execute(
                """SELECT client_key, COUNT(*), SUM(total_tokens),
                          SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END),
                          MAX(ts)
                   FROM usage WHERE ts >= ? AND client_key IS NOT NULL
                   GROUP BY client_key ORDER BY COUNT(*) DESC""",
                (since,)).fetchall()
        return [{"client_key": k, "requests": n, "tokens": t or 0,
                 "ok": ok or 0, "last_ts": mx}
                for k, n, t, ok, mx in rows]


class JsonlCapture:
    """Writes every upstream exchange in the same shape as the Phase-1 capture."""

    MAX_BYTES = 100 * 1024 * 1024     # one capture file; the previous is kept as .1.jsonl

    def __init__(self, capture_dir: str, enabled: bool = True) -> None:
        self.enabled = enabled
        self.dir = Path(capture_dir)
        if enabled:
            self.dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        # PID suffix: two processes starting in the same second used to share
        # one JSONL file while the append lock is per-process
        self.path = self.dir / f"gateway-{stamp}-{os.getpid()}.jsonl"
        self._lock = threading.Lock()
        self._bytes = 0

    @staticmethod
    def _redact_auth(value: str) -> str:
        if not value:
            return value
        if " " in value:
            scheme, _, tok = value.partition(" ")
            return f"{scheme} {tok[:12]}...{tok[-6:]}(len={len(tok)})"
        return f"{value[:12]}...{value[-6:]}(len={len(value)})"

    def write(self, *, request_headers: dict, request_body: dict,
              status: int, response_headers: dict, response_body: str,
              duration_ms: float, account_id: str, dialect: str,
              model: str, variant: str) -> None:
        if not self.enabled:
            return
        record = {
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "duration_ms": round(duration_ms, 1),
            "account_id": account_id,
            "dialect": dialect,
            "variant": variant,
            "request": {
                "method": "POST",
                "url": "https://zcode.z.ai/api/v1/zcode-plan/anthropic/v1/messages",
                "headers": {
                    k: (self._redact_auth(v)
                        if k.lower() in ("authorization", "x-api-key")
                        else v)
                    for k, v in request_headers.items()
                },
                "body": json.dumps(request_body, ensure_ascii=False),
            },
            "response": {
                "status_code": status,
                "headers": response_headers,
                "body": response_body[:200_000],
            },
            "model": model,
        }
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            # rotate at 100 MB: one file per process with no cap grew for as
            # long as the gateway ran, at up to 200 KB of body per request
            if self._bytes + len(line) > self.MAX_BYTES:
                rotated = self.path.with_suffix(".1.jsonl")
                try:
                    os.replace(self.path, rotated)
                except OSError:
                    pass
                self._bytes = 0
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            self._bytes += len(line) + 1

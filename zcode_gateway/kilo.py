"""Kilo Free: anonymous OpenAI-compatible upstream, no account.

Kilo's gateway answers ``/api/gateway/v1/chat/completions`` without any
credential for the models its catalog marks ``isFree`` (14 on 2026-12-19,
``kilo-auto/free`` among them). The allowance is per network address: once it
is spent every free model on that address answers 429
``PROMOTION_MODEL_LIMIT_REACHED``, and a model that is not free answers 401
``PAID_MODEL_AUTH_REQUIRED``.

This is a pass-through on purpose. The ZCode pipeline builds an Anthropic
body, acquires a pooled account and stamps a fingerprint — none of which
applies here — so a ``kilo/`` model is served straight from this module and
never enters it. (Same prefix trick Polygate uses.)

Exits: the allowance being per address, requests rotate through the local
zc-xray exits (the same SOCKS ports signups use). Kilo keeps its OWN ledger:
the signup ledger (``zc_xray_used.json``) is a burn list that zc-xray reads
to retire an exit for good, and a chat request must never burn one. There is
no ceiling on exits here — whatever the manifest publishes is used.
"""
from __future__ import annotations

import json
import re
import time
from collections import deque
from pathlib import Path
from typing import Any

from .config import KiloConfig

PREFIX = "kilo/"
# Kilo's own router: "free" picks among the free set for us
ROUTER_ALIAS = "free"
# A 429 without Retry-After: the allowance is gone for this address for a
# while, so one request after this pause finds out whether it lifted.
LIMIT_PAUSE_S = 30 * 60
DOWN_S = 5 * 60                 # an exit that failed to connect sits out this long
CLIENT_CACHE = 64               # cached SOCKS clients; above this the oldest idle one goes
# Safety classifiers and other non-chat entries are marked free but cannot
# hold a conversation.
_NOT_CHAT = re.compile(r"content-safety|guard|moderation", re.I)


def _now() -> float:
    return time.time()


class KiloLimit(Exception):
    """Every address is spent."""

    def __init__(self, retry_in_s: int):
        super().__init__("free allowance reached for every address")
        self.retry_in_s = retry_in_s


class Exit:
    """One local SOCKS exit, keyed by exit IP (ports are reused by zc-xray)."""

    __slots__ = ("ip", "port", "spent_until", "down_until", "ok", "fail", "last")

    def __init__(self, ip: str, port: int):
        self.ip, self.port = ip, port
        self.spent_until = 0.0
        self.down_until = 0.0
        self.ok = 0
        self.fail = 0
        self.last = 0.0


class ExitPool:
    """Reads the zc-xray manifest; picks the least-recently-used live exit.

    Never writes the signup ledger. State survives restarts through
    ``kilo_exits.json`` (spent/down per IP only; counters are in memory).

    Reads ``selected_kilo.json`` when zc-xray publishes one — every tested
    exit, including the ones burned for signups, since a chat request burns
    nothing — and the signup manifest otherwise."""

    def __init__(self, manifest: str | Path | None, data_dir: Path,
                 ledger: str = "kilo_exits.json"):
        self.manifest = Path(manifest) if manifest else None
        # the Kilo-only manifest sits beside the signup one
        self.kilo_manifest = (self.manifest.parent / "selected_kilo.json"
                              if self.manifest is not None else None)
        self.path = Path(data_dir) / ledger
        self._lock = __import__("threading").Lock()
        self._exits: dict[str, Exit] = {}
        self._fetched_at = 0.0
        self._restore()

    # ---- manifest ---------------------------------------------------------- #
    @property
    def configured(self) -> bool:
        return bool(self.manifest) and (self.manifest.is_file() or self._kilo_manifest_ready())

    def _kilo_manifest_ready(self) -> bool:
        return bool(self.kilo_manifest) and self.kilo_manifest.is_file()

    def _load_manifest(self) -> None:
        if not self.configured:
            self._exits = {}
            return
        try:
            source = self.kilo_manifest if self._kilo_manifest_ready() else self.manifest
            rows = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return                               # keep the last good view
        seen: set[str] = set()
        now = _now()
        for row in rows if isinstance(rows, list) else []:
            if not (isinstance(row, dict) and isinstance(row.get("port"), int) and row.get("exit_ip")):
                continue
            ip = str(row["exit_ip"])
            seen.add(ip)
            ex = self._exits.get(ip)
            if ex is None:
                ex = self._exits[ip] = Exit(ip, row["port"])
            ex.port = row["port"]
        # exits the manifest dropped keep their state only while it matters
        for ip in [ip for ip in self._exits if ip not in seen]:
            ex = self._exits[ip]
            if ex.spent_until < now and ex.down_until < now:
                del self._exits[ip]
        self._fetched_at = now

    def _refresh(self, max_age: float = 2.0) -> None:
        if _now() - self._fetched_at > max_age:
            self._load_manifest()

    # ---- persistence ------------------------------------------------------- #
    def _restore(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for ip, st in data.items():
            if not isinstance(st, dict):
                continue
            ex = self._exits[ip] = Exit(ip, 0)
            ex.spent_until = float(st.get("spent_until") or 0)
            ex.down_until = float(st.get("down_until") or 0)

    def _persist_locked(self) -> None:
        now = _now()
        data = {ip: {"spent_until": ex.spent_until, "down_until": ex.down_until}
                for ip, ex in self._exits.items()
                if ex.spent_until > now or ex.down_until > now}
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    # ---- state transitions ------------------------------------------------- #
    def note_spent(self, ip: str, pause_s: int = LIMIT_PAUSE_S) -> None:
        self._refresh()
        with self._lock:
            if ip and ip in self._exits:
                self._exits[ip].spent_until = _now() + pause_s
            self._persist_locked()

    def note_down(self, ip: str) -> None:
        self._refresh()
        with self._lock:
            if ip and ip in self._exits:
                self._exits[ip].down_until = _now() + DOWN_S
                self._exits[ip].fail += 1
            self._persist_locked()

    def note_ok(self, ip: str) -> None:
        with self._lock:
            ex = self._exits.get(ip)
            if ex is not None:
                ex.ok += 1
                ex.spent_until = 0.0
                ex.down_until = 0.0

    # ---- picking ----------------------------------------------------------- #
    def pick(self) -> Exit | None:
        """Least-recently-used exit that is neither spent nor down, or None."""
        self._refresh()
        with self._lock:
            now = _now()
            live = [ex for ex in self._exits.values()
                    if ex.port and ex.spent_until <= now and ex.down_until <= now]
            if not live:
                return None
            ex = min(live, key=lambda e: (e.last, e.fail))
            ex.last = now
            return Exit(ex.ip, ex.port) if False else ex

    def next_free_in(self) -> int:
        """Seconds until the earliest spent exit may have lifted; 0 if none spent."""
        self._refresh()
        with self._lock:
            future = [ex.spent_until for ex in self._exits.values() if ex.spent_until > _now()]
        return int(min(future) - _now() + .999) if future else 0

    def counts(self) -> dict:
        self._refresh()
        with self._lock:
            now = _now()
            ex = list(self._exits.values())
            return {"total": len(ex),
                    "ready": sum(1 for e in ex if e.port and e.spent_until <= now and e.down_until <= now),
                    "spent": sum(1 for e in ex if e.spent_until > now),
                    "down": sum(1 for e in ex if e.down_until > now and e.spent_until <= now)}

    def other_ready(self, ip: str) -> int:
        """How many exits besides `ip` could answer right now."""
        self._refresh()
        with self._lock:
            now = _now()
            return sum(1 for e in self._exits.values()
                       if e.port and e.ip != ip and e.spent_until <= now and e.down_until <= now)


class Kilo:
    def __init__(self, cfg: KiloConfig | None = None, exits: ExitPool | None = None,
                 notifications=None) -> None:
        self.cfg = cfg or KiloConfig()
        self._models: list[dict] = []
        self._fetched_at = 0.0
        self._limited_until = 0.0
        self.exits = exits
        self.notifications = notifications
        # one cached SOCKS client per exit port; retired clients close once idle
        self._clients: dict[int, Any] = {}
        self._retired: list[Any] = []
        # per-(exit ip, model) health, and a ring of recent requests
        self._health: dict[tuple[str, str], dict] = {}
        self._recent: deque[dict] = deque(maxlen=200)
        self._was_all_spent = False

    # ---- addressing -------------------------------------------------------- #
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled)

    @property
    def serving(self) -> bool:
        """Whether a request should be routed here. The object exists from
        startup to shutdown, so `is not None` says only that it was enabled
        at boot; a provider switched off in Settings must stop on the next
        request, not on the next restart."""
        return self.enabled

    @property
    def base(self) -> str:
        return (self.cfg.base_url or KiloConfig().base_url).rstrip("/")

    @staticmethod
    def is_kilo(model: str | None) -> bool:
        return isinstance(model, str) and model.lower().startswith(PREFIX)

    def upstream_id(self, model: str) -> str:
        """`kilo/kilo-auto/free` -> `kilo-auto/free`."""
        return model[len(PREFIX):] if self.is_kilo(model) else model

    @property
    def rotate(self) -> bool:
        return bool(self.cfg.rotate_exits) and self.exits is not None and self.exits.configured

    # ---- catalog ----------------------------------------------------------- #
    @property
    def stale(self) -> bool:
        return time.time() - self._fetched_at > self.cfg.catalog_ttl_s

    def catalogue(self) -> list[dict]:
        """Known free models in the shape of /v1/models. Empty until fetched."""
        # stored by upstream id; the client-facing id carries the prefix
        out = [dict(m, id=PREFIX + m["id"]) for m in self._models]
        if self._models:
            out.insert(0, {"id": PREFIX + ROUTER_ALIAS, "object": "model", "owned_by": "kilo",
                           "is_free": True, "catalog_group": "kilo_free", "router": True,
                           "context_window": max(m["context_window"] for m in self._models),
                           "max_output_tokens": max(m["max_output_tokens"] for m in self._models),
                           "reasoning": True})
        return out

    def _entry(self, model: str) -> dict | None:
        upstream = self.upstream_id(model).lower()
        return next((m for m in self._models if m["id"].lower() == upstream), None)

    def knows(self, model: str) -> bool:
        return self.upstream_id(model).lower() == ROUTER_ALIAS or self._entry(model) is not None

    async def refresh_catalog(self, http) -> None:
        """GET /models and keep the free chat entries. http: httpx.AsyncClient."""
        if not self.stale and self._models:
            return
        r = await http.get(self.base + "/models", timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"kilo catalog HTTP {r.status_code}")
        data = r.json().get("data") or r.json().get("models") or []
        out = []
        for x in data:
            if not isinstance(x, dict) or x.get("isFree") is not True:
                continue
            mid = str(x.get("id") or "")
            if not mid or _NOT_CHAT.search(mid):
                continue
            top = x.get("top_provider") or {}
            params = x.get("supported_parameters") or []
            out.append({
                "id": mid, "object": "model", "owned_by": "kilo",
                "is_free": True, "catalog_group": "kilo_free",
                "context_window": int(x.get("context_length") or 0),
                "max_output_tokens": int(top.get("max_completion_tokens") or 0),
                "reasoning": "reasoning" in params,
                "tools": "tools" in params,
                "params": list(params),
            })
        self._models = out
        self._fetched_at = time.time()

    # ---- routing: kilo/free ------------------------------------------------ #
    def resolve(self, model: str, body: dict) -> str:
        """The upstream model id that will serve this request.

        `kilo/free` picks by what the request needs (tools, images, context)
        among the free models, preferring ones that have not answered 429
        lately and have the lowest observed failure rate."""
        upstream = self.upstream_id(model)
        if upstream.lower() != ROUTER_ALIAS:
            return upstream
        ctx = 0
        for m in body.get("messages") or []:
            if isinstance(m, dict):
                c = m.get("content")
                ctx += len(c) if isinstance(c, str) else sum(len(str(p)) for p in (c or []) if isinstance(p, dict))
        needs_tools = bool(body.get("tools"))
        now = _now()

        def fit(m: dict) -> bool:
            if needs_tools and not m["tools"]:
                return False
            if m["context_window"] and ctx / 3 > m["context_window"]:
                return False
            return True

        # one pass over the health table, aggregated per model: the old rank()
        # rescanned every (exit, model) entry once per candidate, and the table
        # grows with every exit IP x model (181-310 ms at 20k entries)
        agg: dict[str, list] = {}
        for (ip, mid), v in self._health.items():
            a = agg.setdefault(mid, [0, 0, 0])
            a[0] = max(a[0], v.get("last_429", 0))
            a[1] += v.get("fail", 0)
            a[2] += v.get("ok", 0)

        def rank(m: dict) -> tuple:
            recent_429, fails, oks = agg.get(m["id"], (0, 0, 0))
            # least recently rate-limited first, then lowest failure share, then most context
            return (recent_429 > now - LIMIT_PAUSE_S, (fails / (fails + oks)) if fails else 0.0,
                    -(m["context_window"] or 0))

        cands = [m for m in self._models if fit(m)]
        if not cands:
            cands = [m for m in self._models if not needs_tools or m["tools"]] or self._models
        return min(cands, key=rank)["id"] if cands else ROUTER_ALIAS

    # ---- limits ------------------------------------------------------------ #
    def limited(self) -> int:
        """Seconds until any address may serve again; 0 if one is ready now."""
        if self.rotate:
            return self.exits.next_free_in() if self.exits.counts()["ready"] == 0 else 0
        return max(0, int(self._limited_until - time.time() + .999))

    def note_limit(self, exit_ip: str | None = None) -> None:
        if self.rotate and exit_ip:
            self.exits.note_spent(exit_ip)
            if self.exits.counts()["ready"] == 0 and not self._was_all_spent:
                self._was_all_spent = True
                self._emit("kilo_allowance", "error",
                           "Kilo's free allowance is spent on every exit; "
                           f"next retry in {self.exits.next_free_in() // 60} min")
        else:
            self._limited_until = time.time() + LIMIT_PAUSE_S

    def note_success(self, exit_ip: str | None = None) -> None:
        self._limited_until = 0.0
        if exit_ip and self.exits is not None:
            self.exits.note_ok(exit_ip)
        if self._was_all_spent:
            self._was_all_spent = False
            self._emit("kilo_recovered", "success", "Kilo Free is serving again")

    def _emit(self, category: str, level: str, message: str) -> None:
        if self.notifications is not None:
            try:
                self.notifications.emit(category, message, level=level)
            except Exception:
                pass

    # ---- transport --------------------------------------------------------- #
    def headers(self) -> dict[str, str]:
        # Kilo validates any Authorization header it sees (a placeholder is a
        # 401), so none is sent unless a real key is configured.
        h = {"content-type": "application/json", "accept": "application/json"}
        if self.cfg.api_key:
            h["authorization"] = "Bearer " + self.cfg.api_key
        return h

    async def client_for(self, exit_ip: str | None, port: int | None):
        """The httpx client to send through: a per-port SOCKS client when
        rotating, the shared direct client otherwise. Must run inside the loop
        (httpx clients bind to it)."""
        import httpx
        if not (self.rotate and exit_ip and port):
            return None
        client = self._clients.get(port)
        if client is None:
            client = httpx.AsyncClient(
                proxy=f"socks5://127.0.0.1:{port}", timeout=self.cfg.timeout_s,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4,
                                    keepalive_expiry=120.0),
                follow_redirects=False, http2=False)
            self._clients[port] = client
            if len(self._clients) > CLIENT_CACHE:
                stale_port = next(iter(self._clients))
                if stale_port != port:
                    self._retired.append(self._clients.pop(stale_port))
        self._close_idle_retired()
        return client

    def _close_idle_retired(self) -> None:
        import httpx  # noqa: F401
        keep = []
        for c in self._retired:
            pool = getattr(getattr(c, "_transport", None), "_pool", None)
            conns = getattr(pool, "connections", None)
            if conns is None or any(not x.is_idle() for x in conns):
                keep.append(c)
                continue
            try:
                __import__("asyncio").get_event_loop().create_task(c.aclose())
            except Exception:
                keep.append(c)
        self._retired = keep

    async def aclose(self) -> None:
        for c in list(self._clients.values()) + list(self._retired):
            try:
                await c.aclose()
            except Exception:
                pass
        self._clients.clear()
        self._retired.clear()

    # ---- health / observability ------------------------------------------- #
    def _record(self, model: str, exit_ip: str | None, status: int, ms: int, kind: str) -> None:
        key = (exit_ip or "direct", model)
        h = self._health.setdefault(key, {"ok": 0, "fail": 0, "last_429": 0, "ms_total": 0, "n": 0})
        h["seen"] = _now()
        if len(self._health) > self.HEALTH_CAP:
            self._prune_health()
        if status == 200:
            h["ok"] += 1
        else:
            h["fail"] += 1
            if status == 429:
                h["last_429"] = _now()
        h["n"] += 1
        h["ms_total"] += ms
        self._recent.append({"t": _now(), "model": model, "exit": exit_ip or "direct",
                             "status": status, "ms": ms, "kind": kind})

    HEALTH_CAP = 4096          # (exit ip, model) entries kept before the old ones go
    HEALTH_KEEP_S = 86400      # a day: an exit unused that long has rotated out

    def _prune_health(self) -> None:
        """Drop health entries not seen for a day, once the table is large.

        Keyed by exit IP x model, the table grew with every distinct zc-xray
        port (remapped to a fresh IP on each refresh) forever; rank() then
        scanned all of it on every Kilo request. An exit unused for a day no
        longer affects a ranking that only reads recent 429s. Entries without
        a `seen` stamp are kept: the table is small then, or a test wrote it."""
        cutoff = _now() - self.HEALTH_KEEP_S
        stale = [k for k, v in self._health.items() if isinstance(v.get("seen"), (int, float)) and v["seen"] < cutoff]
        for k in stale[:max(0, len(self._health) - self.HEALTH_CAP // 2)]:
            del self._health[k]

    def status(self) -> dict:
        models = []
        for m in self._models:
            h = [v for (ip, mid), v in self._health.items() if mid == m["id"]]
            oks, fails = sum(v["ok"] for v in h), sum(v["fail"] for v in h)
            n = oks + fails
            models.append({"id": PREFIX + m["id"], "ok": oks, "fail": fails,
                           "avg_ms": int(sum(v["ms_total"] for v in h) / n) if n else None,
                           "last_429": max((v["last_429"] for v in h), default=0) or None,
                           "tools": m["tools"], "context_window": m["context_window"]})
        ex = self.exits.counts() if self.exits is not None else {"total": 0, "ready": 0, "spent": 0, "down": 0}
        return {"enabled": self.enabled, "rotate": self.rotate,
                "limited_for_s": self.limited(),
                "exits": ex, "models": models, "recent": list(self._recent)[-50:]}

    # ---- request preparation ---------------------------------------------- #
    def prepare(self, model: str, body: dict) -> tuple[str, dict, Exit | None]:
        """(upstream model id, upstream body, exit). Strips the prefix, drops
        fields the model does not take, maps reasoning effort."""
        upstream_model = self.resolve(model, body)
        entry = self._entry(PREFIX + upstream_model) or {}
        params = entry.get("params") or []
        out = {k: v for k, v in body.items() if not k.startswith("_")}
        out["model"] = upstream_model
        out.pop("stream_options", None)       # Kilo rejects unknown fields on some models
        eff = out.pop("reasoning_effort", None)
        if eff and ("reasoning_effort" in params or "reasoning" in params):
            out["reasoning_effort"] = eff
        exit_ = self.exits.pick() if self.rotate else None
        return upstream_model, out, exit_

    @staticmethod
    def decorate(completion: dict) -> dict:
        """Non-stream answer: surface Kilo's reasoning the way OpenAI-compatible
        clients read it, and say so when thinking used up the whole budget."""
        for choice in completion.get("choices") or []:
            msg = choice.get("message") or {}
            reasoning = msg.get("reasoning")
            if reasoning and "reasoning_content" not in msg:
                msg["reasoning_content"] = reasoning
            if (reasoning and not msg.get("content")
                    and choice.get("finish_reason") == "length"):
                completion["x_kilo_note"] = "reasoning consumed the token budget; raise max_tokens"
        return completion

    @staticmethod
    def translate_error(status: int, body: Any) -> tuple[int, str, str]:
        """Map Kilo's answers onto (status, code, message) for openai_error."""
        err = (body or {}).get("error") if isinstance(body, dict) else None
        err = err if isinstance(err, dict) else {}
        code = str(err.get("code") or err.get("error_type") or "")
        message = str(err.get("message") or "")
        # Kilo wraps the upstream provider's own answer in metadata.raw; its
        # generic "Provider returned error" says nothing about what broke
        # (a degraded Nvidia function, a refused parameter…). Name the provider.
        meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
        detail = ""
        try:
            raw = json.loads(meta.get("raw") or "{}") if isinstance(meta.get("raw"), str) else {}
            detail = str(raw.get("detail") or raw.get("title") or "")[:200]
        except ValueError:
            detail = str(meta.get("raw") or "")[:200]
        if meta.get("provider_name") or detail:
            message = (f"[{meta.get('provider_name') or 'provider'}] " + (detail or message))
            if "DEGRADED" in detail.upper():
                code = "provider_degraded"
        if status == 401 and "PAID_MODEL" in code.upper():
            # "not available to you", not a blocked exit: read as not found
            return 404, "model_not_available", message or "this Kilo model needs a paid key"
        if status == 429 and "PROMOTION_MODEL_LIMIT" in code.upper():
            return 429, "free_allowance_reached", (
                "Kilo's free allowance for this address is spent; "
                f"retry in {LIMIT_PAUSE_S // 60} minutes or route through another exit")
        return status, code.lower() or f"http_{status}", message or f"Kilo HTTP {status}"

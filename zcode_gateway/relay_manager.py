"""Relay manager for edge proxies (Cloudflare, Vercel, Deno, Netlify).

Manages deployed relays, testing, active relay selection, model-level
relay routing (defaulting to GLM-5.4), and rotation strategies:

    single    — always the active relay (legacy behavior)
    round_robin — cycle through all relays in order, one request at a time
    random    — pick a random relay per request

Any strategy falls back to the next relay when one fails (connection error
or a 5xx/429 from the relay itself); failed relays re-enter rotation after
a cool-down.
"""
from __future__ import annotations

import copy
import json
import socket

from .registry import DEFAULT_ANTHROPIC_MODEL, is_retired_model
import logging
import os
import random
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .relay_deploy import (
    deploy_cloudflare,
    deploy_deno,
    deploy_netlify,
    deploy_vercel,
    ping_relay,
)

log = logging.getLogger("zcode_gateway.relay_manager")

STRATEGIES = ("single", "round_robin", "random", "per_account")
# One selectable key for every zc-xray exit: 100+ chips would bury the panel.
ZCX_ALL = "zcx:all"
LOCKS_FILE = "relay_locks.json"
LOCKED_MISSES_TO_MOVE = 2           # consecutive failed health checks     # account id -> the exit relay id it is locked to
FAIL_COOLDOWN_S = 60.0          # a failed relay sits out one minute
# one failure is a blip the retry already absorbed; alert only on a pattern
REPEAT_ALERT_N = 3
REPEAT_ALERT_WINDOW_S = 600.0


class RelayManager:
    """Manages serverless edge relay configurations and model routing."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else Path("./generator-data")
        self.path = self.data_dir / "relays.json"
        # RLock: add/delete/update hold it across their whole
        # read-modify-write AND call get_settings/save_settings, which take
        # it again internally — a plain Lock would self-deadlock.
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None
        self._rr_index = 0                 # round-robin cursor
        self._failed: dict[str, float] = {}  # relay id -> cooldown-unix-ts
        self._fail_times: dict[str, list[float]] = {}  # relay url -> recent failure ts
        # VPN rows are rebuilt from the live pools and never saved, so their
        # last test result lives here (keyed by socks url)
        self._vpn_health: dict[str, dict[str, Any]] = {}
        self._health_misses: dict[str, int] = {}   # locked exit id -> consecutive failed checks
        # provider API tokens per relay id, for Re-deploy. A separate 0600
        # file that no API response ever includes (rows only say has_token).
        self._token_path = self.data_dir / "relay_tokens.json"
        self._tokens: dict[str, str] | None = None
        # () -> (token, account_id): the Mail-domains Cloudflare token, used
        # for a relay that lives in that same account
        self._cf_fallback = None
        # notification center (optional, attached in app setup): relay
        # cooldowns surface in the bell
        self._notify = None
        # background health loop: ping every relay on a timer, feed failures
        # into the rotation cooldown, keep last_* fields fresh for the table
        self._health_thread: threading.Thread | None = None
        self._health_stop = threading.Event()
        # Optional: connected bundled VPN exits, so those can act as relays
        # without deploying a worker. Returns
        # [{"key": "psiphon:DE", "label": "...", "url": "socks5://..."}].
        self._vpn_resolver = None

    def start_health_loop(self, interval_s: int = 300) -> None:
        """Ping all relays every interval (default 5 min). Idempotent."""
        if self._health_thread and self._health_thread.is_alive():
            return
        self._health_stop.clear()
        self._health_interval = max(60, int(interval_s))

        def _loop():
            while not self._health_stop.wait(getattr(self, '_health_interval', 300)):
                try:
                    self.ping_all()
                except Exception:
                    pass

        self._health_thread = threading.Thread(target=_loop, daemon=True)
        self._health_thread.start()

    def ping_all(self) -> dict[str, dict]:
        """Ping every configured relay once; update health fields + cooldowns."""
        st = self.get_settings()
        out: dict[str, dict] = {}
        results = []
        locked = set(self._locks().values())
        for r in st.get("relays") or []:
            url = r.get("url") or ""
            if not url:
                continue
            try:
                if r.get("type") == "vpn" and r.get("id") in locked:
                    # an exit an account depends on: prove z.ai answers through
                    # it, not just that the local port listens
                    res = self._probe_exit(url)
                    self._note_locked_health(r["id"], bool(res.get("ok")))
                elif r.get("type") == "vpn":
                    res = self._probe_socks(url)
                else:
                    res = ping_relay(url, secret=r.get("secret") or "")
                out[r["id"]] = {"ok": bool(res.get("ok")),
                                "latency_ms": res.get("elapsed_ms")}
            except Exception as e:
                res = {"ok": False, "error": str(e)[:120]}
                out[r["id"]] = {"ok": False, "latency_ms": None}
            results.append((r, res, time.time()))
        self._merge_health(results, cooldowns=True)
        return out

    def _merge_health(self, results, *, cooldowns=False) -> None:
        with self._lock:
            st = self.get_settings()
            changed = False
            for original, res, tested_at in results:
                if original.get('type') == 'vpn':
                    self._vpn_health[original.get('url') or ''] = dict(
                        last_status=res.get('status'), last_error=res.get('error'),
                        last_latency_ms=res.get('elapsed_ms'), last_tested_at=tested_at)
                    if cooldowns or res.get('ok'):
                        if res.get('ok'):
                            self.mark_relay_ok(original['url'])
                        else:
                            self.mark_relay_failed(original['url'], f"health check: {res.get('error') or res.get('status')}")
                    continue
                target = next((r for r in st['relays'] if r.get('id') == original.get('id')
                               and r.get('url') == original.get('url')
                               and r.get('secret') == original.get('secret')), None)
                if target is None or (target.get('last_tested_at') or 0) > tested_at:
                    continue
                target.update(last_status=res.get('status'), last_error=res.get('error'),
                              last_latency_ms=res.get('elapsed_ms'), last_tested_at=tested_at)
                if res.get('ok'):
                    # a passing manual test ends the cool-down too
                    self.mark_relay_ok(target['url'])
                elif cooldowns:
                    self.mark_relay_failed(target['url'],
                                           f"health check: {res.get('error') or res.get('status')}")
                changed = True
            if changed:
                self.save_settings(st)

    def _default_settings(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "active_url": "",
            "active_id": "",
            "models": [DEFAULT_ANTHROPIC_MODEL],
            "strategy": "single",   # single | round_robin | random
            "vpn_ids": [],          # selected VPN exits (see _vpn_entries)
            "relays": [],
        }

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            if self._cache is not None:
                return self._merged(self._cache)
            if self.path.exists():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        settings = self._default_settings()
                        settings.update(data)
                        settings["models"] = self._supported_models(settings.get("models"))
                        settings["vpn_ids"] = self._vpn_ids(settings.get("vpn_ids"))
                        self._cache = settings
                        return self._merged(settings)
                except Exception:
                    # Do not cache a transient read failure as authoritative defaults.
                    log.warning("relays.json could not be read; serving temporary defaults",
                                exc_info=True)
                    return self._default_settings()
            settings = self._default_settings()
            self._cache = settings
            return self._merged(settings)

    def set_vpn_resolver(self, resolver) -> None:
        self._vpn_resolver = resolver

    def set_cf_fallback(self, fallback) -> None:
        self._cf_fallback = fallback

    # ------------------------------------------------------------ tokens --
    def _token_map(self) -> dict[str, str]:
        with self._lock:
            if self._tokens is None:
                try:
                    data = json.loads(self._token_path.read_text(encoding="utf-8"))
                    self._tokens = ({str(k): str(v) for k, v in data.items() if v}
                                    if isinstance(data, dict) else {})
                except (OSError, ValueError):
                    self._tokens = {}
            return self._tokens

    def _write_tokens(self, tokens: dict[str, str]) -> None:
        import tempfile
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="relay_tokens.", dir=self.data_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(tokens, f, indent=1)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self._token_path)
            finally:
                Path(tmp).unlink(missing_ok=True)
            self._tokens = dict(tokens)

    def _remember_token(self, relay_id: str, token: str) -> None:
        token = (token or "").strip()
        if token and self._token_map().get(relay_id) != token:
            self._write_tokens({**self._token_map(), relay_id: token})

    def _forget_tokens(self, keep_ids) -> None:
        tokens = self._token_map()
        kept = {k: v for k, v in tokens.items() if k in keep_ids}
        if kept != tokens:
            self._write_tokens(kept)

    @staticmethod
    def _token_param(relay_type: str, params: dict[str, Any]) -> str:
        keys = {"cloudflare": ("api_token", "apiToken"), "vercel": ("vercelToken", "token"),
                "deno": ("denoToken", "token"), "netlify": ("netlifyToken", "token")}
        for k in keys.get(relay_type, ("token",)):
            if str(params.get(k) or "").strip():
                return str(params[k]).strip()
        return ""

    def _mail_token_for(self, row: dict[str, Any]) -> tuple[str, str]:
        """The Mail-domains Cloudflare token, if this relay lives in its
        account: same account id, or (no id stored) the account's
        workers.dev subdomain is the one in the relay's URL."""
        if self._cf_fallback is None:
            return "", ""
        try:
            token, account = self._cf_fallback() or ("", "")
        except Exception:
            return "", ""
        if not token or not account:
            return "", ""
        if row.get("account_id"):
            same = str(row["account_id"]).lower() == account.lower()
            return (token, account) if same else ("", "")
        host = (urlparse(row.get("url") or "").hostname or "").split(".")
        if len(host) != 4 or host[2:] != ["workers", "dev"]:
            return "", ""
        from .relay_deploy import _call
        try:
            res = _call("get", f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/subdomain",
                        headers={"Authorization": f"Bearer {token}"}, timeout=20)
            sub = ((res.json() or {}).get("result") or {}).get("subdomain") if res.ok else ""
        except Exception:
            return "", ""
        return (token, account) if sub and sub.lower() == host[1].lower() else ("", "")

    @staticmethod
    def _vpn_ids(ids) -> list[str]:
        out = []
        for value in ids or []:
            if not isinstance(value, str):
                continue
            kind, _, region = value.partition(":")
            if kind in ("psiphon", "surfshark", "zcx") and region and value not in out:
                out.append(value)
        return out

    def _forget_unknown_locked(self) -> None:
        """Drop health bookkeeping for relays that no longer exist. Both tables
        are keyed by URL, and a relay that was deleted kept its entry forever;
        the vpn table is keyed by a socks5 port that zc-xray remaps on every
        refresh, so it grew by one entry per refresh per relay. Caller holds
        self._lock. Only runs when a table is large, so a small relay set never
        pays for the scan."""
        cached = self._cache            # parsed relays.json, read under the lock we hold
        if cached is None:
            return
        known = {r.get("url") for r in cached.get("relays", []) if r.get("url")}
        if len(self._fail_times) > 64:
            for url in [u for u in self._fail_times if u not in known]:
                del self._fail_times[url]
        if len(self._vpn_health) > 64:
            for url in [u for u in self._vpn_health if u not in known]:
                del self._vpn_health[url]

    def _vpn_entries(self, settings: dict[str, Any]) -> list[dict[str, Any]]:
        """Ephemeral relay rows for the selected, currently connected exits."""
        if self._vpn_resolver is None:
            return []
        wanted = set(settings.get("vpn_ids") or [])
        if not wanted:
            return []
        try:
            available = self._vpn_resolver() or []
        except Exception:
            return []
        rows = []
        for item in available:
            key = item.get("key")
            if (key in wanted or item.get("group") in wanted) and item.get("url"):
                rows.append({"id": "vpn:" + key, "name": item.get("label") or key,
                             "type": "vpn", "url": item["url"],
                             "vpn": key.split(":", 1)[0],
                             **self._vpn_health.get(item["url"], {})})
        return rows

    def _merged(self, settings: dict[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(settings)
        tokens = self._token_map()
        for r in out.get("relays") or []:
            r["has_token"] = r.get("id") in tokens
        out["relays"] = [*(out.get("relays") or []), *self._vpn_entries(settings)]
        out["vpn_exits"] = self._vpn_available()
        return out

    def _vpn_available(self) -> list[dict[str, Any]]:
        if self._vpn_resolver is None:
            return []
        try:
            rows = list(self._vpn_resolver() or [])
        except Exception:
            return []
        grouped = [r for r in rows if r.get("group") == ZCX_ALL]
        out = [r for r in rows if r.get("group") != ZCX_ALL]
        if grouped:
            out.append({"key": ZCX_ALL, "label": f"zc-xray exits ({len(grouped)})",
                        "url": f"{len(grouped)} local socks ports"})
        return out

    def save_settings(self, settings: dict[str, Any]) -> None:
        with self._lock:
            # VPN rows are generated from the live pools; persisting them would
            # freeze a port that dies with the tunnel.
            clean = copy.deepcopy(settings)
            clean.pop("vpn_exits", None)
            clean["vpn_ids"] = self._vpn_ids(clean.get("vpn_ids"))
            clean["relays"] = [{k: v for k, v in r.items() if k != "has_token"}
                               for r in clean.get("relays") or [] if r.get("type") != "vpn"]
            self._cache = clean
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)

    @staticmethod
    def _supported_models(models) -> list[str]:
        if isinstance(models, str):
            models = [models]
        return list(dict.fromkeys(
            model for model in (models or [])
            if isinstance(model, str) and model.strip() and not is_retired_model(model)
        ))

    def _model_matches(self, model: str, models: list[str]) -> bool:
        return model.strip().casefold() in {name.strip().casefold() for name in models}

    def _failed_keys(self) -> set[str]:
        """Identifiers of relays in failure cool-down (ids AND urls — callers
        know the url at failure time, the id at pick time)."""
        now = time.time()
        with self._lock:
            expired = [k for k, until in self._failed.items() if until <= now]
            for k in expired:
                self._failed.pop(k, None)
            return set(self._failed)

    def _available_relays(self, st: dict[str, Any]) -> list[dict[str, Any]]:
        """Relays not currently in failure cool-down."""
        failed = self._failed_keys()
        return [r for r in st.get("relays") or []
                if r.get("id") not in failed and r.get("url") not in failed]

    def _locks(self) -> dict[str, str]:
        try:
            data = json.loads((self.data_dir / LOCKS_FILE).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _locked_pick(self, st: dict[str, Any], account: str, exclude=()) -> dict[str, Any] | None:
        """Each account keeps one exit for good, the way a real install keeps
        its IP. A cooling exit is still the account's exit (the request fails
        rather than show z.ai a second address); an exit that left the pool,
        or failed REPEAT_ALERT_N times in REPEAT_ALERT_WINDOW_S, hands the
        account a new one. New locks take an exit no account
        holds, else the least shared one. None when no exit is up."""
        exits = [r for r in st.get("relays") or [] if r.get("type") == "vpn" and r.get("url")]
        if not exits:
            return None
        by_id = {r["id"]: r for r in exits}
        with self._lock:
            locks = self._locks()
            mine = by_id.get(locks.get(account, ""))
            now = time.time()
            if mine is not None and len([t for t in self._fail_times.get(mine["url"], [])
                                         if now - t < REPEAT_ALERT_WINDOW_S]) >= REPEAT_ALERT_N:
                exclude = (*exclude, mine["url"])
                mine = None         # dead exit: a real install would get a new IP too
            if mine is None:
                held: dict[str, int] = {}
                for rid in locks.values():
                    held[rid] = held.get(rid, 0) + 1
                cooled = self._failed_keys()
                fresh = [r for r in exits if r["url"] not in cooled and r["url"] not in exclude] or exits
                mine = min(fresh, key=lambda r: (held.get(r["id"], 0), random.random()))
                log.info("relay lock: account %s -> %s (was %s)", account[:12], mine["id"],
                         locks.get(account) or "none")
                locks[account] = mine["id"]
                self._write_locks(locks)
        return None if mine["url"] in exclude else mine

    def _pick_relay(self, st: dict[str, Any], exclude=()) -> dict[str, Any] | None:
        """Pick the next relay per the configured strategy, never one whose
        url is in `exclude` (the relays this call already tried)."""
        strategy = (st.get("strategy") or "single").lower()
        skip = set(exclude or ())
        relays = [r for r in self._available_relays(st) if r.get("url") not in skip]
        if not relays:
            if skip:
                return None         # a retry never falls back onto a cooled relay
            # everything cooling down: fall back to the full list rather
            # than dropping the relay path entirely
            relays = list(st.get("relays") or [])
            if not relays:
                return None

        if strategy == "round_robin" and len(relays) > 1:
            with self._lock:
                self._rr_index %= len(relays)
                pick = relays[self._rr_index]
                self._rr_index += 1
            return pick
        if strategy == "random" and len(relays) > 1:
            return random.choice(relays)
        # single (or 1 relay left): the active relay, else the first
        active_id = st.get("active_id")
        for r in relays:
            if r.get("id") == active_id:
                return r
        return relays[0]

    def mark_relay_failed(self, relay_url: str, reason: str = "") -> None:
        """A relay errored: cool it down so rotation skips it for a while.
        Every failure is logged with its cause; the bell only hears about a
        relay that keeps failing, or about every relay cooling at once."""
        if not relay_url:
            return
        host = relay_url.split("//")[-1].split("/")[0]
        now = time.time()
        with self._lock:
            self._failed[relay_url] = now + FAIL_COOLDOWN_S
            recent = [t for t in self._fail_times.get(relay_url, [])
                      if now - t < REPEAT_ALERT_WINDOW_S] + [now]
            self._fail_times[relay_url] = recent
            self._forget_unknown_locked()
        log.warning("relay %s failed (%s); cooled %.0fs", host,
                    reason or "no detail", FAIL_COOLDOWN_S)
        if self._notify is None:
            return
        try:
            urls = {r.get("url") for r in self.get_settings().get("relays") or [] if r.get("url")}
            if len(urls) > 1 and urls <= self._failed_keys():
                self._notify.emit("relay_cooled",
                                  "every relay is cooling down after failures",
                                  level="error", data={"last": host, "reason": reason})
            elif len(recent) >= REPEAT_ALERT_N:
                self._notify.emit("relay_cooled",
                                  f"relay {host} failed {REPEAT_ALERT_N}+ times in "
                                  f"{REPEAT_ALERT_WINDOW_S / 60:.0f} min",
                                  level="warning", data={"count": len(recent), "reason": reason})
        except Exception:
            pass

    def mark_relay_ok(self, relay_url: str) -> None:
        with self._lock:
            self._failed.pop(relay_url, None)

    def get_relay_count(self) -> int:
        return len(self.get_settings().get("relays") or [])

    def pick_relay_for_model(self, model: str, exclude=(), sticky: str = "") -> dict[str, Any] | None:
        """Full relay entry (url + optional secret) per strategy and model
        routing. Falls back to a bare {url: active_url} when no entries exist
        (legacy config where only active_url was stored). Callers that need
        the secret (upstream.py) must use this; get_relay_for_model stays the
        url-only shim."""
        if not model:
            return None
        st = self.get_settings()
        if not st.get("enabled"):
            return None
        if not self._model_matches(model, st.get("models") or []):
            return None
        relays = st.get("relays") or []
        if not relays:
            active_url = (st.get("active_url") or "").strip()
            return {"url": active_url} if active_url else None
        if (st.get("strategy") or "").lower() == "per_account" and sticky:
            locked = self._locked_pick(st, sticky, exclude)
            if locked is not None or exclude:
                return locked       # never a second address for this account
        pick = self._pick_relay(st, exclude)
        if pick and (pick.get("url") or "").strip():
            return pick
        if exclude and relays:
            return None             # every relay was tried this call
        active_url = (st.get("active_url") or "").strip()
        return {"url": active_url} if active_url else None

    def get_relay_for_model(self, model: str) -> str | None:
        """Return a relay URL (per strategy) if enabled and applicable for this model."""
        entry = self.pick_relay_for_model(model)
        if not entry:
            return None
        return (entry.get("url") or "").strip() or None

    def _validate_relay_url(self, url: str) -> str:
        """Relays receive live account bearer tokens — the transport must be
        encrypted. https is mandatory; plain http is allowed only for
        loopback hosts (local worker dev)."""
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not host:
            raise ValueError("relay URL has no host")
        loopback = host in ("127.0.0.1", "::1", "localhost")
        if parsed.scheme == "https" or (parsed.scheme == "http" and loopback):
            return url
        raise ValueError(
            f"relay URL must be https (got {parsed.scheme!r} for {host}) — "
            "an unencrypted relay would carry account bearer tokens in "
            "cleartext")

    def _new_relay_secret(self) -> str:
        import secrets as _secrets
        return "zr_" + _secrets.token_hex(16)

    def add_relay(self, name: str, url: str, type_name: str = "custom",
                  secret: str | None = None) -> dict[str, Any]:
        # Hold the lock across the whole read-modify-write: a concurrent
        # delete_relay building its filtered list between our get and save
        # used to drop the just-added relay from the persisted file.
        url = self._validate_relay_url((url or "").strip())
        if secret is None:
            secret = self._new_relay_secret()
        with self._lock:
            st = self.get_settings()
            # uuid4: timestamp-based ids collided when two adds landed in the same
            # millisecond (delete then removed both)
            import uuid as _uuid
            relay_id = f"relay-{_uuid.uuid4().hex[:12]}"
            entry = {
                "id": relay_id,
                "name": name or f"{type_name}-relay",
                "type": type_name,
                "url": url,
                "secret": secret or "",
                "created_at": time.time(),
                "last_status": None,
                "last_error": None,
                "last_latency_ms": None,
                "last_tested_at": None,
            }
            st["relays"].append(entry)
            if not st.get("active_url"):
                st["active_url"] = entry["url"]
                st["active_id"] = entry["id"]
            self.save_settings(st)
            return entry

    def delete_relay(self, relay_id: str) -> bool:
        # Same whole-operation lock as add_relay (see above).
        with self._lock:
            st = self.get_settings()
            if str(relay_id).startswith("vpn:"):
                key = relay_id[4:]
                if key not in (st.get("vpn_ids") or []):
                    return False
                st["vpn_ids"] = [i for i in st["vpn_ids"] if i != key]
                if st.get("active_id") == relay_id:
                    st["active_id"] = ""
                    st["active_url"] = ""
                self.save_settings(st)
                return True
            orig_len = len(st["relays"])
            st["relays"] = [r for r in st["relays"] if r.get("id") != relay_id]
            if len(st["relays"]) == orig_len:
                return False
            self._forget_tokens({r.get("id") for r in st["relays"]})
            if st.get("active_id") == relay_id:
                if st["relays"]:
                    st["active_id"] = st["relays"][0]["id"]
                    st["active_url"] = st["relays"][0]["url"]
                else:
                    st["active_id"] = ""
                    st["active_url"] = ""
            self.save_settings(st)
            return True

    def delete_relays(self, ids=None, *, all_relays: bool = False) -> int:
        """Remove several relays in ONE read-modify-write (a loop of
        delete_relay() would re-save the file per relay and race the health
        loop). `all_relays=True` empties the list. Returns how many went."""
        with self._lock:
            st = self.get_settings()
            before = st["relays"]
            wanted = {str(i) for i in (ids or [])}
            st["relays"] = [] if all_relays else [r for r in before if r.get("id") not in wanted]
            removed = len(before) - len(st["relays"])
            if not removed:
                return 0
            kept_vpn = {r["id"][4:] for r in st["relays"]
                        if r.get("type") == "vpn" and str(r.get("id", "")).startswith("vpn:")}
            st["vpn_ids"] = [k for k in (st.get("vpn_ids") or []) if k in kept_vpn]
            if not any(r.get("id") == st.get("active_id") for r in st["relays"]):
                if st["relays"]:
                    st["active_id"] = st["relays"][0]["id"]
                    st["active_url"] = st["relays"][0]["url"]
                else:
                    st["active_id"] = ""
                    st["active_url"] = ""
            keep = {r.get("id") for r in st["relays"]} | {r.get("url") for r in st["relays"]}
            self._forget_tokens(keep)
            for key in list(self._failed):          # cooldown keys are ids AND urls
                if key not in keep:
                    self._failed.pop(key, None)
            self.save_settings(st)
            return removed

    def set_active(self, relay_id: str) -> bool:
        with self._lock:
            st = self.get_settings()
            for r in st["relays"]:
                if r.get("id") == relay_id:
                    st["active_id"] = r["id"]
                    st["active_url"] = r["url"]
                    self.save_settings(st)
                    return True
            return False

    def update_options(self, models: list[str] | None = None,
                       enabled: bool | None = None,
                       active_id: str | None = None,
                       strategy: str | None = None,
                       vpn_ids: list[str] | None = None) -> dict[str, Any]:
        # Apply ALL provided fields to one snapshot, then save once.
        # The old flow delegated active_id to set_active(), which re-read the
        # cache BEFORE this call's models/enabled were persisted — so saving
        # options with an active relay silently discarded the toggles.
        # Whole read-modify-write under the lock (see add_relay).
        with self._lock:
            st = self.get_settings()
            if models is not None:
                st["models"] = self._supported_models(models)
            if enabled is not None:
                st["enabled"] = bool(enabled)
            if vpn_ids is not None:
                st["vpn_ids"] = self._vpn_ids(vpn_ids)
                # a deselected exit can no longer be the pinned active relay
                if str(st.get("active_id") or "").startswith("vpn:") and \
                        st["active_id"][4:] not in st["vpn_ids"]:
                    st["active_id"] = ""
                    st["active_url"] = ""
                # rows captured at entry predate this selection
                st["relays"] = [r for r in st["relays"] if r.get("type") != "vpn"]
                st["relays"] += self._vpn_entries(st)
            if strategy is not None:
                s = str(strategy).lower().strip()
                if s not in STRATEGIES:
                    raise ValueError(f"strategy must be one of {', '.join(STRATEGIES)}")
                st["strategy"] = s
            if active_id:
                for r in st["relays"]:
                    if r.get("id") == active_id:
                        st["active_id"] = r["id"]
                        st["active_url"] = r["url"]
                        break
            self.save_settings(st)
            return st

    @staticmethod
    def _probe_exit(url: str) -> dict[str, Any]:
        """End to end: an HTTPS request to z.ai through the exit gets an answer."""
        from .local_exits import _check_exit
        started = time.time()
        ok = _check_exit(urlparse(url).port or 1080)
        return {"ok": ok, "status": 200 if ok else 502,
                "error": None if ok else "z.ai unreachable through this exit",
                "elapsed_ms": (time.time() - started) * 1000}

    def _note_locked_health(self, relay_id: str, ok: bool) -> None:
        """Two failed checks in a row (~10 min) unlock every account on that
        exit; each then gets a healthy exit on its next request. One miss is
        not enough: moving an account shows z.ai a second address."""
        with self._lock:
            misses = 0 if ok else self._health_misses.get(relay_id, 0) + 1
            self._health_misses[relay_id] = misses
            if misses < LOCKED_MISSES_TO_MOVE:
                return
            locks = self._locks()
            moved = [a for a, rid in locks.items() if rid == relay_id]
            for account in moved:
                del locks[account]
            self._write_locks(locks)
            self._health_misses.pop(relay_id, None)
        log.warning("relay lock: %s failed %d health checks; %d account(s) will move",
                    relay_id, LOCKED_MISSES_TO_MOVE, len(moved))

    def _write_locks(self, locks: dict[str, str]) -> None:
        path = self.data_dir / LOCKS_FILE
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(locks, indent=1), encoding="utf-8")
        tmp.replace(path)

    @staticmethod
    def _probe_socks(url: str) -> dict[str, Any]:
        """A VPN exit is a local socks port, not an HTTP forwarder."""
        started = time.time()
        parsed = urlparse(url)
        try:
            with socket.create_connection((parsed.hostname or "127.0.0.1",
                                           parsed.port or 1080), timeout=5):
                return {"ok": True, "status": 200,
                        "elapsed_ms": (time.time() - started) * 1000}
        except OSError as exc:
            return {"ok": False, "status": 502, "error": str(exc)[:120],
                    "elapsed_ms": (time.time() - started) * 1000}

    def test_relay_by_id(self, relay_id: str) -> dict[str, Any]:
        st = self.get_settings()
        target = next((r for r in st["relays"] if r.get("id") == relay_id), None)
        if not target:
            return {"ok": False, "error": "Relay not found"}
        if target.get("type") == "vpn":
            res = self._probe_socks(target["url"])
        else:
            res = ping_relay(target["url"], secret=target.get("secret") or "")
        self._merge_health([(target, res, time.time())])
        return res

    def deploy_and_add(self, relay_type: str, params: dict[str, Any]) -> dict[str, Any]:
        relay_type = (relay_type or "").lower().strip()
        # one secret per relay, generated here; the deploy bakes it into the
        # worker (or its env binding) so the gateway's x-relay-secret header
        # is the only way to use the relay. Override via params for redeploys
        # of an existing relay that already has a secret.
        secret = params.get("secret") or self._new_relay_secret()
        res = self._deploy(relay_type, params, secret)
        entry = self.add_relay(
            name=res.get("name", f"{relay_type}-relay"),
            url=res.get("url", ""),
            type_name=relay_type,
            secret=secret,
        )
        self._remember_token(entry["id"], self._token_param(relay_type, params))
        locator = self._locator(relay_type, params)
        if locator:
            with self._lock:
                st = self.get_settings()
                for r in st["relays"]:
                    if r.get("id") == entry["id"]:
                        r.update(locator)
                        entry = dict(r)
                self.save_settings(st)
        return {"ok": True, "relay": entry}

    @staticmethod
    def _locator(relay_type: str, params: dict[str, Any]) -> dict[str, str]:
        """Where the worker lives (not a credential): kept on the row so a
        re-deploy needs only the API token."""
        if relay_type == "cloudflare":
            acc = str(params.get("accountId") or params.get("account_id") or "").strip()
            return {"account_id": acc} if acc else {}
        if relay_type == "deno":
            org = str(params.get("orgDomain") or params.get("org_domain") or "").strip()
            return {"org_domain": org} if org else {}
        return {}

    @staticmethod
    def project_name_of(relay: dict[str, Any]) -> str:
        """The worker/project name a relay was deployed under: the first label
        of its host (name.sub.workers.dev, name.vercel.app, name.netlify.app,
        name.deno.dev), else its stored name."""
        host = (urlparse(relay.get("url") or "").hostname or "").split(".")
        return host[0] if len(host) > 2 else str(relay.get("name") or "")

    def redeploy(self, relay_id: str, params: dict[str, Any]) -> dict[str, Any]:
        """Upload the current worker code over an existing relay: same name,
        same secret, same row. Only the provider's API token is asked for."""
        st = self.get_settings()
        row = next((r for r in st["relays"] if r.get("id") == relay_id), None)
        if row is None:
            raise ValueError("Relay not found")
        relay_type = str(row.get("type") or "").lower()
        # ponytail: Cloudflare only. Deno/Netlify deploys always CREATE the
        # app/site (409/422 on an existing one) and a Vercel relay URL is a
        # deployment URL, not the project name; add update-in-place per
        # provider when a relay of that kind is actually in use.
        if relay_type != "cloudflare":
            raise ValueError("Re-deploy supports Cloudflare relays only; deploy a new "
                             f"{relay_type or 'custom'} relay and delete this one instead")
        merged = {**{k: v for k, v in row.items() if k in ("account_id", "org_domain")},
                  **{k: v for k, v in params.items() if v not in (None, "")}}
        merged["projectName"] = (str(params.get("projectName") or "").strip()
                                 or self.project_name_of(row))
        token = self._token_param(relay_type, merged) or self._token_map().get(relay_id, "")
        borrowed = False
        if not token and relay_type == "cloudflare":
            token, account = self._mail_token_for(row)
            borrowed = bool(token)
            if token and not merged.get("account_id"):
                merged["account_id"] = account
        need_account = ((relay_type == "cloudflare" and not merged.get("account_id"))
                        or (relay_type == "deno" and not merged.get("org_domain")))
        if not token or need_account:
            return {"ok": False, "needs_token": not token, "needs_account": need_account,
                    "project_name": merged["projectName"]}
        merged["api_token" if relay_type == "cloudflare" else "token"] = token
        secret = row.get("secret") or self._new_relay_secret()
        res = self._deploy(relay_type, merged, secret)
        with self._lock:
            st = self.get_settings()
            target = next((r for r in st["relays"] if r.get("id") == relay_id), None)
            if target is None:
                raise ValueError("Relay was deleted during the re-deploy")
            old_url = target.get("url")
            new_url = self._validate_relay_url(res.get("url") or old_url)
            target.update(url=new_url, secret=secret, redeployed_at=time.time(),
                          last_status=None, last_error=None, last_latency_ms=None,
                          last_tested_at=None, **self._locator(relay_type, merged))
            if st.get("active_id") == relay_id:
                st["active_url"] = new_url
            self.save_settings(st)
            entry = dict(target)
        if not borrowed:            # the Mail-domains token stays owned there
            self._remember_token(relay_id, token)
        self.mark_relay_ok(old_url)
        self.mark_relay_ok(new_url)
        return {"ok": True, "relay": entry}

    def _deploy(self, relay_type: str, params: dict[str, Any], secret: str) -> dict[str, Any]:
        if relay_type == "cloudflare":
            res = deploy_cloudflare(
                account_id=params.get("accountId") or params.get("account_id") or "",
                api_token=params.get("apiToken") or params.get("api_token") or "",
                project_name=params.get("projectName") or params.get("project_name") or "",
                secret=secret,
            )
        elif relay_type == "vercel":
            res = deploy_vercel(
                vercel_token=params.get("vercelToken") or params.get("token") or "",
                project_name=params.get("projectName") or params.get("project_name") or "",
                secret=secret,
            )
        elif relay_type == "deno":
            res = deploy_deno(
                deno_token=params.get("denoToken") or params.get("token") or "",
                org_domain=params.get("orgDomain") or params.get("org_domain") or "",
                app_name=params.get("projectName") or params.get("app_name") or "",
                secret=secret,
            )
        elif relay_type == "netlify":
            res = deploy_netlify(
                netlify_token=params.get("netlifyToken") or params.get("token") or "",
                site_name=params.get("projectName") or params.get("site_name") or "",
                secret=secret,
            )
        else:
            raise ValueError(f"Unknown relay type: {relay_type}")
        return res

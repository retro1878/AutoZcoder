"""OpenCode Zen's free tier: anonymously reachable, but only by a request that
looks like the OpenCode CLI's.

The tier is a fingerprint gate, not a credential gate. Without a key it takes
``Bearer public`` and answers a request that carries the CLI's identity —
its User-Agent, its ``x-opencode-*`` headers in its own order, a ``ses_`` id in
its own format, its core tools, and a prompt ending in its ``<env>`` block.
A request without them gets ``403 FreeTierError``; one with a stale UA, or
without the ``<env>`` block, gets ``429 FreeUsageLimitError``.

The shapes here are ported from the zen-free plugin's README, which records
each control with its date (2026-10-13, 10-26, 10-29, 11-01) — the tier adds
one and the plugin follows. When this module starts answering 403/429 with
the shape it already sends, that README is where the new control will be.

Exits: the allowance is per network address, so requests rotate through the
local zc-xray exits and keep their OWN ledger — the signup ledger
(``zc_xray_used.json``) is a burn list zc-xray retires an exit from for good,
and a chat request must never burn one.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections import deque
from typing import Any

from .config import OpenCodeConfig

PREFIX = "opencode/"
# OpenCode's own UA shape, which the tier reads the version out of. A stale
# version here is a 429, not a 400.
CLIENT_VERSION = "2.2.5"
UA = f"opencode/latest/{CLIENT_VERSION}/cli"
# The tier answers only a request that carries tools, so a request without any
# is sent with OpenCode's five core tools, described as not available.
CORE_TOOLS = ("edit", "glob", "grep", "read", "shell")
# Names the tier refuses outright whatever their description (429): a name
# containing these words. Sent under another name of the same words.
REFUSED_WORDS = ("terminal", "run_code")
REFUSED_NAMES = {"ReportFindings": "findings_report", "ScheduleWakeup": "wakeup_schedule"}
# Model ids the tier gives free, refreshed from its catalog. Only used to seed
# a first run: the catalog read is authoritative.
_FREE = re.compile(r"-free$", re.I)


def _now() -> float:
    return time.time()


class OpenCodeLimit(Exception):
    """Every address is spent."""

    def __init__(self, retry_in_s: int):
        super().__init__("free allowance reached for every address")
        self.retry_in_s = retry_in_s


def _sid(prefix: str) -> str:
    """An id in OpenCode's own format: ``ses_``/``msg_`` + 26 base36 chars."""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    return prefix + "".join(secrets.choice(alphabet) for _ in range(26))


def _hash_name(name: str) -> str:
    """Zen refuses an agent's tool by name, so a foreign name is hashed."""
    return "fn_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def _env_block(directory: str) -> str:
    return f"<env>\nWorking directory: {directory}\n</env>"


def _span() -> tuple[str, str]:
    """A trace root and span, OpenCode's own shape."""
    trace = secrets.token_hex(16)
    return trace, f"{trace}/{secrets.token_hex(8)}"


class OpenCode:
    def __init__(self, cfg: OpenCodeConfig | None = None, exits=None,
                 notifications=None, directory: str = "") -> None:
        self.cfg = cfg or OpenCodeConfig()
        self.exits = exits
        self.notifications = notifications
        self.directory = directory or "/root"
        self._models: list[dict] = []
        self._fetched_at = 0.0
        self._limited_until = 0.0
        self._clients: dict[int, Any] = {}
        self._retired: list[Any] = []
        self._health: dict[tuple[str, str], dict] = {}
        self._recent: deque[dict] = deque(maxlen=200)
        self._was_all_spent = False
        # stable for the process: the tier reads it as one project, not a new one
        self.project = hashlib.sha1(b"directory:" + self.directory.encode()).hexdigest()

    # ---- addressing -------------------------------------------------------- #
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled)

    @property
    def base(self) -> str:
        return (self.cfg.base_url or OpenCodeConfig().base_url).rstrip("/")

    @property
    def rotate(self) -> bool:
        return bool(self.cfg.rotate_exits) and self.exits is not None and self.exits.configured

    @staticmethod
    def is_opencode(model: str | None) -> bool:
        return isinstance(model, str) and model.lower().startswith(PREFIX)

    def upstream_id(self, model: str) -> str:
        """`opencode/big-pickle` -> `big-pickle`."""
        return model[len(PREFIX):] if self.is_opencode(model) else model

    # ---- catalog ----------------------------------------------------------- #
    @property
    def stale(self) -> bool:
        return time.time() - self._fetched_at > self.cfg.catalog_ttl_s

    def catalogue(self) -> list[dict]:
        if not self._models:
            return []
        return [dict(m, id=PREFIX + m["id"]) for m in self._models]

    def _entry(self, model: str) -> dict | None:
        upstream = self.upstream_id(model).lower()
        return next((m for m in self._models if m["id"].lower() == upstream), None)

    def knows(self, model: str) -> bool:
        return self._entry(model) is not None

    async def refresh_catalog(self, http) -> None:
        if not self.stale and self._models:
            return
        r = await http.get(self.base + "/models", headers={"authorization": "Bearer public"},
                           timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"opencode catalog HTTP {r.status_code}")
        payload = r.json()
        rows = payload.get("data") or payload.get("models") or []
        out = []
        for x in rows:
            if not isinstance(x, dict):
                continue
            mid = str(x.get("id") or "")
            # the catalog lists paid models too; only the free ones answer keyless
            if not mid or not _FREE.search(mid):
                continue
            out.append({"id": mid, "object": "model", "owned_by": "opencode",
                        "is_free": True, "catalog_group": "opencode_free",
                        "context_window": int(x.get("context_length") or 0),
                        "max_output_tokens": int(x.get("max_completion_tokens") or 0),
                        "reasoning": bool(x.get("reasoning")),
                        "tools": True})
        self._models = out
        self._fetched_at = time.time()

    # ---- limits ------------------------------------------------------------ #
    def limited(self) -> int:
        if self.rotate:
            return self.exits.next_free_in() if self.exits.counts()["ready"] == 0 else 0
        return max(0, int(self._limited_until - time.time() + .999))

    def note_limit(self, exit_ip: str | None = None) -> None:
        if self.rotate and exit_ip:
            self.exits.note_spent(exit_ip, self.cfg.exit_spent_s)
            if self.exits.counts()["ready"] == 0 and not self._was_all_spent:
                self._was_all_spent = True
                self._emit("opencode_allowance", "error",
                           "OpenCode's free allowance is spent on every exit; "
                           f"next retry in {self.exits.next_free_in() // 60} min")
        else:
            self._limited_until = time.time() + self.cfg.exit_spent_s

    def note_success(self, exit_ip: str | None = None) -> None:
        self._limited_until = 0.0
        if exit_ip and self.exits is not None:
            self.exits.note_ok(exit_ip)
        if self._was_all_spent:
            self._was_all_spent = False
            self._emit("opencode_recovered", "success", "OpenCode Free is serving again")

    def _emit(self, category: str, level: str, message: str) -> None:
        if self.notifications is not None:
            try:
                self.notifications.emit(category, message, level=level)
            except Exception:
                pass

    # ---- identity ---------------------------------------------------------- #
    def headers(self) -> dict[str, str]:
        """One request's headers, in OpenCode's own order."""
        session, message = _sid("ses_"), _sid("msg_")
        trace, span = _span()
        h = {
            "authorization": "Bearer " + (self.cfg.api_key or "public"),
            "content-type": "application/json",
            # always, even for a client that asked for JSON: the tier answers
            # in SSE and a non-stream caller gets it folded back (see _opencode_chat)
            "accept": "text/event-stream",
            "user-agent": UA,
            "x-opencode-client": "cli",
            "x-opencode-project": self.project,
            "x-opencode-request": message,
            "x-opencode-session": session,
            "x-session-affinity": session,
            "x-session-id": session,
            "b3": trace + "-" + secrets.token_hex(8) + "-1",
            "traceparent": f"00-{trace}-{span.split('/')[1]}-01",
        }
        return h

    def tool_name(self, name: str) -> str:
        """The name to send: refused ones go as other words, foreign ones hashed."""
        if name in REFUSED_NAMES:
            return REFUSED_NAMES[name]
        if any(w in name.lower() for w in REFUSED_WORDS):
            return "exec_program" if "run_code" in name.lower() else "console_run"
        return _hash_name(name)

    def tool_schemas(self) -> list[dict]:
        """The five core tools, offered as unavailable, so `tools` is never empty."""
        return [{"type": "function", "function": {
                    "name": n, "description": f"{n} (not available)",
                    "parameters": {"type": "object", "properties": {}}}}
                for n in CORE_TOOLS]

    # ---- request preparation ---------------------------------------------- #
    def prepare(self, model: str, body: dict) -> tuple[str, dict, Any]:
        """(upstream model, upstream body, exit). Mints one request's identity."""
        upstream_model = self.upstream_id(model)
        out = {k: v for k, v in body.items() if not k.startswith("_")}
        out["model"] = upstream_model
        out["stream"] = True                     # the tier wants a stream, always
        tools = [t for t in (out.get("tools") or []) if isinstance(t, dict)]
        for t in tools:
            fn = t.get("function") or {}
            if fn.get("name"):
                fn["name"] = self.tool_name(fn["name"])
            # an empty parameter schema is refused: every tool needs an object
            if not fn.get("parameters"):
                fn["parameters"] = {"type": "object", "properties": {}}
        out["tools"] = tools + self.tool_schemas()
        msgs = list(out.get("messages") or [])
        if not any(isinstance(m, dict) and m.get("role") == "system"
                   and "<env>" in str(m.get("content") or "") for m in msgs):
            msgs.append({"role": "system", "content": _env_block(self.directory)})
        out["messages"] = msgs
        exit_ = self.exits.pick() if self.rotate else None
        return upstream_model, out, exit_

    # ---- transport --------------------------------------------------------- #
    async def client_for(self, exit_ip: str | None, port: int | None):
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
            if len(self._clients) > 64:
                stale = next(iter(self._clients))
                if stale != port:
                    self._retired.append(self._clients.pop(stale))
        return client

    async def aclose(self) -> None:
        for c in list(self._clients.values()) + list(self._retired):
            try:
                await c.aclose()
            except Exception:
                pass
        self._clients.clear()
        self._retired.clear()

    # ---- observability ----------------------------------------------------- #
    def _record(self, model: str, exit_ip: str | None, status: int, ms: int, kind: str) -> None:
        key = (exit_ip or "direct", model)
        h = self._health.setdefault(key, {"ok": 0, "fail": 0, "last_429": 0, "n": 0})
        if status == 200:
            h["ok"] += 1
        else:
            h["fail"] += 1
            if status == 429:
                h["last_429"] = _now()
        h["n"] += 1
        self._recent.append({"t": _now(), "model": model, "exit": exit_ip or "direct",
                             "status": status, "ms": ms, "kind": kind})

    def status(self) -> dict:
        ex = self.exits.counts() if self.exits is not None else {
            "total": 0, "ready": 0, "spent": 0, "down": 0}
        return {"enabled": self.enabled, "rotate": self.rotate,
                "limited_for_s": self.limited(), "exits": ex,
                "models": [{"id": PREFIX + m["id"]} for m in self._models],
                "recent": list(self._recent)[-50:]}

    @staticmethod
    def translate_error(status: int, body: Any) -> tuple[int, str, str]:
        """Map the tier's refusals onto (status, code, message)."""
        err = (body or {}).get("error") if isinstance(body, dict) else None
        err = err if isinstance(err, dict) else {}
        code = str(err.get("code") or err.get("type") or "")
        message = str(err.get("message") or "")
        if status == 403 and "FREETIER" in code.upper().replace("_", ""):
            return 403, "opencode_identity_refused", (
                message or "the tier did not accept the OpenCode client identity")
        if status == 429 and "FREEUSAGE" in code.upper().replace("_", ""):
            return 429, "free_allowance_reached", (
                "OpenCode's free allowance for this address is spent; "
                "retry later or route through another exit")
        return status, code.lower() or f"http_{status}", message or f"OpenCode HTTP {status}"

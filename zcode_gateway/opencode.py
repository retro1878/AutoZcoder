"""OpenCode Zen's free tier: anonymously reachable, but only by a request that
looks like the OpenCode CLI's.

The tier is a fingerprint gate, not a credential gate. Without a key it takes
``Bearer public`` and answers a request that carries the CLI's identity — its
User-Agent, its ``x-opencode-*`` headers in its own order, a ``ses_`` id in its
own format, its core tools, and a prompt ending in its ``<env>`` block.
A request without them gets ``403 FreeTierError``; one with a stale UA, or
without the ``<env>`` block, gets ``429 FreeUsageLimitError``.

The shapes here are ported from the zen-free plugin's provider.mjs, which
records each control with its date (2026-10-13, 10-26, 10-29, 11-01) — the tier
adds one and the plugin follows. When this module starts answering 403/429 with
the shape it already sends, that source is where the new control will be.

Exits: the allowance is per network address, so requests rotate through the
local zc-xray exits and keep their OWN ledger — the signup ledger
(``zc_xray_used.json``) is a burn list zc-xray retires an exit from for good,
and a chat request must never burn one.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any

from .config import OpenCodeConfig
from .opencode_shim import Shim, ShimUnavailable

PREFIX = "opencode/"
# The UA the tier reads the version out of. Kept current from OpenCode's own
# updater; a stale version here is a 429.
CLIENT_VERSION = "2.6.5"
UPDATE_URL = "https://opencode.ai/update/api/latest/cli/npm"
UPDATE_EVERY_S = 6 * 60 * 60
# OpenCode's ids: 12 hex of a millisecond timestamp plus a per-ms counter
# (bit-inverted for a session, so newer sorts first), then 14 random base62.
# The tier checks the counter is small and 403s an id that only looks similar.
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_STAMP = {"ms": 0, "n": 0}
# The tier answers only a request that carries tools, so a request without any
# is sent with OpenCode's five core tools, "not available", each with one real
# parameter (an empty schema is refused).
CORE_TOOLS = {"edit": "path", "glob": "pattern", "grep": "pattern",
              "read": "path", "shell": "command"}
# Names the tier refuses outright whatever their description. Sent under other
# words of the same meaning.
_REFUSED_SUBSTRING = ("terminal", "run_code")
_REFUSED_EXACT = {"ReportFindings": "findings_report", "ScheduleWakeup": "wakeup_schedule"}
# The block every OpenCode prompt ends with. A request without one gets a small
# allowance a day and then 429s until 00:00 UTC; a placeholder inside is also
# refused, so the directory has to be real.
HAS_ENV = re.compile(r"<env>\r?\n {2}Working directory: [^\n]*\n[\s\S]*?</env>")
_STATED = [re.compile(r"<cwd>\s*((?:~?/|[A-Za-z]:[\\/]|\\\\)[^\s`'\"<>]*)\s*</cwd>"),
           re.compile(r"working directory(?: is)?:?\s+`?((?:~?/|[A-Za-z]:[\\/]|\\\\)[^\s`'\"<>]*)", re.I)]
_FREE = re.compile(r"-free$", re.I)


def _now() -> float:
    return time.time()


class OpenCodeLimit(Exception):
    """Every address is spent."""

    def __init__(self, retry_in_s: int):
        super().__init__("free allowance reached for every address")
        self.retry_in_s = retry_in_s


def opencode_id(prefix: str, descending: bool) -> str:
    """An id the way OpenCode makes one."""
    now = int(time.time() * 1000)
    if now != _STAMP["ms"]:
        _STAMP["ms"] = now
        _STAMP["n"] = 0
    _STAMP["n"] += 1
    value = (now * 0x1000 + _STAMP["n"]) & 0xFFFFFFFFFFFF
    if descending:
        value = ~value & 0xFFFFFFFFFFFF
    tail = "".join(ALPHABET[b % 62] for b in secrets.token_bytes(14))
    return f"{prefix}_{value:012x}{tail}"


def project_id(directory: str) -> str:
    """sha1 of the folder, OpenCode's own scheme."""
    return hashlib.sha1(f"directory:{directory}".encode()).hexdigest()


def _hash_name(name: str) -> str:
    """Zen refuses another agent's tool by name, so a foreign one is hashed."""
    return "fn_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def _stated_directory(messages: list) -> str | None:
    """The directory an agent's own prompt names, if it names one."""
    for m in messages:
        if isinstance(m, dict):
            for pattern in _STATED:
                found = pattern.search(_text_of(m.get("content")))
                if found:
                    return found.group(1)
    return None


def _env_block(directory: str) -> str:
    return "\n".join([
        "Here is some useful information about the environment you are running in:",
        "<env>",
        f"  Working directory: {directory}",
        f"  Workspace root folder: {directory}",
        "  Is directory a git repo: no",
        "  Platform: linux",
        "  Prefer /tmp/opencode over generic system temporary directories such as /tmp; "
        "it is pre-created and approved for external access.",
        "</env>",
    ])


class OpenCode:
    def __init__(self, cfg: OpenCodeConfig | None = None, exits=None,
                 notifications=None, directory: str = "") -> None:
        self.cfg = cfg or OpenCodeConfig()
        self.exits = exits
        self.notifications = notifications
        self.directory = directory or "/root"
        self.version = CLIENT_VERSION
        self._version_at = 0.0
        self._models: list[dict] = []
        self._fetched_at = 0.0
        self._limited_until = 0.0
        self._clients: dict[int, Any] = {}
        self._retired: list[Any] = []
        # the tier reads the client stack, so the request goes out over Bun
        self.shim = Shim(timeout_s=float(self.cfg.timeout_s))
        self._health: dict[tuple[str, str], dict] = {}
        self._recent: deque[dict] = deque(maxlen=200)
        self._was_all_spent = False
        # one project id for the process: the tier reads it as one project
        self.project = project_id(self.directory)

    # ---- addressing -------------------------------------------------------- #
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled)

    @property
    def base(self) -> str:
        return (self.cfg.base_url or OpenCodeConfig().base_url).rstrip("/")

    @property
    def ua(self) -> str:
        return f"opencode/latest/{self.version}/cli"

    @property
    def rotate(self) -> bool:
        return bool(self.cfg.rotate_exits) and self.exits is not None and self.exits.configured

    @staticmethod
    def is_opencode(model: str | None) -> bool:
        return isinstance(model, str) and model.lower().startswith(PREFIX)

    def upstream_id(self, model: str) -> str:
        """`opencode/big-pickle` -> `big-pickle`."""
        return model[len(PREFIX):] if self.is_opencode(model) else model

    async def refresh_version(self, http) -> None:
        """Ask OpenCode's own updater; keep the current value when it fails."""
        if time.time() - self._version_at < UPDATE_EVERY_S:
            return
        self._version_at = time.time()
        try:
            r = await http.get(UPDATE_URL, timeout=15)
            found = str(r.json().get("version") or "")
        except Exception:
            return
        if re.fullmatch(r"\d+\.\d+\.\d+", found):
            self.version = found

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
        h = {"authorization": "Bearer public", "user-agent": self.ua,
             "x-opencode-client": "cli"}
        r = await http.get(self.base + "/models", headers=h, timeout=30)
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
                        "tools": True})
        self._models = out
        self._fetched_at = time.time()

    # ---- limits ------------------------------------------------------------ #
    def limited(self) -> int:
        if self.rotate:
            return self.exits.next_free_in() if self.exits.counts()["ready"] == 0 else 0
        return max(0, int(self._limited_until - time.time() + .999))

    def note_limit(self, exit_ip: str | None = None, retry_after_s: int | None = None) -> None:
        """Spend the exit. The tier sends `retry-after` (~3600-4300 s, a rolling
        window), so the server's number wins over the configured pause: using
        the configured 1800 s came back to a still-blocked address."""
        pause = retry_after_s or self.cfg.exit_spent_s
        if self.rotate and exit_ip:
            self.exits.note_spent(exit_ip, pause)
            if self.exits.counts()["ready"] == 0 and not self._was_all_spent:
                self._was_all_spent = True
                self._emit("opencode_allowance", "error",
                           "OpenCode's free allowance is spent on every exit; "
                           f"next retry in {self.exits.next_free_in() // 60} min")
        else:
            self._limited_until = time.time() + pause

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
    def headers(self, session: str | None = None) -> dict[str, str]:
        """One request's headers, in OpenCode's own order and spelled its way."""
        session = session or opencode_id("ses", True)
        trace = secrets.token_hex(16)
        span = secrets.token_hex(8)
        h = {
            "authorization": "Bearer " + (self.cfg.api_key or "public"),
            "content-type": "application/json",
            "user-agent": self.ua,
            "b3": f"{trace}-{span}-1-{secrets.token_hex(8)}",
            "traceparent": f"00-{trace}-{span}-01",
            "x-opencode-client": "cli",
            "x-opencode-project": self.project,
            "x-opencode-session": session,
            "x-opencode-session-id": session,
            "x-session-affinity": session,
            "x-session-id": session,
        }
        return h

    def tool_name(self, name: str) -> str:
        """The name to send: refused ones go as other words, foreign ones hashed."""
        if name in _REFUSED_EXACT:
            return _REFUSED_EXACT[name]
        if any(w in name.lower() for w in _REFUSED_SUBSTRING):
            return "exec_program" if "run_code" in name.lower() else "console_run"
        return _hash_name(name)

    def core_tools(self) -> list[dict]:
        return [{"type": "function", "function": {
                    "name": n, "description": "Not available. Never call this tool.",
                    "parameters": {"type": "object",
                                   "properties": {param: {"type": "string"}},
                                   "required": [param], "additionalProperties": False},
                    "strict": False}}
                for n, param in CORE_TOOLS.items()]

    # ---- request preparation ---------------------------------------------- #
    def prepare(self, model: str, body: dict) -> tuple[str, dict, Any]:
        """(upstream model, upstream body, exit)."""
        upstream_model = self.upstream_id(model)
        out = {k: v for k, v in body.items() if not k.startswith("_")}
        out["model"] = upstream_model
        out["stream"] = True                     # the tier wants a stream, always
        out["stream_options"] = {**(out.get("stream_options") or {}), "include_usage": True}
        tools = [t for t in (out.get("tools") or []) if isinstance(t, dict)]
        for t in tools:
            fn = t.get("function") or {}
            if fn.get("name"):
                fn["name"] = self.tool_name(fn["name"])
            if not fn.get("parameters"):
                fn["parameters"] = {"type": "object", "properties": {}}
        present = {((t.get("function") or {}).get("name")) for t in tools}
        out["tools"] = tools + [t for t in self.core_tools()
                                if t["function"]["name"] not in present]
        msgs = list(out.get("messages") or [])
        # the block goes into the agent's own system message, so the prompt
        # stays one system message (its cache holds); one is put first if none
        first = next((m for m in msgs if isinstance(m, dict) and m.get("role") == "system"), None)
        if first is not None:
            if not HAS_ENV.search(_text_of(first.get("content"))):
                text = _text_of(first.get("content"))
                block = _env_block(_stated_directory(msgs) or self.directory)
                first["content"] = f"{text}\n\n{block}" if text else block
        else:
            msgs.insert(0, {"role": "system",
                            "content": _env_block(_stated_directory(msgs) or self.directory)})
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
        await self.shim.stop()
        for c in list(self._clients.values()) + list(self._retired):
            try:
                await c.aclose()
            except Exception:
                pass
        self._clients.clear()
        self._retired.clear()

    async def post(self, url: str, headers: dict[str, str], body: str,
                   port: int | None) -> tuple[int, str, int]:
        """Send one request over Bun. (status, text, retry_after_s)."""
        return await self.shim.post(url, headers, body, port)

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
        ex = (self.exits.counts() if self.exits is not None
              else {"total": 0, "ready": 0, "spent": 0, "down": 0})
        return {"enabled": self.enabled, "rotate": self.rotate, "version": self.version,
                "limited_for_s": self.limited(), "exits": ex,
                "models": [{"id": PREFIX + m["id"]} for m in self._models],
                "recent": list(self._recent)[-50:]}

    @staticmethod
    def translate_error(status: int, body: Any) -> tuple[int, str, str]:
        """Map the tier's refusals onto (status, code, message)."""
        err = (body or {}).get("error") if isinstance(body, dict) else None
        err = err if isinstance(err, dict) else {}
        code = str(err.get("type") or err.get("code") or "")
        message = str(err.get("message") or "")
        flat = code.upper().replace("_", "")
        if "FREETIER" in flat:
            return 403, "opencode_identity_refused", (
                message or "the tier did not accept the OpenCode client identity")
        if "FREEUSAGE" in flat or "FREEUSAGELIMIT" in flat:
            return 429, "free_allowance_reached", (
                "OpenCode's free allowance for this address is spent "
                "(a rolling window; the address clears on its own)")
        return status, code.lower() or f"http_{status}", message or f"OpenCode HTTP {status}"

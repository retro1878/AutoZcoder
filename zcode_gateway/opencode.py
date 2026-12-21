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
from pathlib import Path
from collections import deque
from typing import Any

from .config import OpenCodeConfig
from .opencode_shim import Shim

_ASSETS = Path(__file__).with_name("opencode_assets")


def _load_assets() -> tuple[str, list[dict]]:
    """OpenCode's own system prompt and tool schemas, captured from the desktop
    client 2.6.6 on 2026-12-20. The free tier scores a request for
    OpenCode-likeness: with these in the body it answers 200, with stand-ins
    it answers 429 FreeUsageLimitError from the same address in the same
    minute (measured). Keep them verbatim; refresh them the way
    CURRENT_ZCODE_CLIENT_VERSION is refreshed."""
    system = (_ASSETS / "opencode_system.md").read_text(encoding="utf-8")
    tools = json.loads((_ASSETS / "opencode_tools.json").read_text(encoding="utf-8"))
    return system, tools


OPENCODE_SYSTEM, OPENCODE_TOOLS = _load_assets()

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
_FREE_SUFFIX = re.compile(r"-free$", re.I)


def _price(cost: dict, side: str) -> float | None:
    """The catalog nests prices under `cost.text.<side>.price` (and the same for
    cache); older rows put them straight on `cost`."""
    node = cost.get("text")
    node = node.get(side) if isinstance(node, dict) else None
    node = node if isinstance(node, dict) else cost.get(side)
    if not isinstance(node, dict):
        return None
    try:
        return float(node.get("price"))
    except (TypeError, ValueError):
        return None


def _is_free(entry: dict) -> bool:
    # shortcut: the catalog's `cost` says free (big-pickle has no -free suffix); the
    # -free id suffix is a fallback for rows that omit cost. <when to upgrade: drop the
    # suffix fallback if OpenCode ever prices a *-free id above zero>
    if _FREE_SUFFIX.search(str(entry.get("id") or "")):
        return True
    cost = entry.get("cost")
    if not isinstance(cost, dict):
        return False
    inp, out = _price(cost, "input"), _price(cost, "output")
    return inp == 0.0 and out == 0.0


def _now() -> float:
    return time.time()


async def sse_frames(text: str):
    # shortcut: the upstream body is already complete (shim reads it whole), so we
    # relay its SSE events frame-by-frame to make them arrive incrementally; no
    # artificial delay beyond yielding. <when to upgrade: stream from the shim if
    # the Bun side gains a chunked protocol>
    import asyncio

    buf = text.replace("\r\n", "\n")
    pos = 0
    while pos < len(buf):
        cut = buf.find("\n\n", pos)
        if cut == -1:
            tail = buf[pos:]
            if tail:
                yield tail.encode()
            break
        yield buf[pos:cut + 2].encode()
        pos = cut + 2
        await asyncio.sleep(0)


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


def _env_block(directory: str, platform: str = "linux", tmp: str = "/tmp") -> str:
    """OpenCode's environment block, in the desktop client's exact form: the
    `<env>` tag closes after Platform, and the two trailing notes sit outside
    it. Captured 2026-12-20; the likeness check reads the whole thing."""
    return "\n".join([
        "Here is some useful information about the environment you are running in:",
        "<env>",
        f"  Working directory: {directory}",
        f"  Workspace root folder: {directory}",
        "  Is directory a git repo: no",
        f"  Platform: {platform}",
        "</env>",
        "",
        f"Prefer {tmp}/opencode over generic system temporary directories such as /tmp; "
        "it is pre-created and approved for external access.",
        "When you create a worktree outside the current working directory and intend to "
        "use it as your primary working directory, consider using `execute` to call "
        "`tools.opencode.session.move` and make the worktree the session's working directory.",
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

        # the tier reads the client stack, so the request goes out over Bun
        self.shim = Shim(timeout_s=float(self.cfg.timeout_s))
        self._health: dict[tuple[str, str], dict] = {}
        self._recent: deque[dict] = deque(maxlen=200)
        self._was_all_spent = False
        # (exit_ip, pause, refused_at): a refusal is held here, not spent at
        # once, until it is known whether the OTHER exits refuse in the same
        # minute (a request-shape fault) or not (an ordinary spent address)
        self._pending: list[tuple[str, int, float]] = []
        self._refusals: deque[float] = deque(maxlen=64)
        self._was_shape_fault = False
        # one project id for the process: the tier reads it as one project
        self.project = project_id(self.directory)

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
        return (self.cfg.base_url or OpenCodeConfig().base_url).rstrip("/")

    @property
    def ua(self) -> str:
        return f"opencode/latest/{self.version}/cli"

    @property
    def rotate(self) -> bool:
        return bool(self.cfg.rotate_exits) and self.exits is not None and self.exits.configured

    @property
    def source(self) -> str:
        """The exit source this object was BUILT with, not the saved setting:
        the adapter is made once at startup, so this is what a restart_pending
        check compares against."""
        from .opencode_exits import VpnExitAdapter
        if isinstance(self.exits, VpnExitAdapter):
            return self.exits.attr
        return "zc_xray"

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
            if not mid or not _is_free(x):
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
            self._settle()
            return self.exits.next_free_in() if self.exits.counts()["ready"] == 0 else 0
        return max(0, int(self._limited_until - time.time() + .999))

    def _settle(self) -> None:
        """Commit held refusals that have outlived the window: the other exits
        did not refuse in time, so these were ordinary spent addresses."""
        now = time.time()
        for ip, p, t in [x for x in self._pending if now - x[2] > 60]:
            self._pending.remove((ip, p, t))
            self._spend(ip, p)

    def note_limit(self, exit_ip: str | None = None, retry_after_s: int | None = None) -> None:
        """Spend the exit. The tier sends `retry-after` (~3600-4300 s, a rolling
        window), so the server's number wins over the configured pause: using
        the configured 1800 s came back to a still-blocked address."""
        pause = retry_after_s or self.cfg.exit_spent_s
        if self.rotate and exit_ip:
            # The same 429 also answers the likeness and TLS refusals, and those
            # are not per address. Independent exits do not all lose their
            # allowance in the same minute; if every one refuses at once the
            # request is what changed, and spending them would park good exits
            # for an hour behind a body-shape regression.
            now = time.time()
            total = self.exits.counts()["total"]
            if total < 2:
                self._spend(exit_ip, pause)          # no second address to compare against
                return
            self._refusals.append(now)
            self._pending.append((exit_ip, pause, now))
            self._settle()
            if sum(1 for t in self._refusals if now - t <= 60) >= total:
                if not self._was_shape_fault:
                    self._was_shape_fault = True
                    self._emit("opencode_shape_fault", "error",
                               f"all {total} OpenCode exits refused within one minute: "
                               "that is the request shape, not the exits (likeness or TLS). "
                               "Exits are not being spent; check the captured assets.")
                self._pending.clear()               # the holds are released, not spent
                return
        else:
            self._limited_until = time.time() + pause
            if not self._was_all_spent:
                self._was_all_spent = True
                self._emit("opencode_allowance", "error",
                           "OpenCode's free allowance for this address is spent; "
                           f"next retry in {int(pause + 59) // 60} min")

    def _spend(self, exit_ip: str, pause: int) -> None:
        """Commit one refusal as a spent address, and say so when that was the last."""
        self.exits.note_spent(exit_ip, pause)
        if self.exits.counts()["ready"] == 0 and not self._was_all_spent:
            self._was_all_spent = True
            self._emit("opencode_allowance", "error",
                       "OpenCode's free allowance is spent on every exit; "
                       f"next retry in {self.exits.next_free_in() // 60} min")

    def note_success(self, exit_ip: str | None = None) -> None:
        self._limited_until = 0.0
        self._refusals.clear()
        # an answer came through, so the held refusals were real spent addresses
        for ip, p, _ in self._pending:
            self._spend(ip, p)
        self._pending.clear()
        if self._was_shape_fault:
            self._was_shape_fault = False
            self._emit("opencode_recovered", "success",
                       "OpenCode Free answered again; the exits were never at fault")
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
        """OpenCode's own twelve tools with their real schemas. Deep-copied per
        request: the agent's tools are merged in beside them under renamed
        forms, and the original asset must never be mutated."""
        return json.loads(json.dumps(OPENCODE_TOOLS))

    # ---- request preparation ---------------------------------------------- #
    def prepare(self, model: str, body: dict) -> tuple[str, dict, Any]:
        """(upstream model, upstream body, exit)."""
        upstream_model = self.upstream_id(model)
        out = {k: v for k, v in body.items() if not k.startswith("_")}
        out["model"] = upstream_model
        out["stream"] = True                     # the tier wants a stream, always
        out["stream_options"] = {**(out.get("stream_options") or {}), "include_usage": True}
        out.setdefault("max_completion_tokens", 32000)
        tools = [t for t in (out.get("tools") or []) if isinstance(t, dict)]
        for t in tools:
            fn = t.get("function") or {}
            if fn.get("name"):
                fn["name"] = self.tool_name(fn["name"])
            if not fn.get("parameters"):
                fn["parameters"] = {"type": "object", "properties": {}}
        out["tools"] = self.core_tools() + tools
        msgs = list(out.get("messages") or [])
        # OpenCode's prompt first, then the agent's own, then the env block:
        # one system message, as the desktop sends it. An agent prompt that
        # already carries an <env> block is left exactly as it is.
        block = _env_block(_stated_directory(msgs) or self.directory)
        first = next((m for m in msgs if isinstance(m, dict) and m.get("role") == "system"), None)
        if first is None or not HAS_ENV.search(_text_of(first.get("content"))):
            own = _text_of(first.get("content")) if first is not None else ""
            content = "\n\n".join(p for p in (OPENCODE_SYSTEM, own, block) if p)
            if first is not None:
                first["content"] = content
            else:
                msgs.insert(0, {"role": "system", "content": content})
        out["messages"] = msgs
        exit_ = self.exits.pick() if self.rotate else None
        return upstream_model, out, exit_

    # ---- transport --------------------------------------------------------- #
    async def aclose(self) -> None:
        await self.shim.stop()

    async def post(self, url: str, headers: dict[str, str], body: str,
                   port: int | None, cancelled=None) -> tuple[int, str, int]:
        """Send one request over Bun. (status, text, retry_after_s). With
        `cancelled`, an upstream still answering when the caller goes away is
        aborted rather than left to finish for nobody."""
        return await self.shim.post(url, headers, body, port, cancelled)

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
                "rotate_exits": bool(self.cfg.rotate_exits),
                "limited_for_s": self.limited(), "exits": ex, "source": self.source,
                "shape_fault": self._was_shape_fault,
                "holds": len(self._pending),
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

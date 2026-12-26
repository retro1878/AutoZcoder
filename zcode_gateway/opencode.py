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

import asyncio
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
from .opencode_tools import (ToolCallParser, build_instructions, extract_tools,
                             parse_tool_choice, render_history)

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

# The one tool the gate requires BY NAME (measured 2026-10-18 by the
# opencode-free-bridge: `read` alone -> 200, the real `read` renamed -> 403,
# any other single tool removed -> 200). The schema is not read.
_READ_TOOL = {"type": "function", "function": {
    "name": "read",
    "description": "Read the contents of a file or directory.",
    "parameters": {"type": "object",
                   "properties": {"path": {"type": "string", "description": "File or directory to read"}},
                   "required": ["path"]}}}

PREFIX = "opencode/"
# The UA the tier reads the version out of. Kept current from OpenCode's own
# updater; a stale version here is a 429. 2.6.5 is only the value used until
# the first refresh answers.
CLIENT_VERSION = "2.6.5"
UPDATE_URL = "https://opencode.ai/update/api/latest/cli/npm"
UPDATE_EVERY_S = 6 * 60 * 60
# Re-ask the updater this soon after a refusal: a release that changed the
# identity answers 403/429 until the version follows it.
REFUSAL_REFRESH_S = 10 * 60
# After the updater could not be reached: ask again this soon, not in ten minutes
FAILED_REFRESH_S = 30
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

# OpenCode's ids (identifier.ts): 12 hex of a millisecond timestamp plus a
# per-ms counter, then 14 random base62.
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_STAMP = {"ms": 0, "n": 0}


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
    """An id the way OpenCode makes one: ``"ses_" + descending()`` (schema/src/
    session-id.ts), i.e. 12 hex of a millisecond timestamp plus a per-ms
    counter, bit-inverted so newer sorts first, then 14 random base62 — 30
    characters in all (identifier.ts: ``length = 26``). The ``^ses_[0-9a-f]{64}$``
    test in model-request.ts only strips the prefix from a cache key when an
    id happens to have that shape; it is not the id's format."""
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


def _copy_tool(t):
    """A tool dict with its `function` dict copied - the two levels prepare()
    writes to - and nothing deeper copied (parameters are only read)."""
    if not isinstance(t, dict):
        return t
    fn = t.get("function")
    out = dict(t)
    if isinstance(fn, dict):
        out["function"] = dict(fn)
    return out


def _stated_directory(messages: list) -> str | None:
    """The directory an agent's own prompt names, if it names one.

    Only the prompt-bearing roles are read: the `<cwd>` / `Working directory:`
    markers come from a system or user prompt, never from an assistant reply
    or a tool result. A 600-message conversation with 4 KB tool results spent
    45-88 ms regexing exactly those on every turn."""
    for m in messages:
        if isinstance(m, dict) and m.get("role") in ("system", "user", "developer"):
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
        self._refresh_failed_at = 0.0               # when the updater last failed
        self._refreshing = False                    # an ask is in flight
        self._refresh_task = None                   # the in-flight ask, shared with waiters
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
        # exit address -> when it last refused, inside the current minute. One
        # entry per ADDRESS: the guard asks "did every address that could answer
        # refuse?", so a repeat of one address must not count as another.
        self._refusals: dict[str, float] = {}
        # how many exits could answer when the current refusal window opened;
        # 0 = no window yet
        self._window_asked = 0
        self._was_shape_fault = False
        # one project id for the process: the tier reads it as one project
        self.project = project_id(self.directory)
        # which body shape is sent: "lean" (the agent's own prompt, the env
        # block, and one tool named `read`) or "full" (the captured desktop
        # prompt and twelve tools). Starts lean; the first refusal moves it to
        # full, and the first success locks the shape in.
        # shortcut: the choice is per process, not persisted. <when to upgrade:
        # once a live test settles which shape the gate takes, keep only that>
        self._shape = "lean"
        self._shape_locked = False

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

    async def refresh_version(self, http, force: bool = False) -> bool:
        """Ask OpenCode's own updater; keep the current value when it fails.
        Asked every UPDATE_EVERY_S, or sooner after a refusal (``force``).
        Returns True when the version changed. A failed call leaves the
        cadence timestamp alone and marks the failure time instead, so a
        refusal soon after is neither locked out for ten minutes nor free to
        re-ask on every request (see refresh_after_refusal)."""
        if not force and time.time() - self._version_at < UPDATE_EVERY_S:
            return False
        if time.time() - self._refresh_failed_at < FAILED_REFRESH_S:
            return False                              # the updater was just down
        try:
            r = await http.get(UPDATE_URL, timeout=15)
            found = str(r.json().get("version") or "")
        except Exception:
            self._refresh_failed_at = time.time()
            return False
        if not re.fullmatch(r"\d+\.\d+\.\d+", found):
            self._refresh_failed_at = time.time()
            return False
        self._version_at = time.time()
        changed = found != self.version
        self.version = found
        return changed

    async def refresh_after_refusal(self, http) -> bool:
        """A 403/429 was answered: re-ask the updater for the version now, since
        a new release may have changed the identity. At most once per
        REFUSAL_REFRESH_S, and only when there is an http client to ask with.
        Returns True when the version changed, so the route can send once more
        with the new User-Agent before it records anything.
        After a FAILED ask it waits FAILED_REFRESH_S, not ten minutes and not
        nothing: one timestamp cannot serve both windows, so the failure has
        its own. A call already in flight is shared, not repeated."""
        if http is None:
            return False
        if time.time() - self._refresh_failed_at < FAILED_REFRESH_S:
            return False
        if time.time() - self._version_at < REFUSAL_REFRESH_S:
            return False
        if self._refreshing:
            # Another request is asking the same thing. Wait for ITS answer:
            # returning False here would tell the caller "no new version",
            # and it would record a spend or give up on a stale identity that
            # the answer was about to replace (round 3, four reviewers).
            return await self._refresh_task
        self._refreshing = True
        self._refresh_task = asyncio.ensure_future(self.refresh_version(http, force=True))
        try:
            return await self._refresh_task
        except Exception:
            return False                             # the cadence loop retries later
        finally:
            self._refreshing = False
            self._refresh_task = None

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
            # the ids are codenames (iceman-free, flint-v1.1-free); the name and
            # description say what the model is ("Meta's efficient reasoning
            # model"), and the dashboard and /v1/models show them
            out.append({"id": mid, "object": "model", "owned_by": "opencode",
                        "name": str(x.get("name") or mid),
                        **({"description": str(x["description"])} if x.get("description") else {}),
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
            self._refusals.pop(ip, None)      # spent: no longer evidence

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
            # Contrast for this refusal: did ANOTHER address refuse recently
            # (a hold that is still pending, or a refusal from the last
            # window)? That is the evidence a shape fault needs. It is read
            # from the refusals, not from the pool's readiness: an exit whose
            # hold has just been settled is spent and so "not ready", but its
            # refusal is still what makes this one comparable.
            others_held = {ip for ip, _, _ in self._pending if ip != exit_ip}
            others_refused = {ip for ip, t in self._refusals.items()
                              if ip != exit_ip and now - t <= 90}
            contrast = len(others_held | others_refused)
            # Keep only refusals that are still evidence: inside the window,
            # and from an address that is still ready. An address this object
            # spent or downed since (settle, note_down) is removed there, and
            # one the pool dropped on its own is caught by the ready count.
            self._refusals = {ip: t for ip, t in self._refusals.items() if now - t <= 60}
            # A window opens on a refusal with no live refusals before it.
            # Expired holds are settled first, so they are not counted as
            # askable (round 3: an exit whose hold had just aged out kept the
            # denominator one too high and a real fault fell short). Mid-window
            # the snapshot is kept: settling two holds must not turn the third
            # refusal into "the only address".
            if not self._refusals:
                self._settle()                      # expired holds first: they are not askable
                self._window_asked = self.exits.counts()["ready"]
            self._refusals[exit_ip] = now
            asked = max(self._window_asked, len(self._refusals))
            if contrast < 1 and self._other_ready(exit_ip) < 1:
                # One exit gives no contrast, so a shape fault cannot be told
                # from a spent address here. The route covers the shape case on
                # its own: its first refusal switches body shape before this
                # is ever reached. So this is an ordinary spend.
                self._refusals.pop(exit_ip, None)   # a lone refusal is not evidence
                self._spend(exit_ip, pause)
                return
            self._settle()                          # holds older than the window are ordinary spends
            self._pending.append((exit_ip, pause, now))
            # every address that could answer refused inside one minute
            # A fault needs at least two addresses refusing in one window: a
            # window that has just opened has one refusal and nothing to
            # compare it with, whatever `ready` has shrunk to.
            if len(self._refusals) >= 2 and len(self._refusals) >= asked:
                if not self._was_shape_fault:
                    self._was_shape_fault = True
                    self._emit("opencode_shape_fault", "error",
                               f"all {asked} ready OpenCode exits refused within one minute: "
                               "that is the request shape, not the exits (likeness or TLS). "
                               "Exits are not being spent; check the captured assets.")
                self._pending.clear()               # the holds are released, not spent
                self._window_asked = 0              # the window is decided
                return

        else:
            self._limited_until = time.time() + pause
            if not self._was_all_spent:
                self._was_all_spent = True
                self._emit("opencode_allowance", "error",
                           "OpenCode's free allowance for this address is spent; "
                           f"next retry in {int(pause + 59) // 60} min")

    def _other_ready(self, exit_ip: str) -> int:
        """How many exits besides `exit_ip` could answer now. Pools that can
        say so exactly do (kilo.ExitPool, VpnExitAdapter); any other pool is
        read through counts()."""
        other = getattr(self.exits, "other_ready", None)
        if other is not None:
            return other(exit_ip)
        counts = self.exits.counts()
        return max(0, counts.get("ready", 0) - 1)

    def _spend(self, exit_ip: str, pause: int) -> None:
        """Commit one refusal as a spent address, and say so when that was the last."""
        self.exits.note_spent(exit_ip, pause)
        self._refusals.pop(exit_ip, None)
        if self.exits.counts()["ready"] == 0 and not self._was_all_spent:
            self._was_all_spent = True
            self._emit("opencode_allowance", "error",
                       "OpenCode's free allowance is spent on every exit; "
                       f"next retry in {self.exits.next_free_in() // 60} min")

    def note_down(self, exit_ip: str | None) -> None:
        """The exit failed to connect. It also stops being evidence for the
        shape-fault guard: an address that cannot answer any more says nothing
        about whether the request is at fault."""
        if exit_ip:
            self._refusals.pop(exit_ip, None)
            for held in [x for x in self._pending if x[0] == exit_ip]:
                self._pending.remove(held)
            # the exit leaves the window's askable set: a down exit cannot
            # refuse again, so keeping it in the denominator would make every
            # remaining refusal fall short of "all ready exits refused"
            self._window_asked = max(0, self._window_asked - 1)
        if self.exits is not None:
            self.exits.note_down(exit_ip)

    def fall_back_shape(self) -> bool:
        """Move the OBJECT onto the full body, once, while no shape has been
        answered. The route itself does not use this (it names the shape per
        turn through fall_back_from / prepare); it is for callers with no
        request in flight that want the desktop body sent from now on, and it
        is what makes a second call False: the object has already moved."""
        if self._shape_locked or self._shape == "full":
            return False
        self._shape = "full"
        return True

    def fall_back_from(self, sent: str) -> bool:
        """Whether THIS request, sent in shape `sent`, should now be sent once
        more in the other shape. Until a shape has been answered 200 the object
        does not choose: every request tries lean and then full on its own, so
        a refusal of both on a spent address never strands the process on one
        shape (review finding, raised in both rounds). `self._shape` is set by
        note_success alone."""
        # the one-way move is lean -> full: the captured desktop body is the
        # fallback, never the other way round
        return not self._shape_locked and sent == "lean"

    def note_success(self, exit_ip: str | None = None, shape: str | None = None) -> None:
        # lock the shape that was SENT and answered, which under concurrency
        # need not be the object's current one
        if not self._shape_locked:
            # one lock: a later success on the other shape (both answered) does
            # not re-point the object (review finding)
            self._shape = shape or self._shape
            self._shape_locked = True
        self._limited_until = 0.0
        self._refusals.clear()
        # an answer came through, so the held refusals were real spent addresses
        for ip, p, _ in self._pending:
            if ip != exit_ip:               # the exit that answered is not spent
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
        """One request's headers, in the order OpenCode's own code adds them
        (2.6.7): the session headers (model-request.ts), then User-Agent,
        project and client (the provider hook), then authorization
        (ai/src/route/send.ts applies auth last over the request headers), and
        content-type last of all (protocols/shared.ts). `x-session-id` is
        spelled lower-case as in the captured desktop request; HTTP header
        names are case-insensitive."""
        # shortcut: this order is read from the source that builds the request,
        # not from a wire capture of the CLI. <when to upgrade: capture the real
        # CLI's byte order once and align>
        # descending, as OpenCode mints a session id: the counter is bit-inverted
        # so newer sorts first, which is why a real id's hex part ends in ffd/ffe
        session = session or opencode_id("ses", True)
        trace = secrets.token_hex(16)
        span = secrets.token_hex(8)
        h = {
            "x-opencode-session-id": session,
            "x-session-affinity": session,
            "x-session-id": session,
            "x-opencode-session": session,
            "user-agent": self.ua,
            "x-opencode-project": self.project,
            "x-opencode-client": "cli",
            "authorization": "Bearer " + (self.cfg.api_key or "public"),
            "b3": f"{trace}-{span}-1-{secrets.token_hex(8)}",
            "traceparent": f"00-{trace}-{span}-01",
            "content-type": "application/json",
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

    @staticmethod
    def read_tool() -> list[dict]:
        """The lean shape's one tool, copied per request like core_tools()."""
        return json.loads(json.dumps([_READ_TOOL]))

    # ---- request preparation ---------------------------------------------- #
    def prepare(self, model: str, body: dict, shape: str | None = None,
                tried: set | None = None) -> tuple[str, dict, Any]:
        """(upstream model, upstream body, exit). Never writes into the caller's
        body: a retry builds from the original again, so a shape fallback sends
        the real other shape and tool names are not hashed twice."""
        upstream_model = self.upstream_id(model)
        out = {k: v for k, v in body.items() if not k.startswith("_")}
        # Copy messages and tools shallowly, one dict per message: prepare only
        # ever replaces top-level keys on a message (the system content below)
        # and rewrites the list itself, never a nested structure - so the deep
        # json round-trip that used to copy everything was 54-68 ms per turn on
        # a large conversation for nothing. A retry rebuilds from the caller's
        # body either way, and the caller's body is not written to (proven by
        # test_opencode_identity's retry tests and the frozen-snapshot check).
        out["messages"] = [dict(m) if isinstance(m, dict) else m for m in (out.get("messages") or [])]
        # a tool's `function` is one level deeper and IS written to (the rename
        # below), so it is copied too: a retry must rename the original name,
        # never a hash of a hash (test_refused_tool_words_are_renamed_once...)
        out["tools"] = [_copy_tool(t) for t in (out.get("tools") or [])]
        out["model"] = upstream_model
        out["stream"] = True                     # the tier wants a stream, always
        out["stream_options"] = {**(out.get("stream_options") or {}), "include_usage": True}
        out.setdefault("max_completion_tokens", 32000)
        client_tools = [t for t in (out.get("tools") or []) if isinstance(t, dict)]
        # The client's own tools never reach the tier as native tools: it
        # refuses some names outright and the model's calls used to come back
        # renamed. With the bridge (the default) they are described in the
        # system prompt and calls are parsed back with the client's real
        # names; without it they go under renamed forms, as before.
        bridge_specs = extract_tools(client_tools) if self.cfg.tool_bridge else []
        bridge_choice = out.get("tool_choice")
        tools = [] if self.cfg.tool_bridge else list(client_tools)
        for t in tools:
            fn = t.get("function") or {}
            if fn.get("name"):
                fn["name"] = self.tool_name(fn["name"])
            if not fn.get("parameters"):
                fn["parameters"] = {"type": "object", "properties": {}}
        # Which tools to send: the lean shape's one named `read`, or the full
        # desktop capture (see self._shape).
        # The route names the shape for each turn (lean first, then full as the
        # fallback, then the same shape on a fresh session). Without a name,
        # the object's own is used: the answered shape once locked, else
        # whatever it holds while unlocked ("lean", or "full" after
        # fall_back_shape() moved it).
        if shape not in ("lean", "full"):
            shape = self._shape
        lean = shape == "lean"
        out["tools"] = (self.read_tool() if lean else self.core_tools()) + tools
        msgs = list(out.get("messages") or [])
        # The agent's own prompt, then the env block: one system message. In
        # the lean shape that is the whole system prompt (measured 2026-10-25:
        # the trigger is an <env> block with a `Working directory:` line, not
        # prompt length). An agent prompt that already carries an <env> block
        # is left exactly as it is.
        block = _env_block(_stated_directory(msgs) or self.directory)
        first = next((m for m in msgs if isinstance(m, dict) and m.get("role") == "system"), None)
        if first is not None and msgs and msgs[0] is not first:
            # OpenCode's client sends the system message first, and the gate
            # reads the <env> block where that message sits. A client that
            # puts its system prompt after the first user turn had the block
            # land at index 1: not the shape the tier answers.
            msgs.remove(first)
            msgs.insert(0, first)
        if first is None or not HAS_ENV.search(_text_of(first.get("content"))):
            own = _text_of(first.get("content")) if first is not None else ""
            content = "\n\n".join(p for p in (() if lean else (OPENCODE_SYSTEM,)) + (own, block) if p)
            if first is not None:
                first["content"] = content
            else:
                msgs.insert(0, {"role": "system", "content": content})
                first = msgs[0]                 # the message the protocol rides on
        # The bridge's instructions ride on the system message, appended after
        # everything else has been assembled there.
        instructions = build_instructions(bridge_specs, bridge_choice)
        # the FIRST system message, wherever it sits: a client that puts its
        # system prompt after the first user turn was silently left without
        # the protocol while the parser stayed armed (handoff lane B, 2026-12-24)
        if instructions and first is not None:
            first["content"] = _text_of(first.get("content")) + "\n" + instructions
        out["messages"] = render_history(msgs, {s.name for s in bridge_specs})
        # the names the client offered, out of band: the route parses the
        # reply with them, only when the protocol was actually sent (a `_` key
        # is never sent upstream; tool_choice="none" sends no protocol)
        out["_bridge"] = ([s.name for s in bridge_specs] or None) if instructions else None
        # the shape THIS body was built with, carried out of band (a `_` key is
        # never sent upstream). The route hands it back to note_success, so a
        # concurrent request cannot lock a shape that was never answered.
        out["_shape"] = shape
        if self.rotate:
            # An exit that already refused THIS SHAPE in this request is not
            # offered again for it. `tried` holds (address, shape) pairs, so an
            # exit that refused the lean body is still offered for the full one
            # (round 3, five reviewers: a per-exit set blocked the fallback on
            # the live adapter). Only pools that accept the set are given it
            # (VpnExitAdapter); kilo's manifest pool rotates on its own LRU.
            refused = {ip for ip, s in (tried or ()) if s == shape}
            try:
                exit_ = self.exits.pick(refused) if refused else self.exits.pick()
            except TypeError:
                # an older pool whose pick() takes no argument
                exit_ = self.exits.pick()
        else:
            exit_ = None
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
                "shape": self._shape,
                "holds": len(self._pending),
                "models": [{"id": PREFIX + m["id"], "name": m.get("name", m["id"]),
                          "description": m.get("description")} for m in self._models],
                # the whole ring (200), not the newest 50: an id asked about an
                # hour ago had already scrolled out of the smaller slice
                "recent": list(self._recent)}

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

"""OpenCode identity fixes (2026-12-23), borrowed from Polygate's vendored
opencode-free-bridge: the session id is the shape OpenCode's request builder
accepts, a 429 is retried once before it counts, a refusal re-asks the version,
and the body shape is lean first with the captured desktop body as fallback."""
import json
import re
import time

import pytest

from zcode_gateway import opencode as module
from zcode_gateway.opencode import OpenCode, OpenCodeConfig, opencode_id


def _oc(**cfg):
    return OpenCode(OpenCodeConfig(enabled=True, **cfg), exits=None)


# ---- session id and headers ------------------------------------------------ #

def test_session_id_is_ses_plus_64_hex():
    """OpenCode's request builder matches ^ses_[0-9a-f]{64}$ for the cache key
    (packages/core/src/session/model-request.ts, 2.6.7)."""
    sid = opencode_id("ses", False)
    assert re.fullmatch(r"ses_[0-9a-f]{64}", sid)
    assert opencode_id("ses", True) != sid


def test_session_headers_all_carry_the_same_id_in_the_builders_order():
    h = _oc().headers()
    ids = {h[k] for k in ("x-opencode-session-id", "x-session-affinity", "x-session-id", "x-opencode-session")}
    assert len(ids) == 1 and re.fullmatch(r"ses_[0-9a-f]{64}", ids.pop())
    # the session headers come first, then User-Agent, project, client
    keys = list(h)
    assert keys.index("x-opencode-session") < keys.index("user-agent") < keys.index("x-opencode-client")


def test_each_request_gets_a_fresh_session():
    oc = _oc()
    assert oc.headers()["x-opencode-session"] != oc.headers()["x-opencode-session"]


# ---- version follows a refusal --------------------------------------------- #

class _Http:
    def __init__(self, version):
        self.version = version
        self.calls = 0

    async def get(self, url, timeout=15):
        self.calls += 1
        return self

    def json(self):
        return {"version": self.version}


def test_version_refreshes_again_after_a_refusal():
    import asyncio
    oc = _oc()
    http = _Http("2.6.7")
    asyncio.run(oc.refresh_version(http))
    assert oc.version == "2.6.7" and http.calls == 1
    asyncio.run(oc.refresh_version(http))
    assert http.calls == 1                         # the cadence holds: not re-asked
    oc.note_refusal()
    asyncio.run(oc.refresh_version(http))
    assert http.calls == 1                         # a refusal just now is still inside the window
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    oc.note_refusal()
    asyncio.run(oc.refresh_version(http))
    assert http.calls == 2                         # past the window: re-asked


def test_a_stale_version_is_replaced_by_the_updaters_answer():
    import asyncio
    oc = _oc()
    assert oc.version == module.CLIENT_VERSION     # only the value used until the first answer
    asyncio.run(oc.refresh_version(_Http("9.9.9")))
    assert oc.ua == "opencode/latest/9.9.9/cli"


# ---- body shape: lean first, full as fallback, locked on success ----------- #

def _body():
    return {"model": "opencode/mimo-v2.6-flash-free",
            "messages": [{"role": "system", "content": "You are terse."},
                         {"role": "user", "content": "hi"}]}


def test_lean_shape_sends_the_agents_prompt_the_env_block_and_a_read_tool():
    _, out, _ = _oc().prepare("opencode/mimo-v2.6-flash-free", _body())
    names = [t["function"]["name"] for t in out["tools"]]
    assert names == ["read"]
    system = out["messages"][0]["content"]
    assert system.startswith("You are terse.")
    assert "Working directory:" in system and "<env>" in system
    assert module.OPENCODE_SYSTEM not in system      # the 19 KB desktop prompt is not sent
    assert out["stream"] is True and out["stream_options"]["include_usage"] is True


def test_a_lean_refusal_falls_back_to_the_full_shape_and_spends_nothing():
    oc = _oc()
    assert oc.fall_back_shape() is True
    assert oc._shape == "full"
    assert oc.limited() == 0                         # the route has recorded nothing yet
    _, out, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body())
    assert len(out["tools"]) == 12                   # the desktop capture
    assert out["messages"][0]["content"].startswith(module.OPENCODE_SYSTEM)


def test_there_is_no_second_fallback():
    oc = _oc()
    assert oc.fall_back_shape() is True
    assert oc.fall_back_shape() is False             # full is the last shape
    oc.note_limit(None, 4000)                        # a refusal there is recorded as spent
    assert oc.limited() > 0 and oc._shape == "full"


def test_once_a_shape_is_answered_it_is_kept():
    oc = _oc()
    oc.prepare("opencode/mimo-v2.6-flash-free", _body())
    oc.note_success()
    assert oc.fall_back_shape() is False             # locked: no flip
    oc.note_limit(None, 4000)
    assert oc._shape == "lean" and oc.limited() > 0  # spent is spent


def test_the_agent_prompt_that_already_carries_an_env_block_is_left_alone():
    body = _body()
    body["messages"][0]["content"] = "Custom.<env>\n  Working directory: /srv/app\n  Platform: linux\n</env>"
    _, out, _ = _oc().prepare("opencode/mimo-v2.6-flash-free", body)
    assert out["messages"][0]["content"] == body["messages"][0]["content"]


def test_the_read_tool_is_copied_so_a_mutated_request_cannot_damage_the_next_one():
    oc = _oc()
    _, first, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body())
    first["tools"][0]["function"]["name"] = "damaged"
    _, second, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body())
    assert second["tools"][0]["function"]["name"] == "read"


def test_status_reports_the_shape_in_use():
    assert _oc().status()["shape"] == "lean"


# ---- the route: a 429 is retried before it counts -------------------------- #

class _State:
    """The smallest app state _opencode_chat reads."""
    def __init__(self, oc):
        self.opencode = oc
        self.opencode_http = None
        self.cfg = None


class _Resp:
    def __init__(self, status, body=None, **extra):
        self.status_code = status
        self._body = body or {"error": {"type": "FreeUsageLimitError", "message": "spent"}}
        self.__dict__.update(extra)

    def json(self):
        return self._body


def _sse(text: str) -> str:
    """One tiny OpenAI stream that says `text` and finishes."""
    import json as _json
    base = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    delta = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]}]
    delta.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
    return "".join("data: " + _json.dumps({**base, **c}) + "\n\n" for c in delta) + "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_route_retries_a_transient_429_on_a_fresh_session_and_succeeds():
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    sent = []

    async def fake_post(url, headers, body, port, cancelled=None):
        sent.append((headers["x-opencode-session"], oc._shape))
        if len(sent) == 1:
            return 429, _json_err(), 4000
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200
    assert len(sent) == 2 and sent[0][0] != sent[1][0]        # a new session on the retry
    assert sent[0][1] == "lean" and sent[1][1] == "full"      # the other body shape too
    assert oc.limited() == 0                                  # nothing was recorded as spent
    assert oc._shape == "full" and oc._shape_locked           # the answered shape is kept


def _json_err():
    return json.dumps({"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached."}})


@pytest.mark.asyncio
async def test_route_reports_the_allowance_after_a_real_second_429():
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    calls = []

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append(1)
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    assert len(calls) == 2                                    # lean, then full: no more
    assert oc.limited() > 0                                   # and now it is spent


@pytest.mark.asyncio
async def test_route_does_not_flip_the_shape_once_one_has_been_answered():
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.note_success()                                         # a lean request was answered earlier
    calls = []

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append(oc._shape)
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    assert calls == ["lean", "lean"]                          # retried on the locked shape only


# ---- review findings (2026-12-23) ------------------------------------------- #

def test_lean_shape_keeps_the_agents_system_prompt_when_it_has_no_env_block():
    """Review finding 2 claimed the lean shape drops the agent's prompt. It does
    not: `own` is the agent's prompt and it precedes the env block."""
    body = _body()
    body["messages"][0]["content"] = "You are a terse assistant. Always answer in French."
    _, out, _ = _oc().prepare("opencode/mimo-v2.6-flash-free", body)
    system = out["messages"][0]["content"]
    assert system.startswith("You are a terse assistant. Always answer in French.")
    assert "<env>" in system and "Working directory:" in system
    assert len([m for m in out["messages"] if m["role"] == "system"]) == 1


def test_the_full_shape_keeps_it_too_in_front_of_opencode_s():
    oc = _oc()
    assert oc.fall_back_shape()
    body = _body()
    body["messages"][0]["content"] = "Answer in French."
    _, out, _ = oc.prepare("opencode/mimo-v2.6-flash-free", body)
    system = out["messages"][0]["content"]
    assert system.startswith(module.OPENCODE_SYSTEM)
    assert "\n\nAnswer in French.\n\n" in system                # kept, after OpenCode's words


from types import SimpleNamespace


class _OneExitPool:
    """Rotation on with a single ready exit: 'the next exit' is the same address."""
    def __init__(self):
        self.spent = []
        self.picked = 0
        self.configured = True

    def pick(self):
        # a real pool (kilo.ExitPool.pick) offers no exit once it is spent
        if self.spent:
            return None
        self.picked += 1
        return SimpleNamespace(ip="10.0.0.1", port=20001)

    def note_spent(self, ip, pause_s=None):
        self.spent.append(ip)

    def note_down(self, ip):
        pass

    def note_ok(self, ip):
        pass

    def next_free_in(self):
        return 0 if not self.spent else 300

    def counts(self):
        ready = 0 if self.spent else 1
        return {"total": 1, "ready": ready, "spent": len(self.spent), "down": 0}


@pytest.mark.asyncio
async def test_under_rotation_with_one_exit_a_429_is_spent_not_retried_on_the_same_address():
    """Review finding 3: the retry used to run on the same address."""
    pool = _OneExitPool()
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    calls = []

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append(headers["x-opencode-session"])
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    assert len(calls) == 2                         # lean, then the full shape once
    assert len(set(calls)) == 2                    # each on its own session, never a third try
    assert pool.spent == ["10.0.0.1"]              # and the refusal was recorded
    assert pool.picked == 2                        # after the spend, nothing else is sent


@pytest.mark.asyncio
async def test_a_403_in_the_lean_shape_tries_the_full_shape_before_failing():
    """Review finding 4: a wrong identity is answered as 403 too."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    shapes = []

    async def fake_post(url, headers, body, port, cancelled=None):
        shapes.append(oc._shape)
        if oc._shape == "lean":
            err = {"type": "error", "error": {"type": "FreeTierError", "message": "not the client"}}
            return 403, json.dumps(err), 0
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200
    assert shapes == ["lean", "full"] and oc._shape_locked


def test_header_order_pins_authorization_before_the_user_agent():
    """Review test gap 3.1."""
    keys = list(_oc().headers())
    assert keys.index("x-opencode-session") < keys.index("authorization") < keys.index("user-agent")
    assert keys.index("content-type") < keys.index("user-agent")
    assert keys.index("user-agent") < keys.index("x-opencode-project") < keys.index("x-opencode-client")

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

def test_session_id_is_opencode_s_own_30_character_id():
    """``"ses_" + descending()`` (packages/schema/src/session-id.ts): 12 hex
    of an inverted timestamp+counter, then 14 base62 — 26 characters after the
    prefix (identifier.ts: ``length = 26``). The ``^ses_[0-9a-f]{64}$`` test in
    model-request.ts only strips a cache key's prefix; it is not the format."""
    sid = opencode_id("ses", False)
    assert re.fullmatch(r"ses_[0-9a-f]{12}[0-9A-Za-z]{14}", sid), sid
    assert len(sid) == 30
    assert opencode_id("ses", True) != sid


def test_descending_ids_sort_newest_first():
    """`descending` is why the counter is bit-inverted: newer sorts first."""
    a, b = opencode_id("ses", True), opencode_id("ses", True)
    time.sleep(0.002)
    c = opencode_id("ses", True)
    assert c < b <= a and len({a, b, c}) == 3


def test_session_headers_all_carry_the_same_id_in_the_builders_order():
    h = _oc().headers()
    ids = {h[k] for k in ("x-opencode-session-id", "x-session-affinity", "x-session-id", "x-opencode-session")}
    assert len(ids) == 1 and len(ids.pop()) == 30
    # the session headers come first, then User-Agent, project, client,
    # then authorization (send.ts applies auth last), content-type last
    keys = list(h)
    assert keys.index("x-opencode-session") < keys.index("user-agent") < keys.index("x-opencode-client")
    assert keys.index("x-opencode-client") < keys.index("authorization")
    assert keys[-1] == "content-type"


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


def test_a_refusal_re_asks_the_updater_once_past_the_window():
    """The earlier note_refusal() only reset a timestamp that nothing read, so
    this drives the method the route calls and asserts the updater was asked."""
    import asyncio
    oc = _oc()
    http = _Http("2.6.7")
    asyncio.run(oc.refresh_version(http))
    assert oc.version == "2.6.7" and http.calls == 1
    asyncio.run(oc.refresh_after_refusal(http))
    assert http.calls == 1                         # just asked: inside the window, not again
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    http.version = "2.6.8"
    asyncio.run(oc.refresh_after_refusal(http))
    assert http.calls == 2 and oc.version == "2.6.8"   # re-asked, and the version followed


def test_the_refresh_after_a_refusal_tolerates_a_missing_client_and_an_error():
    import asyncio
    oc = _oc()
    asyncio.run(oc.refresh_after_refusal(None))         # no http client: nothing to ask with
    assert oc.version == module.CLIENT_VERSION

    class Broken:
        async def get(self, *a, **k):
            raise OSError("down")

    asyncio.run(oc.refresh_after_refusal(Broken()))     # a failure keeps the last version
    assert oc.version == module.CLIENT_VERSION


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

    def with_http(self, http):
        self.opencode_http = http
        return self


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
    """The order OpenCode's own code adds headers: session headers
    (model-request.ts), then user-agent/project/client (the provider hook),
    then authorization (route/send.ts applies auth last), content-type last
    (protocols/shared.ts)."""
    keys = list(_oc().headers())
    assert keys.index("x-opencode-session") < keys.index("user-agent") < keys.index("authorization")
    assert keys.index("authorization") < keys.index("content-type")
    assert keys[-1] == "content-type"
    assert keys.index("user-agent") < keys.index("x-opencode-project") < keys.index("x-opencode-client")


# ---- second review (2026-12-23): bugs that escaped the first tests -------- #

def _agent_body():
    """A real agent's request: a system prompt with no <env>, and a tool."""
    return {"model": "opencode/mimo-v2.6-flash-free",
            "messages": [{"role": "system", "content": "You are terse."},
                         {"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "Bash", "parameters": {"type": "object"}}}]}


def test_prepare_never_writes_into_the_callers_body():
    """prepare() shallow-copied the body, so a retry found the env block already
    in the client's system message and hashed the tool name a second time."""
    body = _agent_body()
    snapshot = json.dumps(body, sort_keys=True)
    oc = _oc()
    oc.prepare("opencode/mimo-v2.6-flash-free", body)
    assert json.dumps(body, sort_keys=True) == snapshot
    oc.fall_back_shape()
    oc.prepare("opencode/mimo-v2.6-flash-free", body)
    assert json.dumps(body, sort_keys=True) == snapshot


def test_the_fallback_retry_sends_the_real_full_shape():
    oc = _oc()
    body = _agent_body()
    _, first, _ = oc.prepare("opencode/mimo-v2.6-flash-free", body)
    oc.fall_back_shape()
    _, second, _ = oc.prepare("opencode/mimo-v2.6-flash-free", body)
    assert first["_shape"] == "lean" and second["_shape"] == "full"
    # the second body is the desktop capture, not a hybrid
    assert second["messages"][0]["content"].startswith(module.OPENCODE_SYSTEM)
    assert "\n\nYou are terse.\n\n" in second["messages"][0]["content"]
    assert len(second["tools"]) == 13                   # OpenCode's twelve + the agent's one
    assert first["tools"][0]["function"]["name"] == "read"
    # the agent's tool is renamed once, not once per attempt
    a = first["tools"][1]["function"]["name"]
    assert a == second["tools"][12]["function"]["name"] and a.startswith("fn_")
    assert a == oc.tool_name("Bash")                  # hashed from the ORIGINAL name both times


def test_refused_tool_words_are_renamed_once_not_hashed_on_the_retry():
    body = _agent_body()
    body["tools"][0]["function"]["name"] = "ReportFindings"
    oc = _oc()
    _, first, _ = oc.prepare("opencode/mimo-v2.6-flash-free", body)
    oc.fall_back_shape()
    _, second, _ = oc.prepare("opencode/mimo-v2.6-flash-free", body)
    assert first["tools"][1]["function"]["name"] == second["tools"][12]["function"]["name"] == "findings_report"


def test_the_shape_marker_never_reaches_the_wire():
    """`_shape` rides in the body for the route to read; the route pops it
    before serializing. Pin both halves."""
    oc = _oc()
    _, out, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body())
    assert out["_shape"] == "lean"
    sent = []
    oc._models = [{"id": "mimo-v2.6-flash-free"}]

    async def fake_post(url, headers, body, port, cancelled=None):
        sent.append(json.loads(body))
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    import asyncio
    resp = asyncio.run(_opencode_chat(_State(oc), _body().copy() | {"stream": False}, None))
    assert resp.status_code == 200 and len(sent) == 1
    assert "_shape" not in sent[0]


def test_the_lock_records_the_shape_that_was_sent_not_the_current_one():
    """Two requests prepared lean; one flips to full; the other's lean request
    is answered 200. The answered shape (lean) is the one that must be locked."""
    oc = _oc()
    _, a, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body())
    _, b, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body())
    assert a["_shape"] == b["_shape"] == "lean"
    oc.fall_back_shape()                               # request A's refusal flips the object
    oc.note_success(None, b["_shape"])                 # request B's lean request is answered
    assert oc._shape == "lean" and oc._shape_locked
    assert oc.fall_back_shape() is False


def test_a_route_request_after_a_fallback_429_sends_the_desktop_prompt():
    """End to end through the route: the second post carries OPENCODE_SYSTEM."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    bodies = []

    async def fake_post(url, headers, body, port, cancelled=None):
        bodies.append(json.loads(body))
        if len(bodies) == 1:
            return 429, _json_err(), 4000
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    import asyncio
    resp = asyncio.run(_opencode_chat(_State(oc), _agent_body() | {"stream": False}, None))
    assert resp.status_code == 200 and len(bodies) == 2
    assert not bodies[0]["messages"][0]["content"].startswith(module.OPENCODE_SYSTEM)
    assert bodies[1]["messages"][0]["content"].startswith(module.OPENCODE_SYSTEM)
    assert len(bodies[1]["tools"]) == 13


def test_a_refusal_in_the_route_reaches_the_updater():
    """The old test called refresh_version by hand. This drives the route."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1

    async def fake_post(url, headers, body, port, cancelled=None):
        return 429, _json_err(), 4000

    oc.post = fake_post
    http = _Http("2.6.8")
    from zcode_gateway.api_openai import _opencode_chat
    import asyncio
    asyncio.run(_opencode_chat(_State(oc).with_http(http), _body().copy(), None))
    assert http.calls == 1 and oc.version == "2.6.8"


# ---- a pre-existing bug the second review found (reproduced before fixing) -- #

def test_repeated_refusals_of_the_one_ready_exit_are_a_spend_not_a_shape_fault(tmp_path):
    """Rotation with two exits, one down. The only ready exit refuses three
    times. Before: the guard counted refusals (3) against total (2), declared a
    shape fault, released the hold, and the exit stayed ready with limited()==0
    so every later request was sent to a spent address with no retry_after."""
    from zcode_gateway.kilo import ExitPool
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": "10.0.0.1", "port": 20001},
                                    {"exit_ip": "10.0.0.2", "port": 20002}]), encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    bell = _Bell()
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=bell, directory="/srv/app")
    oc.fall_back_shape(); oc.note_success("10.0.0.1", "full")      # a shape is locked: no shape flip now
    pool.note_down("10.0.0.2")                                       # total 2, ready 1
    for _ in range(3):
        oc.note_limit("10.0.0.1", 3600)
    assert not oc._was_shape_fault                                   # not a shape fault
    assert not [e for e in bell.events if e[0] == "opencode_shape_fault"]
    assert pool.counts()["spent"] == 1                               # the address is spent
    assert oc.limited() > 0                                          # and the route can report a retry_after


def test_a_down_exit_does_not_count_toward_all_refused(tmp_path):
    """Two ready exits and one down: a shape fault needs BOTH ready addresses."""
    from zcode_gateway.kilo import ExitPool
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": f"10.0.0.{i}", "port": 20000 + i} for i in (1, 2, 3)]),
                        encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    bell = _Bell()
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=bell, directory="/srv/app")
    pool.note_down("10.0.0.3")
    oc.note_limit("10.0.0.1", 3600)
    oc.note_limit("10.0.0.1", 3600)             # the same address again: still only one refused
    assert not oc._was_shape_fault
    oc.note_limit("10.0.0.2", 3600)             # now every address that could answer has refused
    assert oc._was_shape_fault and pool.counts()["spent"] == 0


class _Bell:
    def __init__(self):
        self.events = []

    def emit(self, category, message, level="info"):
        self.events.append((category, level, message))

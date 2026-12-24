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
        # the shape SENT is in the body (the route names it per turn; the
        # object does not choose until a shape is answered)
        sent.append((headers["x-opencode-session"], json.loads(body).get("_shape") or len(json.loads(body)["tools"])))
        if len(sent) == 1:
            return 429, _json_err(), 4000
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200
    assert len(sent) == 2 and sent[0][0] != sent[1][0]        # a new session on the retry
    assert sent[1][1] == 12                                   # the retry carried the full body's 12 tools
    assert oc.limited() == 0                                  # nothing was recorded as spent
    assert oc._shape == "full" and oc._shape_locked           # the answered shape is kept


def _json_err():
    return json.dumps({"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached."}})


def _shape_of(body: str) -> str:
    """The shape a request was SENT in, read from its body: the route pops the
    `_shape` marker before the wire, so the tool count is the honest signal."""
    return "lean" if len(json.loads(body)["tools"]) == 1 else "full"


@pytest.mark.asyncio
async def test_route_reports_the_allowance_after_a_real_second_429():
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    calls = []

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append(_shape_of(body))
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    # lean, the full fallback, and the full body once more on a fresh session
    assert calls == ["lean", "full", "full"]
    assert oc.limited() > 0                                   # and now it is spent


@pytest.mark.asyncio
async def test_a_429_carries_retry_after_as_a_header_too():
    """Microsoft FreeHand retries a 429 only when the Retry-After HEADER is
    present (its gate reads the header, not the body). With the number only in
    the body it gave up and the session was lost; the header must equal the
    body's retry_after (handoff, 2026-12-24)."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]

    async def fake_post(url, headers, body, port, cancelled=None):
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    err = json.loads(resp.body)["error"]
    assert err["code"] == "free_allowance_reached"
    assert err["retry_after"] > 0
    assert resp.headers["retry-after"] == str(err["retry_after"])


def test_the_retry_after_header_tracks_the_body_number_and_is_absent_without_one():
    from zcode_gateway.api_openai import _error_response
    with_ra = _error_response(429, "free_allowance_reached", "spent", {"retry_after": 90})
    assert with_ra.headers["retry-after"] == "90"
    assert json.loads(with_ra.body)["error"]["retry_after"] == 90
    plain = _error_response(429, "free_allowance_reached", "spent")
    assert "retry-after" not in plain.headers


class _ManyExitPool:
    """Rotation on with six ready exits: a request gets four tries (tries=4)
    and runs out while two exits are still ready."""

    def __init__(self, n=6):
        self.n = n
        self.avail = [SimpleNamespace(ip=f"10.0.0.{i}", port=20000 + i) for i in range(1, n + 1)]
        self.spent = []
        self.configured = True

    def pick(self, tried=None):
        tried = tried or set()
        for x in self.avail:
            if x.ip not in self.spent and x.ip not in tried:
                return x
        return None

    def note_spent(self, ip, pause_s=None):
        self.spent.append(ip)

    def note_down(self, ip):
        pass

    def note_ok(self, ip):
        pass

    def next_free_in(self):
        return 0 if self.counts()["ready"] else 300

    def counts(self):
        return {"total": self.n, "ready": self.n - len(self.spent),
                "spent": len(self.spent), "down": 0}


@pytest.mark.asyncio
async def test_a_rotating_429_with_exits_still_ready_still_carries_retry_after():
    """The 429 FreeHand users saw: rotation on, six exits ready, each try
    answered 429. The route stops after its four tries with exits still ready,
    so limited() == 0 and the response had NO retry_after at all (body or
    header) — FreeHand's gate then gave up. It must still say when to retry."""
    pool = _ManyExitPool(6)
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]

    async def fake_post(url, headers, body, port, cancelled=None):
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    err = json.loads(resp.body)["error"]
    assert err["code"] == "free_allowance_reached"
    assert err["retry_after"] >= 1
    assert resp.headers["retry-after"] == str(err["retry_after"])
    assert pool.counts()["ready"] > 0                  # the case where limited() was 0


@pytest.mark.asyncio
async def test_route_does_not_flip_the_shape_once_one_has_been_answered():
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.note_success()                                         # a lean request was answered earlier
    calls = []

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append(_shape_of(body))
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
async def test_rotation_with_one_exit_and_a_shape_fault_spends_once_and_stops():
    """One ready exit (so "the next exit" is the same address), nothing locked,
    every try refused: lean, the full fallback, the full body once more on a
    fresh session, then the exit is spent and nothing more is sent."""
    pool = _OneExitPool()
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    calls = []

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append((headers["x-opencode-session"], _shape_of(body)))
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    assert [s for _, s in calls] == ["lean", "full", "full"]
    assert len({sid for sid, _ in calls}) == 3         # each on its own session
    assert pool.spent == ["10.0.0.1"]                  # recorded once, at the end
    assert pool.picked == 3                            # one pick per send; after the spend, none
    assert oc.limited() > 0                            # so the 429 carries a retry_after


@pytest.mark.asyncio
async def test_a_403_in_the_lean_shape_tries_the_full_shape_before_failing():
    """Review finding 4: a wrong identity is answered as 403 too."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    shapes = []

    async def fake_post(url, headers, body, port, cancelled=None):
        shapes.append(_shape_of(body))
        if _shape_of(body) == "lean":
            err = {"type": "error", "error": {"type": "FreeTierError", "message": "not the client"}}
            return 403, json.dumps(err), 0
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200
    assert shapes == ["lean", "full"] and oc._shape_locked and oc._shape == "full"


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
    # the agent's one tool is gone from the array: it rides in the prompt now
    assert len(second["tools"]) == 12                   # OpenCode's twelve
    assert first["tools"][0]["function"]["name"] == "read"
    # the agent's tool is described in the prompt, by its real name
    assert "\n### Bash" in second["messages"][0]["content"]


def test_refused_tool_words_are_renamed_once_not_hashed_on_the_retry():
    """With the bridge ON the client's tools are not sent at all; the refused
    WORDS matter only with the bridge off, where the old rename is kept."""
    body = _agent_body()
    body["tools"][0]["function"]["name"] = "ReportFindings"
    oc = _oc()
    oc.cfg.tool_bridge = False
    oc.fall_back_shape()
    _, first, _ = oc.prepare("opencode/mimo-v2.6-flash-free", body)
    _, second, _ = oc.prepare("opencode/mimo-v2.6-flash-free", body)
    # the same body twice gives the same rename, never a hash of a hash; the
    # agent's tool sits after OpenCode's twelve, so it is found by name
    assert first["tools"] == second["tools"]
    names = [t["function"]["name"] for t in first["tools"]]
    assert names.count("findings_report") == 1 and names.index("findings_report") == 12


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
    assert len(bodies[1]["tools"]) == 12              # OpenCode's twelve; the agent's ride in the prompt
    assert "### Bash" in bodies[1]["messages"][0]["content"]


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


# ---- Gemini Carbon review (2026-12-23): regressions in the fix commits ----- #

def test_headers_mint_descending_ids_as_the_real_client_does():
    """The generator was restored but called with descending=False: an ascending
    id no real client mints. Real ids end their hex part in ffd/ffe (an
    inverted counter); an ascending one ends in 001 (docs/opencode-desktop-
    capture-20261220.txt)."""
    h = _oc().headers()
    sid = h["x-opencode-session"]
    hexpart = sid[4:16]                                      # 12 hex, then 14 base62
    assert len(hexpart) == 12 and all(c in "0123456789abcdef" for c in hexpart)
    assert hexpart.endswith(("ffe", "ffd")), sid             # inverted low counter bits


def test_a_failed_updater_call_does_not_lock_the_refusal_refresh_out():
    """One failure at boot must not block refresh_after_refusal for ten minutes
    (the cadence timestamp is no longer stamped by a failure), but it must also
    not make every refusal re-ask at once: the backoff is FAILED_REFRESH_S."""
    import asyncio
    oc = _oc()

    class Down:
        async def get(self, *a, **k):
            raise OSError("down")

    asyncio.run(oc.refresh_version(Down()))
    assert oc._version_at == 0.0 and oc._refresh_failed_at > 0
    http = _Http("2.6.8")
    assert asyncio.run(oc.refresh_after_refusal(http)) is False     # inside the backoff
    oc._refresh_failed_at = time.time() - module.FAILED_REFRESH_S - 1
    assert asyncio.run(oc.refresh_after_refusal(http)) is True and oc.version == "2.6.8"


def test_refresh_reports_whether_the_version_changed():
    import asyncio
    oc = _oc()
    assert asyncio.run(oc.refresh_version(_Http("2.6.7"))) is True
    assert asyncio.run(oc.refresh_version(_Http("2.6.7"), force=True)) is False   # same answer


def test_an_exit_spent_earlier_is_not_evidence_for_the_shape_guard(tmp_path):
    """asked = ready + spent counted exits that cannot answer any more. With
    .1 and .2 spent half an hour ago and .3 refusing now, asked was 3, so .3 was
    HELD instead of spent: it stayed ready, limited() was 0, and every request
    hammered it four more times."""
    from zcode_gateway.kilo import ExitPool
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": f"10.0.0.{i}", "port": 20000 + i} for i in (1, 2, 3)]),
                        encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    bell = _Bell()
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=bell, directory="/srv/app")
    oc.fall_back_shape(); oc.note_success("10.0.0.1", "full")     # shape locked
    pool.note_spent("10.0.0.1", 1800)
    pool.note_spent("10.0.0.2", 1800)                             # ready = 1, spent = 2
    oc.note_limit("10.0.0.3", 4000)
    assert pool.counts()["spent"] == 3                            # .3 is spent, not held
    assert not oc._was_shape_fault
    assert oc.limited() > 0                                       # the route can report retry_after


def test_the_shape_guard_still_needs_every_ready_address(tmp_path):
    """Two ready, one spent earlier: both READY ones must refuse for a fault."""
    from zcode_gateway.kilo import ExitPool
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": f"10.0.0.{i}", "port": 20000 + i} for i in (1, 2, 3)]),
                        encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=_Bell(), directory="/srv/app")
    pool.note_spent("10.0.0.3", 1800)
    oc.note_limit("10.0.0.1", 3600)
    assert not oc._was_shape_fault
    oc.note_limit("10.0.0.2", 3600)
    assert oc._was_shape_fault and pool.counts()["spent"] == 1    # only the earlier spend


def test_two_concurrent_lean_requests_each_get_their_fallback():
    """Two requests both sent lean: each refusal is allowed its own fallback,
    because the decision is per request (the sent shape), not the object's."""
    oc = _oc()
    assert oc.fall_back_from("lean") is True  # request A: sent lean, refused -> fallback due
    assert oc.fall_back_from("lean") is True  # request B: sent lean too -> its fallback is due as well
    assert oc.fall_back_from("full") is False # B's retry was sent full: nothing further
    assert oc._shape == "lean"                 # the object still has not chosen


@pytest.mark.asyncio
async def test_a_new_version_after_a_refusal_is_sent_before_failing():
    """The updater answers 2.6.8 after a 429 on a locked shape: the route used
    to record the spend without ever sending the new User-Agent."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.note_success(None, "lean")             # locked
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    uas = []

    async def fake_post(url, headers, body, port, cancelled=None):
        uas.append(headers["user-agent"])
        return (429, _json_err(), 4000) if len(uas) == 1 else (200, _sse("ok"), 0)

    oc.post = fake_post
    http = _Http("2.6.8")
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc).with_http(http), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200
    assert uas == [f"opencode/latest/{module.CLIENT_VERSION}/cli", "opencode/latest/2.6.8/cli"]
    assert oc.limited() == 0                                  # nothing was spent


@pytest.mark.asyncio
async def test_a_definitive_403_under_rotation_is_not_repeated_at_every_exit():
    """The same refused identity used to be sent to all four tries (and four
    times to one IP on a single-exit pool), spending their allowances."""
    from types import SimpleNamespace

    class _FourExits:
        configured = True
        def __init__(self): self.calls = 0
        def pick(self):
            self.calls += 1
            return SimpleNamespace(ip=f"10.0.0.{self.calls}", port=20000 + self.calls)
        def note_spent(self, ip, pause_s=None): pass
        def note_down(self, ip): pass
        def note_ok(self, ip): pass
        def next_free_in(self): return 0
        def counts(self): return {"total": 4, "ready": 4, "spent": 0, "down": 0}

    pool = _FourExits()
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")         # full is locked

    async def fake_post(url, headers, body, port, cancelled=None):
        err = {"type": "error", "error": {"type": "FreeTierError", "message": "no"}}
        return 403, json.dumps(err), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 403
    assert pool.calls == 1                                     # one try, not four


@pytest.mark.asyncio
async def test_rotation_with_one_exit_retries_a_transient_429_on_a_fresh_session():
    """The measured 1-in-12 false 429: with a single ready exit the next exit
    IS that address, so it behaves like direct mode and retries once first."""
    pool = _OneExitPool()
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")         # locked: no shape flip in the way
    sessions = []

    async def fake_post(url, headers, body, port, cancelled=None):
        sessions.append(headers["x-opencode-session"])
        return (429, _json_err(), 4000) if len(sessions) == 1 else (200, _sse("ok"), 0)

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200
    assert len(sessions) == 2 and sessions[0] != sessions[1]
    assert pool.spent == [] and oc.limited() == 0


# ---- round 2 (13 reviews, 2026-12-23): bugs that escaped round 1 ------------ #

def test_a_failed_updater_ask_backs_off_instead_of_re_asked_on_every_refusal():
    """Six reviewers: one timestamp served a 10-minute window and a 30-second
    backoff, so after a failure every refusal re-asked the updater at once."""
    import asyncio
    oc = _oc()
    calls = []

    class Flaky:
        def __init__(self):
            self.up = False

        async def get(self, *a, **k):
            calls.append(1)
            if not self.up:
                raise OSError("down")
            return _Http("2.6.8")

    http = Flaky()
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    assert asyncio.run(oc.refresh_after_refusal(http)) is False
    assert len(calls) == 1
    asyncio.run(oc.refresh_after_refusal(http))          # 0 s later
    asyncio.run(oc.refresh_after_refusal(http))          # again
    assert len(calls) == 1                              # held back by FAILED_REFRESH_S
    oc._refresh_failed_at = time.time() - module.FAILED_REFRESH_S - 1
    http.up = True
    assert asyncio.run(oc.refresh_after_refusal(http)) is True and oc.version == "2.6.8"
    assert len(calls) == 2


def test_a_failed_ask_does_not_lock_the_refusal_refresh_out_for_ten_minutes():
    """The other half of the same bug (Gemini round 1): the cadence timestamp
    must not be stamped by a failure."""
    import asyncio
    oc = _oc()

    class Down:
        async def get(self, *a, **k):
            raise OSError("down")

    asyncio.run(oc.refresh_version(Down()))
    assert oc._version_at == 0.0                        # not stamped by the failure
    assert oc._refresh_failed_at > 0


def test_a_malformed_version_is_a_failure_not_a_change():
    import asyncio
    oc = _oc()
    http = _Http("2.7.0-rc.1")
    assert asyncio.run(oc.refresh_version(http, force=True)) is False
    assert oc.version == module.CLIENT_VERSION and oc._refresh_failed_at > 0


def test_concurrent_refusals_share_one_updater_call():
    import asyncio
    oc = _oc()
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    calls = []
    gate = asyncio.Event()

    class Slow:
        async def get(self, *a, **k):
            calls.append(1)
            await gate.wait()
            return _Http("2.6.8")

    async def run():
        slow = Slow()
        a = asyncio.ensure_future(oc.refresh_after_refusal(slow))
        await asyncio.sleep(0.01)
        b = asyncio.ensure_future(oc.refresh_after_refusal(slow))
        gate.set()
        return await asyncio.gather(a, b)

    first, second = asyncio.run(run())
    assert (first, second) == (True, True) and len(calls) == 1   # both wait on the one ask


def test_note_success_does_not_spend_the_exit_that_answered(tmp_path):
    """An exit can be held (a false 429) and then answer 200. Spending the hold
    anyway parked an exit that had just worked for an hour."""
    from zcode_gateway.kilo import ExitPool
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": f"10.0.0.{i}", "port": 20000 + i} for i in (1, 2, 3)]),
                        encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=_Bell(), directory="/srv/app")
    oc.note_limit("10.0.0.1", 3600)                      # held
    oc.note_limit("10.0.0.2", 3600)                      # held
    oc.note_success("10.0.0.1", "full")                  # .1 then answered
    assert pool.counts()["spent"] == 1                   # only .2
    assert oc.exits.counts()["ready"] == 2


def test_the_first_answered_shape_stays_locked():
    """Two shapes answered under concurrency: the first lock is kept."""
    oc = _oc()
    oc.note_success(None, "lean")
    oc.note_success(None, "full")
    assert oc._shape == "lean" and oc._shape_locked


def test_a_version_change_does_not_flip_the_shape():
    """`fall_back_from` ran before `version_changed` was looked at, so a stale
    UA alone could lock the full body."""
    oc = _oc()
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    shapes = []

    async def fake_post(url, headers, body, port, cancelled=None):
        shapes.append((_shape_of(body), headers["user-agent"]))
        return (429, _json_err(), 4000) if len(shapes) == 1 else (200, _sse("ok"), 0)

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    import asyncio
    resp = asyncio.run(_opencode_chat(_State(oc).with_http(_Http("2.6.8")), _body().copy() | {"stream": False}, None))
    assert resp.status_code == 200
    # retried with the new UA, in the SAME shape: the body was never the problem
    assert [s for s, _ in shapes] == ["lean", "lean"]
    assert shapes[1][1].endswith("/2.6.8/cli") and oc._shape == "lean" and oc._shape_locked


def _pool(tmp_path, n=4):
    from zcode_gateway.kilo import ExitPool
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": f"10.0.0.{i}", "port": 20000 + i} for i in range(1, n + 1)]),
                        encoding="utf-8")
    return ExitPool(manifest, tmp_path, ledger="opencode_exits.json")


def test_an_exit_that_goes_down_after_refusing_is_no_longer_evidence(tmp_path):
    """DeepSeek Flash round 2, reproduced with a real ExitPool: A refuses and
    is held, then goes down; B refuses; the guard called that 'all refused'."""
    pool = _pool(tmp_path, 3)
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=_Bell(), directory="/srv/app")
    oc.note_limit("10.0.0.1", 3600)                      # A held
    oc.note_down("10.0.0.1")                             # A then failed to connect
    oc.note_limit("10.0.0.2", 3600)                      # B refuses; C never did
    assert not oc._was_shape_fault
    assert pool.counts()["down"] == 1


def test_a_refusal_from_the_same_address_twice_then_another_is_one_fault(tmp_path, monkeypatch):
    """Kilo's S5: A@0, A@10, B@61. A's first hold expired, so A is spent; B is
    still held (its own hold from t=10 is 51 s old, inside the window, and A's
    first hold settles). Not a fault: A spent (1), B held until its own window
    closes."""
    import zcode_gateway.opencode as ocmod
    pool = _pool(tmp_path, 2)
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=_Bell(), directory="/srv/app")
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ocmod.time, "time", lambda: clock["t"])
    oc.note_limit("10.0.0.1", 3600)
    clock["t"] += 10
    oc.note_limit("10.0.0.1", 3600)
    clock["t"] += 51
    oc.note_limit("10.0.0.2", 3600)
    # A's first hold expired (1 spend); B is held alongside A's second hold: no fault
    assert pool.counts()["spent"] == 1 and not oc._was_shape_fault


def test_a_settle_between_refusals_does_not_shrink_the_window(tmp_path, monkeypatch):
    """Gemini Carbon B3.1: .1@0, .2@50, then oc.limited() settles .1, then .3@100
    was judged against a `ready` of 2 and called a fault."""
    import zcode_gateway.opencode as ocmod
    pool = _pool(tmp_path, 3)
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=_Bell(), directory="/srv/app")
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ocmod.time, "time", lambda: clock["t"])
    oc.note_limit("10.0.0.1", 3600)
    clock["t"] += 50
    oc.note_limit("10.0.0.2", 3600)
    clock["t"] += 50
    oc.limited()                                         # settles .1
    oc.note_limit("10.0.0.3", 3600)
    assert not oc._was_shape_fault                       # .1 refused 100 s ago: not "all at once"
    assert pool.counts()["spent"] == 1                   # .1 only


@pytest.mark.asyncio
async def test_a_waf_403_on_one_exit_downs_it_and_moves_on(tmp_path):
    """Five reviewers: any 403 was treated as the identity being refused, so a
    Cloudflare page on one exit ended the request and never downed the exit."""
    pool = _pool(tmp_path, 3)
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")     # locked
    ports = []

    async def fake_post(url, headers, body, port, cancelled=None):
        ports.append(port)
        if len(ports) == 1:
            return 403, "<html><body>error code: 1020</body></html>", 0     # a WAF page
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200 and len(ports) == 2
    assert pool.counts()["down"] == 1                   # the WAF exit is downed


@pytest.mark.asyncio
async def test_a_waf_403_in_the_lean_shape_does_not_flip_the_shape(tmp_path):
    pool = _pool(tmp_path, 3)
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    ports = []

    async def fake_post(url, headers, body, port, cancelled=None):
        ports.append(port)
        if len(ports) == 1:
            return 403, "<html>Forbidden</html>", 0
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200
    assert oc._shape == "lean" and oc._shape_locked      # a Cloudflare page did not choose the body


@pytest.mark.asyncio
async def test_an_identity_403_still_breaks_after_one_try():
    """The genuine FreeTierError keeps the round-1 behaviour."""
    from types import SimpleNamespace

    class _Four:
        configured = True
        def __init__(self): self.calls = 0
        def pick(self):
            self.calls += 1
            return SimpleNamespace(ip=f"10.0.0.{self.calls}", port=20000 + self.calls)
        def note_spent(self, ip, pause_s=None): pass
        def note_down(self, ip): pass
        def note_ok(self, ip): pass
        def next_free_in(self): return 0
        def counts(self): return {"total": 4, "ready": 4, "spent": 0, "down": 0}

    pool = _Four()
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")

    async def fake_post(url, headers, body, port, cancelled=None):
        err = {"type": "error", "error": {"type": "FreeTierError", "message": "no"}}
        return 403, json.dumps(err), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 403 and pool.calls == 1


# ---- Sonnet 5.6 round 2, B1: the one-way shape fallback --------------------- #

def test_the_object_does_not_choose_a_shape_until_one_is_answered():
    """Both shapes refused on a spent address used to leave _shape = "full" for
    the life of the process; if the gate only takes lean it never recovered."""
    oc = _oc()
    assert oc.fall_back_from("lean") is True        # the route retries in full
    assert oc._shape == "lean"                      # and the object still does not choose
    assert oc.fall_back_from("full") is False       # the fallback is one-way: lean -> full
    oc.note_success(None, "full")
    assert oc._shape == "full" and oc._shape_locked
    assert oc.fall_back_from("lean") is False       # locked: no more fallbacks
    oc2 = _oc()
    oc2.note_success(None, "lean")                  # the other answered shape
    assert oc2._shape == "lean" and oc2._shape_locked


def test_prepare_takes_the_shape_the_route_names():
    oc = _oc()
    _, lean, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body(), "lean")
    _, full, _ = oc.prepare("opencode/mimo-v2.6-flash-free", _body(), "full")
    assert lean["_shape"] == "lean" and len(lean["tools"]) == 1
    assert full["_shape"] == "full" and len(full["tools"]) == 12
    assert oc._shape == "lean"                      # prepare never chooses for the object


@pytest.mark.asyncio
async def test_a_request_tries_lean_then_full_then_a_fresh_session_before_recording():
    """Direct mode, nothing locked, every answer a 429: three sends, then spend."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    sent = []

    async def fake_post(url, headers, body, port, cancelled=None):
        b = json.loads(body)
        sent.append((b["_shape"] if "_shape" in b else len(b["tools"]), headers["x-opencode-session"]))
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    assert [n for n, _ in sent] == [1, 12, 12]      # lean, full, full again
    assert len({s for _, s in sent}) == 3           # each on its own session
    assert oc.limited() > 0 and oc._shape == "lean" # recorded, and the object still unchosen


@pytest.mark.asyncio
async def test_lean_is_tried_again_on_the_next_request_after_both_were_refused():
    """The sequence that stranded the process: a spent address refuses both
    shapes; after the pause the next request starts from lean again."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    tools = []

    async def fake_post(url, headers, body, port, cancelled=None):
        tools.append(len(json.loads(body)["tools"]))
        if len(tools) <= 3:
            return 429, _json_err(), 4000
        return 200, _sse("ok"), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    first = await _opencode_chat(_State(oc), _body().copy(), None)
    assert first.status_code == 429
    oc._limited_until = 0                           # the pause expires
    second = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert second.status_code == 200
    assert tools == [1, 12, 12, 1]                  # the new request opens with lean, and it works
    assert oc._shape == "lean" and oc._shape_locked


@pytest.mark.asyncio
async def test_a_false_429_on_the_full_body_still_gets_its_fresh_session_retry():
    """Round 2, three reviewers: the fallback used to consume the transient
    retry, so one false 429 on full parked the only address for an hour."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    n = []

    async def fake_post(url, headers, body, port, cancelled=None):
        n.append(1)
        return (200, _sse("ok"), 0) if len(n) == 3 else (429, _json_err(), 4000)

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy() | {"stream": False}, None)
    assert resp.status_code == 200 and len(n) == 3 and oc.limited() == 0


# ---- Claude Haiku 5.5, round 2: the live-path rotation repro --------------- #

@pytest.mark.asyncio
async def test_a_request_refused_on_every_exit_never_asks_one_exit_twice():
    """Haiku's box repro: three psiphon exits, every try refused. Before, the
    same exit was asked four times (`asked 1 exit(s) in 4 tries`)."""
    import tests.test_opencode_exits as ex
    gen = ex.Gen(ex.FakePool([ex._exit("GB", "1.2.3.4"), ex._exit("DE", "5.6.7.8"),
                              ex._exit("FR", "9.9.9.9")]))
    pool = ex._adapter(lambda: gen, "psiphon")
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool, directory="/srv/app")
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")          # locked: no shape flip in the way
    ips = []

    async def fake_post(url, headers, body, port, cancelled=None):
        ips.append(port)
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    assert len(ips) == len(set(ips)) == 3            # each exit asked once; then none left


@pytest.mark.asyncio
async def test_a_caller_who_hangs_up_between_retries_is_not_sent_again():
    """Haiku #3: cancellation was polled only inside post(), so a caller who
    went away during the 15 s updater call still got another request."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    calls = []
    alive = {"on": True}

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append(1)
        alive["on"] = False                          # the caller hangs up during this turn
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc).with_http(_Http("2.6.8")), _body().copy(),
                                lambda: not alive["on"])
    assert resp.status_code == 499 and len(calls) == 1 and oc.limited() == 0


# ---- found by my own probe while writing the round-3 handoff ---------------- #

@pytest.mark.asyncio
async def test_with_two_exits_a_request_falls_back_once_and_then_records(tmp_path):
    """The fallback is a one-way move per REQUEST. The route used to forget it
    had fallen back, so with two exits a request sent A-lean, B-full, A-lean,
    B-full, used all four turns and recorded nothing: a 429 with no retry_after
    and the guard never seeing a full-shape refusal on A."""
    from zcode_gateway.kilo import ExitPool
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": f"10.0.0.{i}", "port": 20000 + i} for i in (1, 2)]),
                        encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool, directory="/srv/app")
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    sent = []

    async def fake_post(url, headers, body, port, cancelled=None):
        sent.append((port, _shape_of(body)))
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    resp = await _opencode_chat(_State(oc), _body().copy(), None)
    assert resp.status_code == 429
    shapes = [s for _, s in sent]
    assert shapes == ["lean"] + ["full"] * (len(sent) - 1)     # lean once, then full only
    assert len(sent) <= 4
    # the guard saw both addresses refuse on the full body within the minute
    assert oc._was_shape_fault and pool.counts()["spent"] == 0


# ---- round 3 (six reviews, all reproduced on the box) ----------------------- #

def _app(tmp_path, oc):
    """A real app around one OpenCode object, so the route gets Starlette's
    own async request.is_disconnected, as production does."""
    from zcode_gateway.app import create_app
    from zcode_gateway.config import load_config
    conf = tmp_path / "config.yaml"
    conf.write_text("server:\n  host: 127.0.0.1\n", encoding="utf-8")
    cfg = load_config(conf)
    cfg.update.enabled = False
    cfg.pool.balance_poll_seconds = 0
    cfg.accounts.source = "pool_file"
    cfg.accounts.pool_file = str(tmp_path / "empty.json")
    (tmp_path / "empty.json").write_text('{"accounts": []}', encoding="utf-8")
    cfg.store.sqlite_path = str(tmp_path / "g.db")
    cfg.logging.capture_dir = str(tmp_path / "logs")
    app = create_app(cfg)
    return app


_CHAT = {"model": "opencode/mimo-v2.6-flash-free", "stream": False,
         "messages": [{"role": "user", "content": "hi"}]}


def test_a_connected_caller_through_the_real_app_gets_200_not_499(tmp_path):
    """Round 3, all six reviewers: the disconnect check called Starlette's
    async request.is_disconnected without await, and a coroutine object is
    always truthy, so every real request answered 499 before sending."""
    from fastapi.testclient import TestClient
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")        # locked: one send
    calls = []

    async def fake_post(url, headers, body, port, cancelled=None):
        calls.append(1)
        return 200, _sse("ok"), 0

    oc.post = fake_post
    app = _app(tmp_path, oc)
    with TestClient(app) as c:
        # app_state exists only once the lifespan has started
        app.state.app_state.opencode = oc
        app.state.app_state.opencode_http = None
        cfg = app.state.app_state.cfg
        r = c.post("/v1/chat/completions", json=dict(_CHAT),
                   headers={"Authorization": f"Bearer {cfg.server.admin_key}"})
    assert r.status_code == 200, r.text
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_an_async_disconnect_poller_is_awaited():
    """The direct form of the same bug, with an async callable returning False."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")

    async def fake_post(url, headers, body, port, cancelled=None):
        return 200, _sse("ok"), 0

    async def connected():
        return False

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc), dict(_CHAT), connected)
    assert r.status_code == 200


def _vpn_adapter(n):
    """The live exit source: the psiphon adapter over a fake pool."""
    import tests.test_opencode_exits as ex
    gen = ex.Gen(ex.FakePool([ex._exit(f"R{i}", f"9.9.9.{i}") for i in range(1, n + 1)]))
    return ex._adapter(lambda: gen, "psiphon")


@pytest.mark.asyncio
async def test_on_the_vpn_adapter_a_lean_refusal_still_gets_the_full_body():
    """Round 3, five reviewers: `tried` was per exit, so an exit that refused
    the lean body was never offered the full one. With one Psiphon exit the
    full body was never sent at all, on any request, ever."""
    pool = _vpn_adapter(1)
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool, directory="/srv/app")
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    shapes = []

    async def fake_post(url, headers, body, port, cancelled=None):
        shapes.append(_shape_of(body))
        return (429, _json_err(), 4000) if _shape_of(body) == "lean" else (200, _sse("ok"), 0)

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc), dict(_CHAT), None)
    assert r.status_code == 200
    assert shapes == ["lean", "full"]                     # the same exit, the other body


@pytest.mark.asyncio
async def test_on_the_vpn_adapter_with_two_exits_all_429_declares_the_fault():
    pool = _vpn_adapter(2)
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool, directory="/srv/app")
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    sent = []

    async def fake_post(url, headers, body, port, cancelled=None):
        sent.append((port, _shape_of(body)))
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc), dict(_CHAT), None)
    assert r.status_code == 429
    # each exit gets lean, then full; then every pair is refused and it stops
    # A-lean, B-full, A-full: then every (exit, shape) pair is refused and the
    # request stops; the guard saw both exits refuse the full body
    assert sorted(s for _, s in sent) == ["full", "full", "lean"]
    assert len(sent) == 3 and oc._was_shape_fault


def test_counts_agree_with_pick_when_a_socks_port_is_dead():
    """Round 3, four reviewers: counts() counted a tunnel whose SOCKS port is
    not accepting, so `ready` read higher than what pick() can hand out."""
    import tests.test_opencode_exits as ex
    dead = ex.FakeExit("GB", 0, "1.2.3.4")                # never listen(): no SOCKS port
    dead.port = 1                                         # nothing listens on 1
    live = ex._exit("DE", "5.6.7.8")
    pool = ex.FakePool([dead, live])
    a = ex._adapter(lambda: ex.Gen(pool), "psiphon")
    assert a.counts() == {"total": 1, "ready": 1, "spent": 0, "down": 0}
    assert a.pick().ip == "5.6.7.8"


def test_counts_agree_with_pick_when_two_tunnels_share_a_spent_egress():
    import tests.test_opencode_exits as ex
    pool = ex.FakePool([ex._exit("GB", "9.9.9.9", ), ex._exit("DE", "9.9.9.9")])
    a = ex._adapter(lambda: ex.Gen(pool), "psiphon")
    a.note_spent("9.9.9.9", 600)
    assert a.pick() is None
    assert a.counts()["ready"] == 0                       # was 1: no retry_after for the client


def test_an_expired_hold_does_not_inflate_the_next_window(tmp_path, monkeypatch):
    """Gemini Carbon B5.1: .1@0, .2@70, .3@71. .1's hold aged out, so it is not
    askable when the window opens at 70; counting it kept the fault from firing."""
    import zcode_gateway.opencode as ocmod
    pool = _pool(tmp_path, 3)
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=_Bell(), directory="/srv/app")
    oc.fall_back_shape(); oc.note_success("10.0.0.1", "full"); oc._refusals.clear()
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ocmod.time, "time", lambda: clock["t"])
    oc.note_limit("10.0.0.1", 3600)
    clock["t"] += 70
    oc.note_limit("10.0.0.2", 3600)
    clock["t"] += 1
    oc.note_limit("10.0.0.3", 3600)
    assert oc._was_shape_fault                       # .2 and .3 refused one second apart
    assert pool.counts()["spent"] == 1               # only .1, as an ordinary spend


def test_an_exit_that_goes_down_leaves_the_window(tmp_path):
    """Gemini Carbon B5.2 / Sonnet B5: A@0, C downed, B@2. Every exit that can
    answer has refused; the down exit must not keep the denominator at 3."""
    pool = _pool(tmp_path, 3)
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool, notifications=_Bell(), directory="/srv/app")
    oc.fall_back_shape(); oc.note_success("10.0.0.1", "full"); oc._refusals.clear()
    oc.note_limit("10.0.0.1", 3600)
    oc.note_down("10.0.0.3")
    oc.note_limit("10.0.0.2", 3600)
    assert oc._was_shape_fault
    assert pool.counts()["spent"] == 0 and pool.counts()["down"] == 1


@pytest.mark.asyncio
async def test_a_refusal_during_another_requests_updater_call_waits_for_the_answer():
    """Round 3, four reviewers: the second caller got False at once and
    recorded a spend the first caller's answer was about to prevent."""
    import asyncio
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc.fall_back_shape(); oc.note_success(None, "full")        # locked, direct mode
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    gate = asyncio.Event()

    class Slow:
        async def get(self, *a, **k):
            await gate.wait()
            return _Http("2.6.8")

    async def fake_post(url, headers, body, port, cancelled=None):
        return (200, _sse("ok"), 0) if headers["user-agent"].endswith("/2.6.8/cli") else (429, _json_err(), 4000)

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat

    async def run():
        http = Slow()
        a = asyncio.ensure_future(_opencode_chat(_State(oc).with_http(http), dict(_CHAT), None))
        await asyncio.sleep(0.01)
        b = asyncio.ensure_future(_opencode_chat(_State(oc).with_http(http), dict(_CHAT), None))
        await asyncio.sleep(0.01)
        gate.set()
        return await asyncio.gather(a, b)

    ra, rb = await run()
    assert (ra.status_code, rb.status_code) == (200, 200)      # both retried with the new UA
    assert oc.limited() == 0                                  # nothing was spent


@pytest.mark.asyncio
async def test_direct_mode_records_on_the_last_turn_after_a_version_change_and_a_fallback():
    """Round 3, three reviewers: version change + fallback used two turns and
    the third ended on a continue, so nothing was recorded and there was no
    retry_after."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    oc._version_at = time.time() - module.REFUSAL_REFRESH_S - 1
    sent = []

    async def fake_post(url, headers, body, port, cancelled=None):
        sent.append((_shape_of(body), headers["user-agent"][-11:]))
        return 429, _json_err(), 4000

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc).with_http(_Http("2.6.8")), dict(_CHAT), None)
    assert r.status_code == 429
    assert [s for s, _ in sent] == ["lean", "lean", "full"]    # new UA, then the fallback
    assert oc.limited() > 0                                   # recorded on the last turn


@pytest.mark.asyncio
async def test_a_lock_that_lands_mid_request_wins_over_the_requests_own_shape(tmp_path):
    """DeepSeek Flash round 3, bug 4: a request prepared lean keeps sending
    lean after another request has locked full, although full is known to work."""
    pool = _pool(tmp_path, 3)
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool, directory="/srv/app")
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    shapes = []

    async def fake_post(url, headers, body, port, cancelled=None):
        shapes.append(_shape_of(body))
        if len(shapes) == 1:
            oc.note_success("10.0.0.9", "full")           # another request locks full meanwhile
        return (200, _sse("ok"), 0) if _shape_of(body) == "full" else (429, _json_err(), 4000)

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc), dict(_CHAT), None)
    assert r.status_code == 200
    assert shapes == ["lean", "full"]                     # it followed the lock, not its own shape


def test_tried_is_per_exit_and_shape():
    """The unit behind the adapter fix: prepare() is told which (exit, shape)
    pairs are exhausted, and only those are withheld for that shape."""
    from types import SimpleNamespace
    seen = []

    class Pool:
        configured = True
        def pick(self, tried=None):
            seen.append(tried)
            return SimpleNamespace(ip="A", port=1)
        def note_spent(self, ip, pause_s=None): pass
        def note_down(self, ip): pass
        def note_ok(self, ip): pass
        def next_free_in(self): return 0
        def counts(self): return {"total": 1, "ready": 1, "spent": 0, "down": 0}

    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=Pool())
    oc.prepare("opencode/x", _body(), "full", {("A", "lean")})
    oc.prepare("opencode/x", _body(), "lean", {("A", "lean")})
    assert seen == [None, {"A"}]                          # A is withheld for lean only

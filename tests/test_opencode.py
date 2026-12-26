"""OpenCode Free ([opencode/]): the identity the free tier reads, its refusals,
the exit ledger, and the changes a request must carry.

The tier is a fingerprint gate: it answers only a request shaped like the
OpenCode CLI's. These tests pin the shape, so a drift here is a test failure
instead of a silent 403 FreeTierError in production."""
import json
import re
import time

import pytest

from zcode_gateway.config import OpenCodeConfig
from zcode_gateway.kilo import ExitPool
from zcode_gateway.opencode import OPENCODE_SYSTEM, OPENCODE_TOOLS, OpenCode


def _oc(cfg=None, pool=None):
    return OpenCode(cfg or OpenCodeConfig(), exits=pool, directory="/srv/app")


def _body(**over):
    body = {"model": "opencode/big-pickle", "messages": [{"role": "user", "content": "hi"}]}
    body.update(over)
    return body


# ---- addressing --------------------------------------------------------------- #

def test_is_opencode_and_prefix_strip():
    oc = _oc()
    assert oc.is_opencode("opencode/big-pickle") and not oc.is_opencode("GLM-5.4")
    assert oc.upstream_id("opencode/big-pickle") == "big-pickle"


def test_rotation_is_off_by_default():
    """The allowance is per address and shared exits are refused: 0 of 32+
    across two clients on 2026-12-20, every reputation class, socks and http.
    The server's own address is the one that works, so default to direct."""
    assert OpenCodeConfig().rotate_exits is False
    assert OpenCode(OpenCodeConfig()).rotate is False


def test_unknown_model_is_a_404():
    oc = _oc()
    oc._models = [{"id": "big-pickle"}]
    assert oc.knows("opencode/big-pickle") and not oc.knows("opencode/gpt-6")


@pytest.mark.asyncio
async def test_catalog_keeps_free_by_cost_not_only_suffix():
    def cost(inp, out):
        # the live catalog nests prices under cost.text.<side>.price
        return {"text": {"input": {"price": inp}, "output": {"price": out}}}

    class R:
        status_code = 200
        def json(self):
            return {"data": [
                {"id": "big-pickle", "cost": cost(0, 0)},
                {"id": "gpt-5-nano-free", "cost": cost(0, 0)},
                {"id": "paid-model", "cost": cost(5, 15)},
                {"id": "old-flat-free", "cost": {"input": {"price": 0}, "output": {"price": 0}}},
                {"id": "mystery-free-no-cost"},
            ]}
    class Http:
        async def get(self, *a, **k): return R()
    oc = _oc()
    await oc.refresh_catalog(Http())
    ids = [m["id"] for m in oc.catalogue()]
    assert "opencode/big-pickle" in ids          # free by cost, no -free suffix
    assert "opencode/gpt-5-nano-free" in ids     # free by suffix
    assert "opencode/old-flat-free" in ids       # the older flat cost shape
    assert "opencode/mystery-free-no-cost" not in ids  # no cost, no -free suffix -> not proven free
    assert "opencode/paid-model" not in ids



async def test_catalog_keeps_the_name_and_description_behind_a_codename():
    # the ids are codenames (iceman-free, flint-v1.1-free); upstream name and
    # description are what tell a reader which model it is, so /v1/models and
    # the dashboard carry them. A missing name falls back to the id.
    desc = 'Meta' + chr(39) + 's efficient reasoning model'
    class R:
        status_code = 200
        def json(self):
            return {'data': [
                {'id': 'muse-ember-1.1-free', 'name': 'Muse Ember 1.1 Free', 'description': desc,
                 'cost': {'text': {'input': {'price': 0}, 'output': {'price': 0}}}},
                {'id': 'bare-free', 'cost': {'text': {'input': {'price': 0}, 'output': {'price': 0}}}},
            ]}
    class Http:
        async def get(self, *a, **k): return R()
    oc = _oc()
    await oc.refresh_catalog(Http())
    by_id = {m['id']: m for m in oc.catalogue()}
    assert by_id['opencode/muse-ember-1.1-free']['name'] == 'Muse Ember 1.1 Free'
    assert by_id['opencode/muse-ember-1.1-free']['description'] == desc
    assert by_id['opencode/bare-free']['name'] == 'bare-free'
    assert 'description' not in by_id['opencode/bare-free']
    shown = {m['id']: m for m in oc.status()['models']}
    assert shown['opencode/muse-ember-1.1-free'] == {
        'id': 'opencode/muse-ember-1.1-free', 'name': 'Muse Ember 1.1 Free', 'description': desc}


def test_status_recent_is_the_whole_ring():
    # 200 entries are kept; the status used to show only the newest 50, so an
    # id asked about an hour ago had already scrolled out of the answer
    oc = _oc()
    for i in range(120):
        oc._record('m%d' % i, '1.1.1.1', 200, 10, 'http')
    recent = oc.status()['recent']
    assert len(recent) == 120 and recent[0]['model'] == 'm0' and recent[-1]['model'] == 'm119'

# ---- identity ------------------------------------------------------------------ #

def test_headers_carry_the_client_identity_and_a_fresh_session_pair():
    oc = _oc()
    a, b = oc.headers(), oc.headers()
    assert a["user-agent"] == oc.ua and a["x-opencode-client"] == "cli"
    assert a["authorization"] == "Bearer public"          # keyless
    ses = a["x-opencode-session"]
    assert ses == a["x-session-affinity"] == a["x-session-id"]
    # the shape OpenCode mints: "ses_" + descending() (schema/src/session-id.ts)
    assert re.fullmatch(r"ses_[0-9a-f]{12}[0-9A-Za-z]{14}", ses)
    assert a["x-opencode-session-id"] == ses
    assert a["x-opencode-project"] == oc.project
    assert "b3" in a and a["traceparent"].startswith("00-")
    # identities are per request, not per process
    assert a["x-opencode-session"] != b["x-opencode-session"]


def test_project_id_is_stable_per_directory():
    assert _oc().project == _oc().project
    assert _oc().project != OpenCode(OpenCodeConfig(), directory="/other").project


def test_a_configured_key_replaces_public():
    oc = _oc(OpenCodeConfig(api_key="sk-x"))
    assert oc.headers()["authorization"] == "Bearer sk-x"


@pytest.mark.asyncio
async def test_refresh_version_updates_the_ua():
    class R:
        status_code = 200
        def json(self): return {"version": "9.9.9"}
    class Http:
        async def get(self, *a, **k): return R()
    oc = _oc()
    assert oc.version == "2.6.5"
    await oc.refresh_version(Http())
    assert oc.version == "9.9.9"
    assert "9.9.9" in oc.ua
    # a failed refresh keeps the last good version
    class Bad:
        status_code = 500
        def json(self): return {}
    class BadHttp:
        async def get(self, *a, **k): return Bad()
    await oc.refresh_version(BadHttp())
    assert oc.version == "9.9.9"


# ---- request shape ------------------------------------------------------------- #

def test_the_full_shape_sends_opencode_real_twelve():
    """The captured desktop body (the fallback shape): OpenCode's own tools,
    real names, real schemas."""
    oc = _oc()
    assert oc.fall_back_shape()                      # lean -> full
    _, out, _ = oc.prepare("opencode/big-pickle", _body())
    # the likeness check: OpenCode's own tools, real names, real schemas
    assert [t["function"]["name"] for t in out["tools"]] == [
        "edit", "glob", "grep", "question", "read", "shell",
        "skill", "subagent", "webfetch", "websearch", "write", "execute"]
    assert all(t["function"]["parameters"]["type"] == "object" for t in out["tools"])
    edit = out["tools"][0]["function"]["parameters"]
    assert edit["required"] == ["path", "oldString", "newString"]


def test_the_full_shape_carries_opencode_system_prompt_and_env_block():
    """The captured desktop body: the real prompt and the desktop's exact env
    block (2026-12-20: this body 200s where a minimal one 429s)."""
    oc = _oc()
    assert oc.fall_back_shape()
    _, out, _ = oc.prepare("opencode/big-pickle", _body())
    system = out["messages"][0]["content"]
    assert system.startswith(OPENCODE_SYSTEM)
    # the block closes after Platform; the Prefer line sits outside it
    assert "  Platform: linux\n</env>\n\nPrefer /tmp/opencode over" in system
    assert "Working directory: /srv/app" in system
    assert out["max_completion_tokens"] == 32000
    assert out["stream_options"]["include_usage"] is True


def test_the_asset_is_never_mutated_by_a_request():
    oc = _oc()
    assert oc.fall_back_shape()
    before = json.dumps(OPENCODE_TOOLS, sort_keys=True)
    _, out, _ = oc.prepare("opencode/big-pickle",
                           _body(tools=[{"type": "function", "function": {"name": "edit"}}]))
    # the agent's own "edit" never enters the array (the bridge carries it), so
    # OpenCode's "edit" is the only one, and the asset is untouched
    names = [t["function"]["name"] for t in out["tools"]]
    assert names.count("edit") == 1 and not any(n.startswith("fn_") for n in names)
    assert json.dumps(OPENCODE_TOOLS, sort_keys=True) == before


def test_with_the_bridge_off_a_foreign_name_is_hashed_and_its_schema_filled():
    oc = _oc()
    oc.cfg.tool_bridge = False
    _, out, _ = oc.prepare("opencode/big-pickle",
                           _body(tools=[{"type": "function", "function": {"name": "Bash"}}]))
    own = [t["function"] for t in out["tools"] if t["function"]["name"].startswith("fn_")][0]
    assert own["name"].startswith("fn_") and own["name"] != "Bash"
    assert own["parameters"]["type"] == "object"
    # refused words go as other words rather than a hash
    assert oc.tool_name("run_code") == "exec_program"
    assert oc.tool_name("terminal_run") == "console_run"
    assert oc.tool_name("ReportFindings") == "findings_report"


def test_the_env_block_is_appended_with_a_real_directory():
    oc = _oc()
    _, out, _ = oc.prepare("opencode/big-pickle", _body())
    env = out["messages"][0]                     # into its own system message
    assert env["role"] == "system" and "Working directory: /srv/app" in env["content"]
    assert "<env>" in env["content"] and "unknown" not in env["content"]


def test_in_the_full_shape_a_plain_agent_prompt_is_placed_after_opencode_s():
    oc = _oc()
    assert oc.fall_back_shape()
    body = _body(messages=[{"role": "system", "content": "sys"},
                           {"role": "user", "content": "hi"}])
    _, out, _ = oc.prepare("opencode/big-pickle", body)
    assert sum("<env>" in str(m.get("content")) for m in out["messages"]) == 1
    # OpenCode's prompt first, then the agent's own words, then the block
    content = out["messages"][0]["content"]
    assert content.startswith(OPENCODE_SYSTEM) and "\n\nsys\n\n" in content
    assert len([m for m in out["messages"] if m["role"] == "system"]) == 1


def test_a_prompt_with_a_real_env_block_keeps_its_own():
    """An agent prompt that already carries the block the gate reads is sent
    verbatim, in either shape."""
    own = "sys<env>\n  Working directory: /srv/app\n  Platform: linux\n</env>"
    for shape in ("lean", "full"):
        oc = _oc()
        if shape == "full":
            assert oc.fall_back_shape()
        _, out, _ = oc.prepare("opencode/big-pickle",
                               _body(messages=[{"role": "system", "content": own},
                                               {"role": "user", "content": "hi"}]))
        assert out["messages"][0]["content"] == own


def test_prepare_forces_a_stream_and_strips_internal_fields():
    oc = _oc()
    _, out, _ = oc.prepare("opencode/big-pickle", _body(stream=False, _affinity_scope="s"))
    assert out["stream"] is True and "_affinity_scope" not in out
    assert out["model"] == "big-pickle"


def test_no_dead_per_port_client_cache():
    oc = _oc()
    assert not hasattr(oc, "client_for")
    assert not hasattr(oc, "_clients")


# ---- exits and limits ---------------------------------------------------------- #

def _pool(tmp_path, exits):
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps(exits), encoding="utf-8")
    return ExitPool(manifest, tmp_path, ledger="opencode_exits.json")


def test_its_own_ledger_and_never_the_signup_one(tmp_path):
    pool = _pool(tmp_path, [{"port": 20001, "exit_ip": "[IP_1111aaaa]"}])
    pool.pick()
    pool.note_spent("[IP_1111aaaa]", pause_s=60)
    assert not (tmp_path / "zc_xray_used.json").exists()
    assert not (tmp_path / "kilo_exits.json").exists()      # Kilo's ledger is separate
    assert json.loads((tmp_path / "opencode_exits.json").read_text())["[IP_1111aaaa]"]["spent_until"] > time.time()


def test_a_429_spends_only_that_exit_and_rotates_on(tmp_path):
    pool = _pool(tmp_path, [{"port": 1, "exit_ip": "[IP_2222bbbb]"},
                            {"port": 2, "exit_ip": "[IP_3333cccc]"}])
    oc = _oc(OpenCodeConfig(rotate_exits=True), pool)
    _, _, first = oc.prepare("opencode/big-pickle", _body())
    oc.note_limit(first.ip)
    _, _, second = oc.prepare("opencode/big-pickle", _body())
    assert second is not None and second.ip != first.ip


def test_all_exits_spent_reports_the_wait_and_fires_the_bell(tmp_path):
    class Center:
        def __init__(self): self.events = []
        def emit(self, category, message, level="info"): self.events.append((category, level))
    pool = _pool(tmp_path, [{"port": 1, "exit_ip": "[IP_4444dddd]"}])
    center = Center()
    oc = OpenCode(OpenCodeConfig(rotate_exits=True), exits=pool,
                  notifications=center, directory="/srv/app")
    oc.note_limit("[IP_4444dddd]")
    assert oc.limited() > 0
    assert ("opencode_allowance", "error") in center.events
    oc.note_limit("[IP_4444dddd]")                      # again -> no new event
    assert len(center.events) == 1
    oc.note_success("[IP_4444dddd]")
    assert oc.limited() == 0
    assert ("opencode_recovered", "success") in center.events


def test_without_rotation_the_pause_is_local():
    class Center:
        def __init__(self): self.events = []
        def emit(self, category, message, level="info"): self.events.append((category, level))
    center = Center()
    oc = OpenCode(OpenCodeConfig(rotate_exits=False), notifications=center, directory="/srv/app")
    oc.note_limit(None)
    assert oc.limited() > 0
    assert ("opencode_allowance", "error") in center.events
    oc.note_limit(None)                                # same spent window -> no duplicate bell
    assert len(center.events) == 1
    oc.note_success()
    assert oc.limited() == 0
    assert ("opencode_recovered", "success") in center.events


def test_the_server_retry_after_beats_the_configured_pause():
    # the tier's window is ~3600-4300 s; the configured 1800 s came back early
    oc = _oc(OpenCodeConfig(rotate_exits=False, exit_spent_s=1800))
    oc.note_limit(None, 3600)
    assert oc.limited() > 3400


def test_a_retry_after_spends_the_exit_for_that_long(tmp_path):
    pool = _pool(tmp_path, [{"port": 1, "exit_ip": "[IP_5555eeee]"}])
    oc = _oc(OpenCodeConfig(rotate_exits=True), pool)
    oc.note_limit("[IP_5555eeee]", 3600)
    assert pool.next_free_in() > 3400 and pool.pick() is None


# ---- refusals ------------------------------------------------------------------ #

def test_error_translation():
    assert OpenCode.translate_error(403, {"error": {"code": "FreeTierError"}})[1] == \
        "opencode_identity_refused"
    assert OpenCode.translate_error(429, {"error": {"code": "FreeUsageLimitError"}})[1] == \
        "free_allowance_reached"
    assert OpenCode.translate_error(400, {"error": {"code": "bad"}})[1] == "bad"


@pytest.mark.asyncio
async def test_sse_relay_yields_frames_incrementally():
    from zcode_gateway.opencode import sse_frames

    text = 'data: {"a":1}\n\ndata: {"b":2}\n\ndata: [DONE]\n\n'
    seen = []
    async for chunk in sse_frames(text):
        seen.append(chunk)
    assert seen == [b'data: {"a":1}\n\n', b'data: {"b":2}\n\n', b'data: [DONE]\n\n']
    assert len(seen) > 1

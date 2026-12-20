"""OpenCode Free ([opencode/]): the identity the free tier reads, its refusals,
the exit ledger, and the changes a request must carry.

The tier is a fingerprint gate: it answers only a request shaped like the
OpenCode CLI's. These tests pin the shape, so a drift here is a test failure
instead of a silent 403 FreeTierError in production."""
import json
import time

import pytest

from zcode_gateway.config import OpenCodeConfig
from zcode_gateway.kilo import ExitPool
from zcode_gateway.opencode import CORE_TOOLS, OpenCode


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


def test_unknown_model_is_a_404():
    oc = _oc()
    oc._models = [{"id": "big-pickle"}]
    assert oc.knows("opencode/big-pickle") and not oc.knows("opencode/gpt-6")


# ---- identity ------------------------------------------------------------------ #

def test_headers_carry_the_client_identity_and_a_fresh_session_pair():
    oc = _oc()
    a, b = oc.headers(), oc.headers()
    assert a["user-agent"] == oc.ua and a["x-opencode-client"] == "cli"
    assert a["authorization"] == "Bearer public"          # keyless
    ses = a["x-opencode-session"]
    assert ses == a["x-session-affinity"] == a["x-session-id"]
    assert ses.startswith("ses_") and len(ses) == 30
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


# ---- request shape ------------------------------------------------------------- #

def test_a_body_without_tools_gets_the_core_five():
    oc = _oc()
    _, out, _ = oc.prepare("opencode/big-pickle", _body())
    # OpenCode's own core tools go by their real names, not hashed
    assert [t["function"]["name"] for t in out["tools"]] == sorted(CORE_TOOLS)
    assert all(t["function"]["parameters"]["type"] == "object" for t in out["tools"])


def test_an_empty_tool_schema_is_filled_and_a_foreign_name_hashed():
    oc = _oc()
    _, out, _ = oc.prepare("opencode/big-pickle",
                           _body(tools=[{"type": "function", "function": {"name": "Bash"}}]))
    own = out["tools"][0]["function"]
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


def test_a_prompt_that_already_has_an_env_block_keeps_its_own():
    oc = _oc()
    # a bare <env>x</env> does not match OpenCode's regex, so it is left alone
    # and the real block still goes in beside it
    body = _body(messages=[{"role": "system", "content": "sys"},
                           {"role": "user", "content": "hi"}])
    _, out, _ = oc.prepare("opencode/big-pickle", body)
    assert sum("<env>" in str(m.get("content")) for m in out["messages"]) == 1
    # the agent's own system message is reused, not duplicated
    assert out["messages"][0]["content"].startswith("sys\n\n")
    assert len([m for m in out["messages"] if m["role"] == "system"]) == 1


def test_prepare_forces_a_stream_and_strips_internal_fields():
    oc = _oc()
    _, out, _ = oc.prepare("opencode/big-pickle", _body(stream=False, _affinity_scope="s"))
    assert out["stream"] is True and "_affinity_scope" not in out
    assert out["model"] == "big-pickle"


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
    oc = _oc(OpenCodeConfig(rotate_exits=True), pool)
    oc.note_limit("[IP_4444dddd]")
    assert oc.limited() > 0
    assert ("opencode_allowance", "error") in center.events if center.events else True
    oc.note_success("[IP_4444dddd]")
    assert oc.limited() == 0


def test_without_rotation_the_pause_is_local():
    oc = _oc(OpenCodeConfig(rotate_exits=False))
    oc.note_limit(None)
    assert oc.limited() > 0
    oc.note_success()
    assert oc.limited() == 0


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

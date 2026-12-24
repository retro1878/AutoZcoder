"""The client-tool bridge: OpenAI tool calling for a tier that reads tools by
name. The client's tools travel in the system prompt and the model's
<tool_call> output is parsed back into tool_calls with the client's names."""
import json

import pytest

from zcode_gateway import opencode_tools as tb
from zcode_gateway.opencode_tools import (ToolCallParser, build_instructions, extract_tools,
                                          parse_tool_choice, render_history, rewrite_stream)

NAMES = {"read_file", "write_file", "Bash"}


def run(chunks):
    p = ToolCallParser(NAMES)
    out = []
    for c in chunks:
        out += p.feed(c)
    return out + p.close()


def sse(*deltas, finish=None, usage=None):
    body = ""
    for d in deltas:
        body += "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": "m",
                                       "choices": [{"index": 0, "delta": d, "finish_reason": None}]}) + "\n\n"
    last = {"id": "c1", "object": "chat.completion.chunk", "model": "m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish or "stop"}]}
    if usage:
        last["usage"] = usage
    body += "data: " + json.dumps(last) + "\n\n" + "data: [DONE]\n\n"
    return body


def events_of(text):
    out = []
    for line in text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            e = json.loads(line[6:])
            # one frame can carry several choices: the call and the text after it
            for c in e["choices"]:
                d = c.get("delta") or {}
                if d.get("tool_calls"):
                    out.append(("tool", d["tool_calls"][0]["function"]["name"]))
                elif d.get("content"):
                    out.append(("text", d["content"]))
                elif c.get("finish_reason"):
                    out.append(("fin", c["finish_reason"]))
    if '"usage"' in text:
        out.append(("usage", None))
    return out


# ---- the parser ------------------------------------------------------------ #

def test_a_tag_split_across_chunks_is_one_call_with_its_text_intact():
    r = run(["Sure.\n<tool", "_call>\n{\"name\": \"read_",
             "file\", \"arguments\": {\"path\": \"a.py\"}}\n</tool", "_call>\nDone."])
    assert [(k, v if k == "text" else (v.name, v.arguments)) for k, v in r] == [
        ("text", "Sure.\n"), ("call", ("read_file", '{"path": "a.py"}')), ("text", "\nDone.")]


def test_two_calls_in_one_chunk_are_two_calls():
    r = run(['<tool_call>{"name":"Bash","arguments":{"command":"ls"}}</tool_call>'
             '<tool_call>{"name":"write_file","arguments":{}}</tool_call>'])
    assert [(v.name, v.arguments) for k, v in r if k == "call"] == [
        ("Bash", '{"command": "ls"}'), ("write_file", "{}")]
    assert not [1 for k, _ in r if k == "text"]             # nothing leaks as text


def test_a_name_the_client_did_not_offer_is_text_not_a_call():
    r = run(['<tool_call>{"name":"format","arguments":{}}</tool_call>'])
    assert r == [("text", '<tool_call>{"name":"format","arguments":{}}</tool_call>')]


def test_a_hallucinated_tool_result_after_a_call_is_cut():
    r = run(['<tool_call>{"name":"Bash","arguments":{"command":"ls"}}</tool_call>'
             'ok<tool_result>total 0</tool_result>more'])
    assert [k for k, _ in r] == ["call", "text"] and r[1][1] == "ok"


def test_a_hallucinated_result_split_across_chunks_is_cut_too():
    r = run(['<tool_call>{"name":"Bash","arguments":{"command":"ls"}}</tool_call>ok<tool_', 'result>x</tool_result>'])
    assert [k for k, _ in r] == ["call", "text"] and r[1][1] == "ok"


def test_an_unclosed_tag_at_the_end_of_the_stream_is_still_a_call():
    r = run(['<tool_call>{"name":"Bash","arguments":{"command":"ls"}}'])
    assert [(v.name, v.arguments) for k, v in r if k == "call"] == [("Bash", '{"command": "ls"}')]


def test_plain_text_and_a_code_fence_come_through_as_text_and_call():
    assert run(["just text"]) == [("text", "just text")]
    r = run(['<tool_call>```json\n{"name":"Bash","arguments":{"command":"ls"},}\n```</tool_call>'])
    assert [(v.name, v.arguments) for k, v in r if k == "call"] == [("Bash", '{"command": "ls"}')]


def test_a_lone_partial_tag_at_the_end_of_a_chunk_is_held_then_released():
    r = run(["before <tool_ca", "ll> not really"])
    # "<tool_call>" is a real opening: it is held until the stream ends, then
    # put back as the model's own words, exactly as written (no closing tag
    # is invented for it, because it holds no call)
    assert "".join(v for k, v in r if k == "text") == "before <tool_call> not really"
    assert not [1 for k, _ in r if k == "call"]


def test_a_block_that_is_not_a_call_comes_back_as_written_with_its_tags():
    r = run(["<tool_call>just words</tool_call>"])
    assert r == [("text", "<tool_call>just words</tool_call>")]


# ---- found by review (2026-12-24) ------------------------------------------ #

def _calls(r):
    return [(k, (v.name, v.arguments) if k == "call" else v) for k, v in r]


def test_a_flattened_tag_with_the_json_on_the_same_line_is_a_call():
    """A model that puts the tag and the JSON on one line writes
    `<tool_call {json}`: the JSON is the body, not an attribute list."""
    want = [("call", ("Bash", "{}"))]
    assert _calls(run(['<tool_call {"name": "Bash", "arguments": {}}</tool_call>'])) == want
    assert _calls(run(['<tool_call {"name": ', '"Bash", "arguments": {}}</tool_call>'])) == want


def test_an_attribute_list_split_across_chunks_does_not_leak():
    r = run(['<tool_call foo="bar', ' ">{"name": "Bash", "arguments": {}}</tool_call>', "after"])
    assert _calls(r) == [("call", ("Bash", "{}")), ("text", "after")]


def test_prose_mentioning_the_tag_comes_back_verbatim():
    assert "".join(v for k, v in run(["see <tool_call ", "here for details"]) if k == "text") \
        == "see <tool_call here for details"
    assert run(["see <tool_call here for details</tool_call> done"]) == [
        ("text", "see <tool_call here for details</tool_call> done")]


def test_a_stream_ending_in_done_without_a_finish_frame_gets_exactly_one():
    """The [DONE] branch emits its own finish frame; it must count as the
    finish, or a second one lands after [DONE]."""
    body = "data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "model": "m",
                                  "choices": [{"index": 0, "delta": {"content": "hi"},
                                               "finish_reason": None}]}) + "\n\n" + "data: [DONE]\n\n"
    out = rewrite_stream(body, NAMES, True)
    finishes = [line for line in out.splitlines()
                if line.startswith("data: ") and '"finish_reason": "stop"' in line]
    assert len(finishes) == 1
    assert out.rstrip().endswith("data: [DONE]")            # [DONE] stays last


# ---- found live, 2026-12-24 (handoff lanes A and B) ------------------------ #

def _native(delta, fin=None):
    return "data: " + json.dumps({"id": "gen-1", "object": "chat.completion.chunk", "created": 1,
                                  "model": "big-pickle",
                                  "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}) + "\n\n"


def _calls_of(up):
    from zcode_gateway.aggregate import aggregate_openai_stream
    return aggregate_openai_stream(rewrite_stream(up, NAMES, True), "big-pickle", "x")["choices"][0]["message"]["tool_calls"]


def test_a_native_tool_call_from_the_model_reaches_the_client():
    """The live failure: big-pickle answered with a NATIVE OpenAI tool_calls
    delta (it is tool-trained), the bridge dropped it, and the client got
    finish_reason tool_calls with no call: 'Running ls now' and then nothing."""
    up = (_native({"role": "assistant", "reasoning": "Let me do that."})
          + _native({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                    "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]})
          + _native({}, "tool_calls") + "data: [DONE]\n\n")
    assert _calls_of(up) == [{"id": "call_1", "type": "function",
                              "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]


def test_a_native_call_split_over_two_fragments_stays_one_call():
    up = (_native({"tool_calls": [{"index": 0, "id": "c", "type": "function",
                                   "function": {"name": "Bash", "arguments": ""}}]})
          + _native({"tool_calls": [{"index": 0, "function": {"arguments": '{"command": "ls"}'}}]})
          + _native({}, "tool_calls") + "data: [DONE]\n\n")
    calls = _calls_of(up)
    assert len(calls) == 1 and calls[0]["function"] == {"name": "Bash", "arguments": '{"command": "ls"}'}


def test_native_and_protocol_calls_in_one_reply_never_share_an_index():
    up = (_native({"content": '<tool_call>{"name": "Bash", "arguments": {"command": "pwd"}}</tool_call>'})
          + _native({"tool_calls": [{"index": 0, "id": "n", "type": "function",
                                    "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]})
          + _native({}, "tool_calls") + "data: [DONE]\n\n")
    assert [c["function"]["arguments"] for c in _calls_of(up)] == ['{"command": "pwd"}', '{"command": "ls"}']


def test_a_system_prompt_that_is_not_first_is_moved_to_the_front():
    """A client that sends its system prompt after the first user turn had the
    <env> block and the protocol land at index 1: not the shape the tier
    answers, and the model never saw the protocol."""
    from zcode_gateway.opencode import HAS_ENV
    body = {"model": "opencode/big-pickle",
            "messages": [{"role": "user", "content": "list the files"},
                         {"role": "system", "content": "You are an agent."},
                         {"role": "user", "content": "now"}],
            "tools": [{"type": "function", "function": {"name": "Bash",
                                                        "parameters": {"type": "object", "properties": {}}}}]}
    _, out, _ = _oc().prepare("opencode/big-pickle", body)
    first = out["messages"][0]
    assert first["role"] == "system"
    assert HAS_ENV.search(first["content"]) and "# Tool calling" in first["content"]
    assert [m["role"] for m in out["messages"]] == ["system", "user", "user"]


def test_the_instructions_forbid_narrating_a_call():
    text = build_instructions(extract_tools([{"type": "function", "function": {"name": "Bash"}}]), None)
    assert "do not describe the call in plain text" in text
    assert "exactly as they are listed" in text


def test_tool_choice_none_sends_no_protocol_and_leaves_the_parser_disarmed():
    """Found by lanes B and G: with tool_choice="none" the model is given no
    protocol, so _bridge must be None or rewrite_stream would parse a tag the
    model was never told about."""
    body = {"model": "opencode/big-pickle",
            "messages": [{"role": "user", "content": "hi"}],
            "tool_choice": "none",
            "tools": [{"type": "function", "function": {"name": "Bash",
                                                        "parameters": {"type": "object", "properties": {}}}}]}
    _, out, _ = _oc().prepare("opencode/big-pickle", body)
    assert "# Tool calling" not in out["messages"][0]["content"]
    assert out["_bridge"] is None


# ---- the stream rewrite ---------------------------------------------------- #

def test_the_upstream_stream_is_rewritten_into_openai_tool_calls():
    out = rewrite_stream(sse({"content": "Look.<tool_call>{\"name\": \"read_file\", "},
                             {"content": "\"arguments\": {\"path\": \"x\"}}</tool_call>Found it."},
                             usage={"total_tokens": 5}), NAMES, True)
    got = events_of(out)
    assert got[:3] == [("text", "Look."), ("tool", "read_file"), ("text", "Found it.")]
    assert ("fin", "tool_calls") in got and ("usage", None) in got


def test_a_stream_with_no_call_keeps_its_own_finish_and_text():
    out = rewrite_stream(sse({"content": "plain answer"}), NAMES, True)
    assert events_of(out) == [("text", "plain answer"), ("fin", "stop")]


def test_a_body_without_bridged_tools_is_returned_unchanged():
    text = sse({"content": "<tool_call>{\"name\":\"x\"}</tool_call>"})
    assert rewrite_stream(text, set(), False) == text
    assert rewrite_stream(text, NAMES, False) == text


# ---- the request side ------------------------------------------------------ #

def test_instructions_name_the_tools_and_honour_tool_choice():
    tools = [{"type": "function", "function": {"name": "Bash", "description": "Run a command",
                                               "parameters": {"type": "object", "properties": {}}}}]
    specs = extract_tools(tools)
    text = build_instructions(specs, None)
    assert "### Bash" in text and "Run a command" in text and "<tool_call>" in text
    assert "MUST call at least one tool" not in text
    assert "MUST call the tool named \"Bash\"" in build_instructions(specs, {"type": "function", "function": {"name": "Bash"}})
    assert "MUST call at least one tool" in build_instructions(specs, "required")
    assert build_instructions(specs, "none") == ""
    assert build_instructions([], None) == ""
    assert parse_tool_choice(None) == ("auto", None)


def test_history_renders_tool_calls_and_results_as_plain_turns():
    msgs = [{"role": "user", "content": "list files"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": "{\"command\":\"ls\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "Bash", "content": "a b c"}]
    out = render_history(msgs, NAMES)
    assert out[1]["content"].startswith("<tool_call>")
    assert '"name": "Bash"' in out[1]["content"]
    assert out[2] == {"role": "user", "content": '<tool_result tool="Bash">\na b c\n</tool_result>'}


# ---- through the provider -------------------------------------------------- #

def _oc(**cfg):
    from zcode_gateway.opencode import OpenCode
    from zcode_gateway.config import OpenCodeConfig
    return OpenCode(OpenCodeConfig(enabled=True, **cfg))


def _body(tools=True):
    b = {"model": "opencode/mimo-v2.6-flash-free",
         "messages": [{"role": "system", "content": "You are terse."},
                      {"role": "user", "content": "list the files"}]}
    if tools:
        b["tools"] = [{"type": "function", "function": {"name": "Bash", "description": "Run a command"}}]
    return b


def test_the_client_tools_leave_the_tools_array_and_ride_in_the_prompt():
    _, out, _ = _oc().prepare("opencode/mimo-v2.6-flash-free", _body())
    names = [t["function"]["name"] for t in out["tools"]]
    assert names == ["read"]                            # OpenCode's own tool only; no fn_ hash
    system = out["messages"][0]["content"]
    assert "### Bash" in system and "<tool_call>" in system
    assert out["_bridge"] == ["Bash"]


def test_with_the_bridge_off_the_old_behaviour_is_kept():
    _, out, _ = _oc(tool_bridge=False).prepare("opencode/mimo-v2.6-flash-free", _body())
    names = [t["function"]["name"] for t in out["tools"]]
    assert names == ["read", "fn_" + names[1][3:]] and names[1].startswith("fn_")
    assert "### Bash" not in out["messages"][0]["content"]
    assert out["_bridge"] is None


def test_a_request_without_tools_has_no_bridge_and_no_instructions():
    _, out, _ = _oc().prepare("opencode/mimo-v2.6-flash-free", _body(tools=False))
    assert out["_bridge"] is None
    assert "<tool_call>" not in out["messages"][0]["content"]


def test_the_out_of_band_keys_never_reach_the_wire():
    _, out, _ = _oc().prepare("opencode/mimo-v2.6-flash-free", _body())
    assert out["_bridge"] == ["Bash"]                    # popped by the route before serializing


# ---- end to end through the route ----------------------------------------- #

class _State:
    def __init__(self, oc):
        self.opencode = oc
        self.opencode_http = None
        self.cfg = None


def _upstream_sse(content, finish="stop"):
    """What the tier sends back: one content delta per piece, then finish."""
    body = ""
    for piece in content:
        body += ("data: " + json.dumps({"id": "chatcmpl-x", "object": "chat.completion.chunk",
                                        "model": "mimo", "choices": [{"index": 0, "delta": {"content": piece},
                                                                     "finish_reason": None}]}) + "\n\n")
    body += ("data: " + json.dumps({"id": "chatcmpl-x", "object": "chat.completion.chunk", "model": "mimo",
                                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                                    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}) + "\n\n"
             + "data: [DONE]\n\n")
    return body


@pytest.mark.asyncio
async def test_a_tool_call_comes_back_to_the_client_under_its_own_name():
    """The whole point: the client offered "Bash", the model called it, and the
    client receives a real tool_calls entry named "Bash" (not fn_<hash>)."""
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    sent = []

    async def fake_post(url, headers, body, port, cancelled=None):
        b = json.loads(body)
        sent.append(b)
        return 200, _upstream_sse(['<tool_call>{"name": "Bash", "arguments": {"command": "ls"}}</tool_call>']), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc), _body() | {"stream": False}, None)
    assert r.status_code == 200, r.body
    msg = json.loads(r.body)["choices"][0]["message"]
    assert msg["tool_calls"][0]["function"]["name"] == "Bash"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"command": "ls"}
    assert json.loads(r.body)["choices"][0]["finish_reason"] == "tool_calls"
    # and what went upstream carried no hashed tool, and no wire-form key
    assert [t["function"]["name"] for t in sent[0]["tools"]] == ["read"]
    assert "_bridge" not in sent[0] and "_shape" not in sent[0]
    assert "### Bash" in sent[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_a_streamed_tool_call_reaches_the_client_as_tool_call_deltas():
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]

    async def fake_post(url, headers, body, port, cancelled=None):
        return 200, _upstream_sse(['Looking. <tool_call>{"name": ', '"Bash", "arguments": {"command": "ls"}}',
                                   '</tool_call>Done.']), 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc), _body() | {"stream": True}, None)
    chunks = b"".join([c async for c in r.body_iterator]).decode()
    names, texts, finish = [], [], None
    for line in chunks.splitlines():
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        for c in json.loads(line[6:])["choices"]:
            d = c.get("delta") or {}
            if d.get("tool_calls"):
                names.append(d["tool_calls"][0]["function"]["name"])
            if d.get("content"):
                texts.append(d["content"])
            if c.get("finish_reason"):
                finish = c["finish_reason"]
    assert names == ["Bash"] and texts == ["Looking. ", "Done."] and finish == "tool_calls"
    assert "<tool_call>" not in chunks                  # the protocol never leaks


@pytest.mark.asyncio
async def test_with_the_bridge_off_the_old_renamed_behaviour_is_untouched():
    oc = _oc(tool_bridge=False)
    oc._models = [{"id": "mimo-v2.6-flash-free"}]

    async def fake_post(url, headers, body, port, cancelled=None):
        b = json.loads(body)
        hashed = [t["function"]["name"] for t in b["tools"]][1]
        native = {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c", "type": "function",
                                                                     "function": {"name": hashed, "arguments": "{}"}}]},
                               "finish_reason": None}]}
        text = ("data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "model": "m",
                                       "choices": native["choices"]}) + "\n\n"
                + "data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "model": "m",
                                         "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}) + "\n\n"
                + "data: [DONE]\n\n")
        return 200, text, 0

    oc.post = fake_post
    from zcode_gateway.api_openai import _opencode_chat
    r = await _opencode_chat(_State(oc), _body() | {"stream": False}, None)
    assert json.loads(r.body)["choices"][0]["message"]["tool_calls"][0]["function"]["name"].startswith("fn_")


@pytest.mark.asyncio
async def test_a_tool_result_turn_is_sent_upstream_in_the_protocol_form():
    oc = _oc()
    oc._models = [{"id": "mimo-v2.6-flash-free"}]
    sent = []

    async def fake_post(url, headers, body, port, cancelled=None):
        sent.append(json.loads(body))
        return 200, _upstream_sse(["ok"]), 0

    oc.post = fake_post
    body = _body()
    body["messages"] += [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": "{\"command\":\"ls\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "Bash", "content": "a b c"}]
    from zcode_gateway.api_openai import _opencode_chat
    await _opencode_chat(_State(oc), body | {"stream": False}, None)
    roles = [m["role"] for m in sent[0]["messages"]]
    assert "tool" not in roles                        # rendered as plain turns
    assert any("<tool_result tool=\"Bash\">" in (m["content"] or "") for m in sent[0]["messages"])

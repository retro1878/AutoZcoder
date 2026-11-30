"""aggregate_openai_stream review fixes (3.0.0.14)."""
import json

from zcode_gateway.aggregate import aggregate_openai_stream


def _sse(*events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


def _delta(**d):
    return {"id": "c1", "created": 100, "choices": [{"index": 0, "delta": d}]}


def test_streamed_refusal_is_concatenated():
    out = aggregate_openai_stream(_sse(_delta(refusal="I can"), _delta(refusal="not help"),
                                       _delta(refusal=".")), "m", "fb")
    msg = out["choices"][0]
    assert msg["message"]["refusal"] == "I cannot help." and msg["finish_reason"] == "content_filter"


def test_null_id_or_created_in_a_later_frame_keeps_the_earlier_values():
    out = aggregate_openai_stream(_sse(_delta(content="hi"),
                                       {"id": None, "created": None, "usage": {"total_tokens": 3}}),
                                  "m", "fb")
    assert out["id"] == "c1" and out["created"] == 100 and out["usage"] == {"total_tokens": 3}


def test_tool_calls_null_index_joined_arguments_and_tool_calls_finish_reason():
    out = aggregate_openai_stream(_sse(
        _delta(tool_calls=[{"index": None, "id": "t0", "function": {"name": "a", "arguments": '{"x":'}}]),
        _delta(tool_calls=[{"index": 1, "id": "t1", "function": {"name": "b", "arguments": "{}"}}]),
        _delta(tool_calls=[{"index": 0, "function": {"arguments": "1}"}}]),
        _delta(tool_calls=[{"index": 0, "function": {"arguments": 5}}]),     # not a string: ignored
    ), "m", "fb")
    choice = out["choices"][0]
    calls = choice["message"]["tool_calls"]
    assert [c["id"] for c in calls] == ["t0", "t1"]
    assert calls[0]["function"]["arguments"] == '{"x":1}'
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] is None


def test_an_error_frame_is_not_folded_over_a_refusal_and_dict_errors_read_cleanly():
    out = aggregate_openai_stream(_sse(_delta(refusal="no"), {"error": {"code": "x", "message": "boom"}}),
                                  "m", "fb")
    assert out["choices"][0]["message"]["content"] == ""
    only_err = aggregate_openai_stream(_sse({"error": {"code": "x", "message": "boom"}}), "m", "fb")
    assert only_err["choices"][0]["message"]["content"] == "boom"

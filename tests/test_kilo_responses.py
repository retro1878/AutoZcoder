"""Two additions borrowed from Polygate: the Kilo Free pass-through and the
OpenAI Responses endpoint. Both reuse the ZCode machinery underneath."""
import json
import time
import types

import pytest
from fastapi.testclient import TestClient

from zcode_gateway import api_responses as ar
from zcode_gateway.kilo import Kilo, KiloConfig


def _chat_frame(delta):
    return ("data: " + json.dumps({"id": "c", "choices": [{"index": 0, "delta": delta}]}) + chr(10) * 2).encode()


# ---- Kilo: pure logic ------------------------------------------------------ #

def test_kilo_prefix_and_upstream_id():
    assert Kilo.is_kilo("kilo/kilo-auto/free") and Kilo.is_kilo("KILO/x")
    assert not Kilo.is_kilo("GLM-5.4") and not Kilo.is_kilo(None)
    assert Kilo().upstream_id("kilo/nvidia/nemotron:free") == "nvidia/nemotron:free"


def test_kilo_catalog_keeps_free_chat_models_and_prefixes_them():
    k = Kilo()
    data = {"data": [
        {"id": "kilo-auto/free", "isFree": True, "context_length": 256000,
         "top_provider": {"max_completion_tokens": 32768},
         "supported_parameters": ["max_tokens", "tools", "reasoning"]},
        {"id": "kilo-auto/efficient", "isFree": False},
        {"id": "kilo/content-safety", "isFree": True},
    ]}
    import httpx
    seen = []

    class Http:
        async def get(self, url, timeout=None):
            seen.append(url)
            return httpx.Response(200, json=data, request=httpx.Request("GET", url))
    import asyncio
    asyncio.run(k.refresh_catalog(Http()))
    assert seen == ["https://api.kilo.ai/api/gateway/v1/models"]
    ids = [m["id"] for m in k.catalogue()]
    assert ids == ["kilo/free", "kilo/kilo-auto/free"]         # our router alias, then paid/non-chat dropped
    m = k.catalogue()[0]
    assert m["router"] is True                                 # the alias, not a real model
    m = k.catalogue()[1]
    assert m["max_output_tokens"] == 32768 and m["reasoning"] is True
    assert k.upstream_id("kilo/kilo-auto/free") == "kilo-auto/free"
    assert k.knows("kilo/kilo-auto/free") and not k.knows("kilo/nope")


def test_kilo_error_translation():
    t = Kilo.translate_error
    assert t(401, {"error": {"code": "PAID_MODEL_AUTH_REQUIRED", "message": "sign in"}}) == (
        404, "model_not_available", "sign in")
    assert t(429, {"error": {"code": "PROMOTION_MODEL_LIMIT_REACHED", "message": "x"}})[1] == "free_allowance_reached"
    assert t(500, {"error": {"code": "server_error"}}) == (500, "server_error", "Kilo HTTP 500")
    assert t(502, None) == (502, "http_502", "Kilo HTTP 502")


def test_kilo_limit_pauses_the_address_then_clears_on_success():
    k = Kilo()
    assert k.limited() == 0
    k.note_limit()
    assert 0 < k.limited() <= 30 * 60
    k.note_success()
    assert k.limited() == 0


def test_kilo_sends_no_authorization_without_a_key():
    assert "authorization" not in Kilo().headers()
    assert Kilo(KiloConfig(api_key="k")).headers()["authorization"] == "Bearer k"


# ---- Responses: pure translation ------------------------------------------ #

def test_responses_request_becomes_a_chat_request():
    chat = ar.request_to_chat({
        "model": "m", "instructions": "be brief",
        "input": [{"role": "user", "content": "hi"},
                  {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{\"a\":1}"},
                  {"type": "function_call_output", "call_id": "c1", "output": "{\"r\":2}"},
                  {"role": "user", "content": [{"type": "input_text", "text": "and now?"},
                                               {"type": "input_image", "image_url": "data:image/png;base64,AA"}]}],
        "max_output_tokens": 99, "reasoning": {"effort": "high"},
        "tools": [{"type": "function", "name": "f", "description": "d", "parameters": {"type": "object"}}],
        "tool_choice": "auto", "stream": True})
    assert [m["role"] for m in chat["messages"]] == ["system", "user", "assistant", "tool", "user"]
    assert chat["messages"][2]["tool_calls"][0]["function"]["name"] == "f"
    assert chat["messages"][3]["tool_call_id"] == "c1"
    assert chat["messages"][4]["content"][1]["image_url"]["url"].startswith("data:image/png")
    assert chat["max_tokens"] == 99 and chat["reasoning_effort"] == "high" and chat["stream"] is True
    assert chat["tools"][0]["function"]["name"] == "f" and chat["tool_choice"] == "auto"


def test_responses_rejects_what_it_cannot_carry():
    with pytest.raises(ValueError, match="unsupported input item type"):
        ar.request_to_chat({"input": [{"type": "web_search_call"}]})
    with pytest.raises(ValueError, match="non-empty"):
        ar.request_to_chat({"input": []})
    assert ar.request_to_chat({"input": "hello"})["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]


def test_chat_completion_becomes_a_response_object():
    resp = ar.chat_to_response({
        "choices": [{"message": {"role": "assistant", "content": "done",
                                 "tool_calls": [{"id": "call_1", "type": "function",
                                                 "function": {"name": "f", "arguments": "{\"a\": 1}"}}]},
                     "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}}, "GLM-5.4", "resp_1")
    assert resp["id"] == "resp_1" and resp["object"] == "response" and resp["status"] == "completed"
    assert [i["type"] for i in resp["output"]] == ["message", "function_call"]
    assert resp["output"][1]["call_id"] == "call_1" and resp["output"][1]["arguments"] == '{"a": 1}'
    assert resp["usage"] == {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}
    truncated = ar.chat_to_response({"choices": [{"message": {"content": "cut"}, "finish_reason": "length"}]}, "m")
    assert truncated["status"] == "incomplete" and truncated["incomplete_details"]["reason"] == "max_output_tokens"


def _sse_text(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


# ---- Responses: endpoint over a stubbed service --------------------------- #

def _app(tmp_path):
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
    return cfg, create_app(cfg)


def _chat_stream(text, finish="stop"):
    """A Chat SSE body in the shape the service aggregates."""
    base = {"id": "chatcmpl_x", "object": "chat.completion.chunk", "created": 1, "model": "GLM-5.4"}
    frames = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
        {**base, "choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}},
    ]
    return "".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n"


class _FakeService:
    def __init__(self, text):
        self.text = text
    async def open_stream(self, payload, **kw):
        return types.SimpleNamespace(first=None, events=self._ev(), include_usage=False, body={"model": kw["model"]})
    async def _ev(self):
        if False:
            yield None
    async def stream_from(self, handle, **kw):
        # yields raw Chat SSE frames (bytes), as the real one does
        for frame in self.text.split("\n\n"):
            if frame.strip():
                yield (frame + "\n\n").encode()
    async def complete(self, payload, **kw):
        return types.SimpleNamespace(raw=self.text.encode())
    async def _close(self, handle):
        pass


def test_responses_endpoint_json_and_stream(tmp_path, monkeypatch):
    cfg, app = _app(tmp_path)
    monkeypatch.chdir(tmp_path)
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        app.state.app_state.service = _FakeService(_chat_stream("hello there"))
        r = client.post("/v1/responses", json={"model": "GLM-5.4", "input": "say hi"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["object"] == "response" and body["output"][0]["content"][0]["text"] == "hello there"
        assert body["status"] == "completed" and body["usage"]["output_tokens"] == 1

        r = client.post("/v1/responses", json={"model": "GLM-5.4", "input": "say hi", "stream": True})
        assert r.status_code == 200
        events = [line[7:] for line in r.text.splitlines() if line.startswith("event: ")]
        assert events[0] == "response.created" and events[-1] == "response.completed"
        assert "response.output_text.delta" in events
        done = json.loads([l[6:] for l in r.text.splitlines() if l.startswith("data: ")][-1])
        assert done["response"]["output"][0]["content"][0]["text"] == "hello there"

        # refusals
        assert client.post("/v1/responses", json={"model": "m", "input": "x", "previous_response_id": "r"}).status_code == 400
        assert client.post("/v1/responses", json={"model": "m", "input": [{"type": "web_search_call"}]}).status_code == 400


# ---- Kilo: endpoint over a stubbed upstream ------------------------------- #

class _KiloHttp:
    def __init__(self, status=200, payload=None):
        self.status, self.payload, self.calls = status, payload, []
    async def aclose(self):
        pass
    async def get(self, url, timeout=None):
        self.calls.append(("GET", url))
        import httpx
        return httpx.Response(200, json={"data": [{"id": "kilo-auto/free", "isFree": True,
                                                    "context_length": 1, "top_provider": {}}]},
                              request=httpx.Request("GET", url))
    async def post(self, url, json=None, headers=None):
        self.calls.append(("POST", url, json))
        import httpx
        return httpx.Response(self.status, json=self.payload or {
            "id": "x", "object": "chat.completion", "model": "kilo-auto/free",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost": 0}},
            request=httpx.Request("POST", url))


def test_kilo_models_short_circuit_before_the_zcode_pool(tmp_path, monkeypatch):
    cfg, app = _app(tmp_path)
    monkeypatch.chdir(tmp_path)
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        http = _KiloHttp()
        app.state.app_state.kilo_http = http
        app.state.app_state.kilo = Kilo(KiloConfig(enabled=True))
        # the pool is empty: a ZCode model would be 503, a Kilo model is served
        assert client.post("/v1/chat/completions", json={"model": "GLM-5.4", "messages": [{"role": "user", "content": "x"}]}).status_code == 503
        r = client.post("/v1/chat/completions", json={"model": "kilo/kilo-auto/free",
                                                       "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["message"]["content"] == "ok"
        sent = [c for c in http.calls if c[0] == "POST"][0]
        assert sent[1] == "https://api.kilo.ai/api/gateway/v1/chat/completions"
        assert sent[2]["model"] == "kilo-auto/free"             # prefix stripped
        ids = [m["id"] for m in client.get("/v1/models").json()["data"]]
        assert "GLM-5.4" in ids and "kilo/kilo-auto/free" in ids and "kilo/free" in ids
        assert client.post("/v1/chat/completions", json={"model": "kilo/nope", "messages": [{"role": "user", "content": "x"}]}).status_code == 404


def test_kilo_paid_model_and_allowance_are_reported_not_retried(tmp_path, monkeypatch):
    cfg, app = _app(tmp_path)
    monkeypatch.chdir(tmp_path)
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        app.state.app_state.kilo = Kilo(KiloConfig(enabled=True))
        http = _KiloHttp(status=401, payload={"error": {"code": "PAID_MODEL_AUTH_REQUIRED", "message": "sign in"}})
        app.state.app_state.kilo_http = http
        r = client.post("/v1/chat/completions", json={"model": "kilo/kilo-auto/free", "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_available"
        http = _KiloHttp(status=429, payload={"error": {"code": "PROMOTION_MODEL_LIMIT_REACHED", "message": "limit"}})
        app.state.app_state.kilo_http = http
        r = client.post("/v1/chat/completions", json={"model": "kilo/kilo-auto/free", "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 429 and r.json()["error"]["code"] == "free_allowance_reached"
        assert r.json()["error"]["retry_after"] > 0
        # the second request is refused locally: the address is known to be spent
        http.calls.clear()
        r = client.post("/v1/chat/completions", json={"model": "kilo/kilo-auto/free", "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 429 and not [c for c in http.calls if c[0] == "POST"]


def test_kilo_disabled_leaves_everything_as_it_was(tmp_path, monkeypatch):
    cfg, app = _app(tmp_path)
    monkeypatch.chdir(tmp_path)
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        assert app.state.app_state.kilo is None
        ids = [m["id"] for m in client.get("/v1/models").json()["data"]]
        assert not any(i.startswith("kilo/") for i in ids)


def test_live_relay_tool_fragments_are_linear_not_quadratic():
    # The relay asks the state for the fragments since its last delta on every
    # event. The first version copied the whole fragment list each time
    # (tuple(...) of everything so far), so a 16k-fragment tool call spent
    # 4 s on the event loop while the state-side test still passed. Check the
    # isolated slice (immune to JSON-speed noise) and the relay output.
    from zcode_gateway.aggregate import ChatStreamState
    from zcode_gateway.api_responses import LiveResponsesStream

    st = ChatStreamState("m", "id")
    t0 = time.perf_counter()
    for _ in range(16000):
        st.feed({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "a"}}]}}]})
    feed_s = time.perf_counter() - t0
    assert len(st.tool_fragments_since(0, 0)) == 16000
    assert st.tool_fragments_since(0, 15999) == ["a"]
    # feeding alone (no relay) is about 60 ms; the quadratic relay made this 4 s
    assert feed_s < 1.0, f"feeding 16k fragments took {feed_s:.2f}s"

    chunks = [_chat_frame({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                          "function": {"name": "w", "arguments": ""}}]})]
    chunks += [_chat_frame({"tool_calls": [{"index": 0, "function": {"arguments": "x" * 8}}]})] * 500
    lr = LiveResponsesStream("m", "resp_1")
    deltas = 0
    for ch in chunks:
        lr.feed(ch)
        for ev in lr.events():
            if b"function_call_arguments.delta" in ev:
                deltas += 1
    out = list(lr.finish())
    assert deltas == 500
    # every delta carried a piece of the argument, and the done event names the call
    assert b'response.function_call_arguments.done' in b''.join(out)

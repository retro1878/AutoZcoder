"""Regressions for docs/GATEWAY_RELEASE_REVIEW.md (F01–F09).

Every test here failed on the unfixed checkout and uses only local stubs and
synthetic ledger rows: no provider, account or network access."""
import asyncio
import json
import sqlite3
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zcode_gateway import api_responses as ar
from zcode_gateway.app import InferenceRequests, create_app
from zcode_gateway.config import load_config
from zcode_gateway.kilo import Kilo, KiloConfig
from zcode_gateway.pool import Account, AccountState
from zcode_gateway.service import NoAccountsAvailable, UpstreamFailure
from zcode_gateway.store import Store, _latency_percentiles


# ---- shared scaffolding ------------------------------------------------------ #

def _app(tmp_path, config="server:\n  host: 127.0.0.1\n"):
    conf = tmp_path / "config.yaml"
    conf.write_text(config, encoding="utf-8")
    cfg = load_config(conf)
    cfg.update.enabled = False
    cfg.pool.balance_poll_seconds = 0
    cfg.accounts.source = "pool_file"
    cfg.accounts.pool_file = str(tmp_path / "empty.json")
    (tmp_path / "empty.json").write_text('{"accounts": []}', encoding="utf-8")
    cfg.store.sqlite_path = str(tmp_path / "g.db")
    cfg.logging.capture_dir = str(tmp_path / "logs")
    return cfg, conf, create_app(cfg)


def _chat_stream(text, finish="stop", error_after=None):
    """A Chat SSE body: one content frame, an optional error frame after the
    content, a finish frame, a usage frame, then [DONE]."""
    base = {"id": "chatcmpl_x", "object": "chat.completion.chunk", "created": 1, "model": "GLM-5.4"}
    frames = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]}]
    if error_after is not None:
        frames.append({"error": {"code": error_after, "message": "upstream cut the stream"}})
    frames += [
        {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
        {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}},
    ]
    return "".join("data: " + json.dumps({**base, **f}) + "\n\n" for f in frames) + "data: [DONE]\n\n"


def _events(text):
    """[(event name, parsed data)] from an SSE body."""
    out, name = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: ") and name is not None:
            out.append((name, json.loads(line[6:])))
            name = None
    return out


class _FakeService:
    """Stands in for ChatService. `fail` is raised from open_stream/complete
    (the primary path); otherwise `text` is the aggregated Chat SSE answer.
    `complete` returns a CallResult-like object with a `.raw` body."""

    def __init__(self, text="", fail=None):
        self.text, self.fail, self.calls, self.sent = text, fail, 0, []

    async def open_stream(self, payload, **kw):
        self.sent.append(payload)
        self.calls += 1
        if self.fail:
            raise self.fail
        return types.SimpleNamespace(first=None, events=self._ev(), include_usage=False,
                                     body={"model": kw["model"]}, closed=True)

    async def _ev(self):
        if False:
            yield None

    async def stream_from(self, handle, **kw):
        for frame in self.text.split("\n\n"):
            if frame.strip():
                yield (frame + "\n\n").encode()

    async def complete(self, payload, **kw):
        self.sent.append(payload)
        self.calls += 1
        if self.fail:
            raise self.fail
        return types.SimpleNamespace(raw=self.text.encode())

    async def _close(self, handle):
        pass

    async def aclose(self):
        pass


class _KiloHttp:
    """Kilo upstream stub: `answers` is a list of (status, payload) consumed
    one per POST; every GET answers a one-model catalog."""

    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    async def aclose(self):
        pass

    async def get(self, url, timeout=None):
        import httpx
        return httpx.Response(200, json={"data": [{"id": "kilo-auto/free", "isFree": True,
                                                    "context_length": 1, "top_provider": {}}]},
                              request=httpx.Request("GET", url))

    async def post(self, url, json=None, headers=None):
        self.calls.append(json)
        import httpx
        status, payload = self.answers.pop(0)
        return httpx.Response(status, json=payload, request=httpx.Request("POST", url))


def _kilo_completion(content="kilo says ok", finish="stop", model="kilo-auto/free"):
    return {"id": "x", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def _kilo_ready(state, answers):
    """Kilo enabled, a fallback chain ending in a Kilo model, a stub upstream."""
    state.cfg.models.auto_free_fallback.enabled = True
    state.cfg.models.auto_free_fallback.chain = ["GLM-5.4", "kilo/kilo-auto/free"]
    state.kilo = Kilo(KiloConfig(enabled=True, rotate_exits=False))
    state.kilo_http = _KiloHttp(answers)


def _post(client, cfg, body):
    return client.post("/v1/responses", json=body, headers={"Authorization": f"Bearer {cfg.server.admin_key}"})


def _serving(app, service):
    """Swap the live ChatService for a fake. Must run inside the TestClient:
    app_state only exists once the lifespan has started."""
    app.state.app_state.service = service
    return service


# ---- F01: streaming fallback must keep the Responses protocol --------------- #

def test_f01_streaming_fallback_returns_responses_events_not_chat_json(tmp_path):
    cfg, _, app = _app(tmp_path)
    # the primary path cannot open; the route asks Kilo for a plain
    # completion; the client asked for a stream
    with TestClient(app) as client:
        state = app.state.app_state
        state.service = _FakeService(fail=NoAccountsAvailable())
        _kilo_ready(state, [(200, _kilo_completion("from kilo"))])
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "say hi", "stream": True})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _events(r.text)
    names = [e for e, _ in events]
    assert names[0] == "response.created" and names[-1] == "response.completed"
    assert [d["delta"] for e, d in events if e == "response.output_text.delta"] == ["from kilo"]
    ids = {d["response"]["id"] for e, d in events if e in ("response.created", "response.completed")}
    assert len(ids) == 1, "every event must carry the same response id"
    assert names.count("response.completed") == 1 and "error" not in names


def test_f01_nonstreaming_fallback_is_a_response_object(tmp_path):
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        state = app.state.app_state
        state.service = _FakeService(fail=UpstreamFailure(503, "waf_block", "blocked"))
        _kilo_ready(state, [(200, _kilo_completion("plain kilo"))])
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "say hi"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "response" and body["status"] == "completed"
    assert body["output"][0]["content"][0]["text"] == "plain kilo"


@pytest.mark.parametrize("stream", [False, True])
def test_f01_fallback_failure_keeps_its_status(tmp_path, stream):
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        state = app.state.app_state
        state.service = _FakeService(fail=NoAccountsAvailable())
        _kilo_ready(state, [(500, {"error": {"code": "server_error"}})])
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "say hi", "stream": stream})
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "server_error"          # never wrapped as a Responses object


# ---- F02: the terminal event must match the response status ----------------- #

def test_f02_length_limited_stream_ends_in_response_incomplete(tmp_path):
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        _serving(app, _FakeService(_chat_stream("cut off mid-fi", finish="length")))
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "say hi", "stream": True})
    events = _events(r.text)
    terminal = [e for e, _ in events if e in ("response.completed", "response.incomplete", "error")]
    assert terminal == ["response.incomplete"]
    final = events[-1][1]["response"]
    assert final["status"] == "incomplete"
    assert final["incomplete_details"] == {"reason": "max_output_tokens"}
    assert [d["delta"] for e, d in events if e == "response.output_text.delta"] == ["cut off mid-fi"]


def test_f02_normal_completion_still_ends_in_response_completed(tmp_path):
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        _serving(app, _FakeService(_chat_stream("all done")))
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "say hi", "stream": True})
    events = _events(r.text)
    assert [e for e, _ in events][-1] == "response.completed"
    assert events[-1][1]["response"]["status"] == "completed"


def test_f02_partial_text_then_upstream_error_never_announces_completion(tmp_path):
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        _serving(app, _FakeService(_chat_stream("partial answer", error_after="overloaded")))
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "say hi", "stream": True})
    events = _events(r.text)
    names = [e for e, _ in events]
    assert "response.completed" not in names and "response.incomplete" not in names
    # one terminal event, in the protocol's own shape: response.failed carrying
    # the failed response object
    assert names[-1] == "response.failed"
    failed = events[-1][1]["response"]
    assert failed["status"] == "failed" and failed["error"]["code"] == "overloaded"
    # nothing the model produced is lost
    assert [d["delta"] for e, d in events if e == "response.output_text.delta"] == ["partial answer"]


def test_f02_partial_text_then_upstream_error_is_a_502_not_a_completed_json(tmp_path):
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        _serving(app, _FakeService(_chat_stream("partial answer", error_after="overloaded")))
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "say hi"})
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "overloaded"


def test_f02_no_item_reads_completed_inside_a_non_completed_response(tmp_path):
    """Whatever the ending, the response object and the items inside it must
    tell the same story, in the stream and in the JSON alike."""
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        # length-limited
        _serving(app, _FakeService(_chat_stream("cut", finish="length")))
        stream = _events(_post(client, cfg, {"model": "GLM-5.4", "input": "x", "stream": True}).text)
        final = stream[-1][1]["response"]
        assert stream[-1][0] == "response.incomplete"
        assert final["status"] == "incomplete" and final["output"][0]["status"] == "incomplete"
        done = [d["item"] for e, d in stream if e == "response.output_item.done"]
        assert done and all(i["status"] == "incomplete" for i in done)
        body = _post(client, cfg, {"model": "GLM-5.4", "input": "x"}).json()
        assert body["status"] == "incomplete" and body["output"][0]["status"] == "incomplete"
        # failed after partial text
        _serving(app, _FakeService(_chat_stream("part", error_after="overloaded")))
        stream = _events(_post(client, cfg, {"model": "GLM-5.4", "input": "x", "stream": True}).text)
        failed = stream[-1][1]["response"]
        assert stream[-1][0] == "response.failed"
        assert failed["status"] == "failed" and failed["incomplete_details"] is None
        assert all(i["status"] == "incomplete" for i in failed["output"])
        done = [d["item"] for e, d in stream if e == "response.output_item.done"]
        assert done and all(i["status"] == "incomplete" for i in done)
        # and a normal answer still reads completed everywhere
        _serving(app, _FakeService(_chat_stream("fine")))
        body = _post(client, cfg, {"model": "GLM-5.4", "input": "x"}).json()
        assert body["status"] == "completed" and body["output"][0]["status"] == "completed"


# ---- F03: /v1/responses must count as active inference ---------------------- #

class _HoldingService(_FakeService):
    """open_stream blocks until `release` is set, then answers with `text`."""

    def __init__(self, text):
        super().__init__(text)
        self.entered = threading.Event()        # set from the app loop
        self.release = threading.Event()        # set from the test thread

    async def open_stream(self, payload, **kw):
        self.entered.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        return await super().open_stream(payload, **kw)


def test_f03_responses_stream_counts_as_active_inference_until_the_last_frame(tmp_path):
    cfg, _, app = _app(tmp_path)
    holding = _HoldingService(_chat_stream("hello there"))
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        _serving(app, holding)
        box = {}

        def post():
            box["r"] = client.post("/v1/responses", json={"model": "GLM-5.4", "input": "x", "stream": True},
                                   headers=h)
        worker = threading.Thread(target=post)
        worker.start()
        try:
            assert holding.entered.wait(10), "the stream never reached open_stream"
            # the request is parked inside open_stream: it must already be counted
            assert state.active_inference == 1
            assert client.get("/admin/dash/active", headers=h).json() == {"active": 1}
        finally:
            holding.release.set()
            worker.join(10)
        r = box["r"]
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert [e for e, _ in _events(r.text)][-1] == "response.completed"
    assert state.active_inference == 0
    with TestClient(app) as client:
        assert client.get("/admin/dash/active", headers=h).json() == {"active": 0}


def test_f03_update_idle_check_reads_the_counter(monkeypatch):
    """The deploy gate is what consumes the counter: a busy gateway must refuse."""
    from types import SimpleNamespace
    from fastapi import HTTPException
    from zcode_gateway import api_dash
    state = SimpleNamespace(active_inference=1)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(api_dash._check_update_idle(state))
    assert refused.value.status_code == 409


def test_f03_counter_returns_to_zero_after_an_upstream_error_and_a_400(tmp_path):
    cfg, _, app = _app(tmp_path)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        _serving(app, _FakeService(fail=UpstreamFailure(502, "transport_error", "down")))
        assert _post(client, cfg, {"model": "GLM-5.4", "input": "x", "stream": True}).status_code == 502
        assert state.active_inference == 0
        assert _post(client, cfg, {"model": "GLM-5.4", "input": [{"type": "web_search_call"}]}).status_code == 400
        assert state.active_inference == 0
        assert client.get("/admin/dash/active", headers=h).json() == {"active": 0}


def test_f03_sequential_requests_never_underflow(tmp_path):
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        state = app.state.app_state
        _serving(app, _FakeService(_chat_stream("x")))
        for _ in range(3):
            assert _post(client, cfg, {"model": "GLM-5.4", "input": "x"}).status_code == 200
            assert state.active_inference == 0
        # a refused request (400) and a failed one (502) must give the counter back too
        assert _post(client, cfg, {"model": "GLM-5.4", "input": [{"type": "web_search_call"}]}).status_code == 400
        assert state.active_inference == 0
        _serving(app, _FakeService(fail=UpstreamFailure(502, "transport_error", "down")))
        assert _post(client, cfg, {"model": "GLM-5.4", "input": "x", "stream": True}).status_code == 502
        assert state.active_inference == 0


def test_f03_middleware_counts_exactly_the_inference_posts():
    assert InferenceRequests.paths == {
        "/v1/chat/completions", "/v1/completions", "/v1/messages", "/v1/responses"}


# ---- F04: unsupported parts must be refused, never dropped ------------------ #

@pytest.mark.parametrize("bad_part", [
    {"type": "input_file", "file_id": "file-123"},                   # an attachment we cannot carry
    {"type": "input_image", "image_url": ""},                          # empty URL
    {"type": "input_image"},                                           # no URL at all
    {"type": "input_image", "image_url": {"file_id": "f-9"}},         # URL object without a url
    "not-even-an-object",
])
def test_f04_unsupported_content_part_is_a_400(tmp_path, bad_part):
    cfg, _, app = _app(tmp_path)
    service = _FakeService(_chat_stream("never reached"))
    body = {"model": "GLM-5.4", "instructions": "Review the attached document.",
            "input": [{"role": "user", "content": [
                {"type": "input_text", "text": "What does the file say?"}, bad_part]}]}
    with TestClient(app) as client:
        _serving(app, service)
        r = _post(client, cfg, body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "invalid_request_error"
    assert service.calls == 0, "an invalid request must not reach the upstream"
    # the message names where, not what: the part's own content is not echoed
    assert "input item 0" in r.json()["error"]["message"]
    assert "content part 1" in r.json()["error"]["message"]
    assert "file-123" not in r.text and "f-9" not in r.text


@pytest.mark.parametrize("content", [None, [], [{"type": "input_image", "image_url": ""}]])
def test_f04_instructions_plus_unusable_user_content_is_a_400(tmp_path, content):
    cfg, _, app = _app(tmp_path)
    service = _FakeService(_chat_stream("never reached"))
    with TestClient(app) as client:
        _serving(app, service)
        r = _post(client, cfg, {"model": "GLM-5.4", "instructions": "be brief",
                                "input": [{"role": "user", "content": content}]})
    assert r.status_code == 400
    assert service.calls == 0


def test_f04_valid_text_and_image_request_is_still_carried(tmp_path):
    cfg, _, app = _app(tmp_path)
    service = _FakeService(_chat_stream("looks fine"))
    image = {"type": "input_image", "image_url": "data:image/png;base64,AA"}
    with TestClient(app) as client:
        _serving(app, service)
        r = _post(client, cfg, {"model": "GLM-5.4", "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "what is this?"}, image]}]})
    assert r.status_code == 200, r.text
    assert r.json()["output"][0]["content"][0]["text"] == "looks fine"
    assert service.calls == 1
    assert service.sent[0]["messages"][0]["content"] == [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": image["image_url"]}}]


# ---- F07: one percentile convention for both latency reports ---------------- #

@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "latency.db"))
    yield s
    s.close()


@pytest.mark.parametrize("durations,expected_p50", [
    ([10, 100], 10),             # the report's exact case: nearest-rank p50 is the lower sample
    ([100, 10], 10),
    ([10], 10),
    ([10, 10, 100], 10),         # ties
    ([10, 20, 30, 40], 20),
])
def test_f07_overview_and_standalone_agree_on_p50(store, durations, expected_p50):
    for ms in durations:
        store.record(ts=time.time() - 10, status=200, duration_ms=ms, model="m", account_id="a")
    overview = store.analytics_overview("24h")["latency"]
    standalone = store.latency_percentiles(86400)
    assert standalone["p50"] == overview["p50"] == expected_p50
    assert standalone["samples"] == overview["samples"] == len(durations)


def test_f07_zero_samples_and_invalid_durations(store):
    assert store.latency_percentiles(3600) == {"p50": 0, "p90": 0, "p99": 0, "samples": 0}
    now = time.time()
    store.record(ts=now - 5, status=200, duration_ms=-1)          # negative: not a valid sample
    store.record(ts=now - 5, status=200, duration_ms=None)        # missing: not a valid sample
    store.record(ts=now - 5, status=200, duration_ms=0)           # zero is a real, valid duration
    lat = store.latency_percentiles(3600)
    assert lat["samples"] == 1 and lat["p50"] == 0
    assert store.analytics_overview("24h")["latency"]["samples"] == 1


def test_f07_window_boundary_is_half_open_in_both(store):
    now = 1793363143.5
    store.record(ts=now - 3600 - .01, status=200, duration_ms=999)
    store.record(ts=now - 3600, status=200, duration_ms=1)
    store.record(ts=now, status=200, duration_ms=500)
    real_time = time.time
    time.time = lambda: now
    try:
        overview = store.analytics_overview("1h", now=now)["latency"]
        standalone = store.latency_percentiles(3600)
    finally:
        time.time = real_time
    assert standalone["samples"] == overview["samples"] == 1
    assert standalone["p50"] == overview["p50"] == 1


# ---- F08: a report must not hold up a usage write (measured) ----------------- #

ROWS = 50_000


def _seed(store, rows, spread_s=None):
    """`spread_s` scatters the rows over that many seconds (production
    density: ~80k rows over 30 days); default packs them into rows * 10 ms."""
    store._conn.executemany(
        "INSERT INTO usage (ts, account_id, client_key, dialect, model, variant, stream, status,"
        " duration_ms, prompt_tokens, completion_tokens, total_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ((time.time() - i * (spread_s / rows if spread_s else .01), f"a{i % 7}", "k", "openai",
          f"m{i % 50}", "anthropic", 1, 200, float(i % 3000), 10, 5, 15) for i in range(rows)))
    store._conn.commit()
    # the report's GROUP BY ... ORDER BY sorts 50k rows in a temp file on some
    # platforms; keep the sort in memory so this measures lock contention only
    store._conn.execute("PRAGMA temp_store=MEMORY")
    with store._read_lock:
        store._read.execute("PRAGMA temp_store=MEMORY")


def _measure(store, during):
    """Start 20 writer records in a thread, run `during()` meanwhile; return
    (report_ms, per-write wait ms)."""
    waits = []
    errors = []

    def writer():
        for _ in range(20):
            t0 = time.perf_counter()
            try:
                store.record(status=200, duration_ms=1)
            except Exception as exc:                   # surfaced by the test, not lost in the thread
                errors.append(repr(exc))
            waits.append(time.perf_counter() - t0)
    thread = threading.Thread(target=writer)
    thread.start()
    t0 = time.perf_counter()
    during()
    report_ms = (time.perf_counter() - t0) * 1000
    thread.join()
    assert not errors, errors
    return report_ms, [w * 1000 for w in waits]


def test_f08_a_write_never_waits_behind_the_all_history_report(tmp_path):
    """Reports read on their own connection, so `record()` never queues behind
    one. Before: the report held the writer's lock for its whole run, and a
    write waited 1.6 s at 50k rows (9 s at 80k). The bound is loose enough
    for a slow CI box and tight enough to catch the lock coming back."""
    store = Store(str(tmp_path / "lead.db"))
    try:
        _seed(store, ROWS)
        report_ms, waits_ms = _measure(store, lambda: store.analytics_overview("all"))
        print(f"\nF08 rows={ROWS} report={report_ms:.0f}ms "
              f"write-wait max={max(waits_ms):.1f}ms mean={sum(waits_ms)/len(waits_ms):.1f}ms")
        assert report_ms > 20, "the report finished too fast to have overlapped the writes"
        assert max(waits_ms) < 250, f"a usage write waited {max(waits_ms):.0f}ms behind the report"
    finally:
        store.close()


def test_f08_metrics_summary_scans_the_window_not_the_table(tmp_path):
    """`summary()` feeds /metrics, polled every few seconds. Its grouped reads
    used to walk the whole table through the account index even for a one-hour
    window (2.5 s at 80k rows); pinned to the ts index the cost follows the
    window, not the ledger: 50k rows at production density, a 1h window."""
    store = Store(str(tmp_path / "metrics.db"))
    try:
        _seed(store, ROWS, spread_s=30 * 86400)
        # warm the page cache once so the timing measures the plan, not disk
        store.summary(3600)
        t0 = time.perf_counter()
        out = store.summary(3600)
        ms = (time.perf_counter() - t0) * 1000
        print(f"\nF08 summary(1h) over {ROWS} rows at 30-day density: {ms:.0f}ms, "
              f"{out['requests']} requests in window")
        assert 0 < out["requests"] < ROWS // 10, "the window should hold a fraction of the ledger"
        assert ms < 250, f"summary() took {ms:.0f}ms for a 1h window over {ROWS} rows"
        assert out["by_account"] and out["by_model"]
    finally:
        store.close()


def test_f08_concurrent_reports_share_the_report_connection_safely(tmp_path):
    """The dashboard polls several reports at once. They take turns on one
    report connection; nothing may interleave another report's transaction."""
    store = Store(str(tmp_path / "concurrent.db"))
    errors = []
    try:
        _seed(store, 2_000)
        reports = [lambda: store.analytics_overview("all"), lambda: store.analytics_overview("24h"),
                   lambda: store.summary(3600), lambda: store.latency_percentiles(3600),
                   lambda: store.error_breakdown(3600), lambda: store.hourly_series(24),
                   lambda: store.daily_buckets(7), lambda: store.by_client_key(3600)]
        def run(fn):
            for _ in range(12):
                try:
                    fn()
                except Exception as exc:                  # surfaced by the test, not lost in the thread
                    errors.append(repr(exc))
        threads = [threading.Thread(target=run, args=(fn,)) for fn in reports for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors[:5]
    finally:
        store.close()


def test_f08_report_connection_is_read_only_and_a_write_lands_after_a_snapshot(tmp_path):
    """query_only at the engine: a report can never write. And a write that
    lands while a report is open is invisible to that report and visible to
    the next one, so one report never mixes two ledgers."""
    store = Store(str(tmp_path / "snapshot.db"))
    try:
        store.record(status=200, duration_ms=5)
        with store._report() as conn:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("INSERT INTO usage (ts) VALUES (1)")
            seen_open = conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
            store.record(status=200, duration_ms=7)         # lands while the report is open
            seen_mid = conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
        assert (seen_open, seen_mid) == (1, 1)
        assert store.summary(None)["requests"] == 2
        # the report lock is released even when the body raises
        with pytest.raises(ValueError), store._report() as conn:
            conn.execute("SELECT 1")
            raise ValueError("boom")
        assert store._read_lock.acquire(timeout=1)
        store._read_lock.release()
    finally:
        store.close()


@pytest.mark.parametrize("n", [0, 1, 2, 3, 10, 100, 1000])
def test_f08_sql_percentiles_match_the_in_memory_convention(tmp_path, n):
    """The overview ranks durations in SQLite; the standalone helper ranks a
    list. Same nearest-rank formula, so the two never disagree on one ledger."""
    import random

    store = Store(str(tmp_path / f"pct{n}.db"))
    try:
        rng = random.Random(n)
        values = sorted(rng.uniform(0, 60_000) for _ in range(n))
        _seed_durations(store, values)
        want = _latency_percentiles(values)
        with store._report() as conn:
            got = store._latency(conn, "ts >= ? AND ts < ?", (0, time.time() + 1))
        assert got == want
        assert (got or {}).get("samples") == n
    finally:
        store.close()


def _seed_durations(store, values):
    now = time.time()
    with store._lock:
        store._conn.executemany(
            "INSERT INTO usage (ts, status, duration_ms) VALUES (?, 200, ?)",
            ((now - i * .001, v) for i, v in enumerate(values)))
        store._conn.commit()


# ---- F09: toggling a provider must require a restart ------------------------ #

@pytest.mark.parametrize("prefix", ["kilo", "opencode"])
def test_f09_enabling_a_provider_requires_a_restart(tmp_path, prefix):
    cfg, conf, app = _app(tmp_path)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        assert getattr(state, prefix) is None                              # off at startup
        r = client.put("/admin/dash/settings", headers=h, json={"values": {f"{prefix}.enabled": True}})
        assert r.status_code == 200, r.text
        assert r.json()["restart_required"] is True
        assert getattr(state, prefix) is None                              # not live until restart
        # unrelated live settings stay live
        live = client.put("/admin/dash/settings", headers=h,
                          json={"values": {"pool.strategy": "drain_first"}})
        assert live.json() == {"changed": ["pool.strategy"], "restart_required": False}
        assert client.get("/admin/pool/state", headers=h).json()["strategy"] == "drain_first"
    # persisted, so the simulated restart builds the provider
    assert load_config(conf).model_dump()[prefix]["enabled"] is True
    cfg2 = load_config(conf)
    cfg2.update.enabled = False
    cfg2.pool.balance_poll_seconds = 0
    app2 = create_app(cfg2)
    with TestClient(app2):
        assert getattr(app2.state.app_state, prefix) is not None


def test_f09_disabling_a_running_provider_applies_without_a_restart(tmp_path):
    """The routes gate on the provider's own `serving`, so switching it off
    stops new requests at once; only switching it on builds anything."""
    cfg, conf, app = _app(tmp_path, "server:\n  host: 127.0.0.1\nkilo:\n  enabled: true\n")
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        assert state.kilo is not None and state.kilo.serving
        r = client.put("/admin/dash/settings", headers=h, json={"values": {"kilo.enabled": False}})
        assert r.status_code == 200, r.text
        assert r.json()["restart_required"] is False          # off is live now
        assert state.kilo is not None and not state.kilo.serving
        # other kilo.* rows still apply live
        other = client.put("/admin/dash/settings", headers=h, json={"values": {"kilo.exit_spent_s": 900}})
        assert other.json()["restart_required"] is False
        assert state.cfg.kilo.exit_spent_s == 900 and state.kilo.cfg is state.cfg.kilo
        # the status tells the same story: not serving, nothing owed
        st = client.get("/admin/dash/kilo", headers=h).json()
        assert st["enabled"] is False and st["restart_pending"] is False
    assert load_config(conf).kilo.enabled is False
    cfg2 = load_config(conf)
    cfg2.update.enabled = False
    cfg2.pool.balance_poll_seconds = 0
    app2 = create_app(cfg2)
    with TestClient(app2):
        assert app2.state.app_state.kilo is None               # and not built after restart


# ---- F05 / F06: the streaming contract, and the error event's content ------- #

# ---- F05: the Responses stream is live ---------------------------------------- #

def _frames(*deltas, finish="stop", base=None):
    """A Chat SSE body from explicit deltas, each its own frame."""
    base = base or {"id": "chatcmpl_x", "object": "chat.completion.chunk", "created": 1, "model": "GLM-5.4"}
    out = "".join("data: " + json.dumps({**base, "choices": [{"index": 0, "delta": d, "finish_reason": None}]}) + "\n\n"
                  for d in deltas)
    out += "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}) + "\n\n"
    return out.encode()


class _TwoPartService(_FakeService):
    """Streams the first half of an answer, then holds the second half back
    until the test has read the first text event off the wire, then releases
    it. The wait is bounded, so a release that never comes fails instead of
    hanging. Records when the upstream handle is closed."""

    def __init__(self, part1, part2):
        super().__init__("")
        self.part1, self.part2 = part1, part2
        self.loop = None
        self.release = None                          # asyncio.Event, made on the server loop
        self.opened = threading.Event()
        self.closed = threading.Event()

    async def stream_from(self, handle, **kw):
        # Waiting is async, like a real upstream: the event loop stays free to
        # deliver the client's disconnect while the second half is withheld.
        import asyncio
        if self.release is None:
            self.loop = asyncio.get_running_loop()
            self.release = asyncio.Event()
        frame = lambda d, fin=None: ("data: " + json.dumps({
            "id": "chatcmpl_x", "object": "chat.completion.chunk", "created": 1, "model": "GLM-5.4",
            "choices": [{"index": 0, "delta": d, "finish_reason": fin}]}) + "\n\n").encode()
        yield frame({"role": "assistant", "content": self.part1})
        self.opened.set()
        try:
            await asyncio.wait_for(self.release.wait(), 10)   # bounded: a regression fails, not hangs
        finally:
            self.opened.set()
        yield frame({"content": self.part2})
        yield frame({}, "stop")

    async def _close(self, handle):
        self.closed.set()

    def set_release(self):
        self.loop.call_soon_threadsafe(self.release.set)


def _frames(*deltas, finish="stop", base=None):
    """A Chat SSE body from explicit deltas, each its own frame."""
    base = base or {"id": "chatcmpl_x", "object": "chat.completion.chunk", "created": 1, "model": "GLM-5.4"}
    out = "".join("data: " + json.dumps({**base, "choices": [{"index": 0, "delta": d, "finish_reason": None}]}) + "\n\n"
                  for d in deltas)
    out += "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}) + "\n\n"
    return out.encode()


def _live(model="GLM-5.4", resp_id="resp_x"):
    from zcode_gateway.api_responses import LiveResponsesStream
    return LiveResponsesStream(model, resp_id)


def _names(frames):
    return [f.split(b"event: ")[1].split(b"\n")[0].decode() for f in frames]


def _data(frame):
    return json.loads(frame.split(b"data: ", 1)[1])


def test_f05_text_arrives_before_the_stream_is_complete():
    """The first text event must be observable while the upstream is still
    holding back the rest of the answer (F05's acceptance criterion)."""
    live = _live(resp_id="resp_t")
    live.feed(_frames({"role": "assistant", "content": "The answer "}))
    seen = list(live.events())
    assert _names(seen)[:2] == ["response.created", "response.in_progress"]
    assert "response.output_text.delta" in _names(seen), "no text event before the stream finished"
    assert next(_data(e)["delta"] for e in seen if b"output_text.delta" in e) == "The answer "
    # no terminal event yet: the stream is not over
    assert not any(n in ("response.completed", "response.failed", "response.incomplete") for n in _names(seen))
    # the second half lands, and the stream ends in one terminal event
    live.feed(_frames({"content": "is here."}))
    rest = list(live.events()) + list(live.finish())
    assert _names(rest)[-1] == "response.completed"
    final = _data(rest[-1])["response"]
    assert final["status"] == "completed"
    text = "".join(_data(e)["delta"] for e in seen + rest if b"output_text.delta" in e)
    assert text == "The answer is here." == final["output"][0]["content"][0]["text"]


@pytest.mark.parametrize("stream_body, status", [
    (_frames({"content": "cut"}, finish="length"), "incomplete"),
    (_frames({"content": "ok"}), "completed"),
])
def test_f05_live_matches_the_buffered_formatter(stream_body, status):
    """Same Chat stream, two paths: the live emitter's event sequence and its
    final response object must equal the buffered formatter's."""
    text = stream_body.decode()
    buffered = list(ar.completion_to_responses(ar.aggregate_openai_stream(text, "GLM-5.4", "chatcmpl_a"),
                                               "GLM-5.4", "resp_x"))
    live = _live()
    live.feed(stream_body)
    live_frames = list(live.events()) + list(live.finish())
    assert _names(live_frames) == _names(buffered), "event sequences differ"
    final_live, final_buf = _data(live_frames[-1])["response"], _data(buffered[-1])["response"]
    assert final_live["status"] == final_buf["status"] == status
    assert final_live["output"][0]["content"] == final_buf["output"][0]["content"]
    # the live stream names items in its deltas; the terminal object agrees
    added = [_data(f) for f in live_frames if b"output_item.added" in f]
    assert added and all(a["item"]["id"] == final_live["output"][i]["id"] for i, a in enumerate(added))


def test_f05_tool_calls_stream_live_and_end_completed():
    """A tool call is indexed when its first fragment arrives; its argument
    deltas stream; the terminal object carries the same call id."""
    live = _live(resp_id="resp_t")
    live.feed(_frames({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                        "function": {"name": "get_weather", "arguments": ""}}]}))
    live.feed(_frames({"tool_calls": [{"index": 0, "function": {"arguments": "{\"city\":"}}]}))
    live.feed(_frames({"tool_calls": [{"index": 0, "function": {"arguments": "\"Paris\"}"}}]}))
    live.feed(_frames({}, finish="tool_calls"))
    frames = list(live.events()) + list(live.finish())
    names = _names(frames)
    assert names[0] == "response.created" and names[-1] == "response.completed"
    added = [_data(f) for f in frames if b"output_item.added" in f]
    assert [a["item"]["type"] for a in added] == ["function_call"]
    assert added[0]["output_index"] == 0, "a tool-first answer puts the call at index 0"
    arg_deltas = "".join(_data(f)["delta"] for f in frames if b"function_call_arguments.delta" in f)
    assert arg_deltas == '{"city":"Paris"}'
    final = _data(frames[-1])["response"]
    assert final["output"][0]["call_id"] == "call_1" and final["output"][0]["arguments"] == arg_deltas


def test_f05_partial_text_then_error_is_failed_with_the_code_kept():
    live = _live(resp_id="resp_e")
    live.feed(_frames({"content": "partial"}))
    live.feed(b'data: {"error": {"code": "overloaded", "message": "upstream cut the stream"}}\n\n')
    frames = list(live.events()) + list(live.finish(stream_err={"code": "overloaded", "message": "upstream cut the stream"}))
    names = _names(frames)
    assert names[-1] == "response.failed" and "response.completed" not in names
    failed = _data(frames[-1])["response"]
    assert failed["status"] == "failed" and failed["error"]["code"] == "overloaded"
    assert failed["output"][0]["content"][0]["text"] == "partial"


def test_f05_route_streams_live_over_a_real_socket_and_closes_the_upstream(tmp_path):
    """F05's acceptance test, end to end: a two-part stream whose second part
    is withheld until the test has read the first text event off the wire.
    Read over a real socket (TestClient buffers a StreamingResponse until it
    ends, which is exactly the behaviour F05 removed); bounded by timeouts so
    a regression fails instead of hanging. A client that hangs up must close
    the upstream handle."""
    import http.client
    import socket
    import uvicorn

    cfg, _, app = _app(tmp_path, "server:\n  host: 127.0.0.1\n  port: 0\n")
    svc = _TwoPartService("first ", "second")
    app.state.app_state = None                      # created by the lifespan; set after startup
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    cfg.server.port = port
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):                            # wait for the listener
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    try:
        _serving(app, svc)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        body = json.dumps({"model": "GLM-5.4", "input": "x", "stream": True})
        conn.request("POST", "/v1/responses", body=body,
                     headers={"Authorization": f"Bearer {cfg.server.admin_key}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 200 and resp.getheader("content-type", "").startswith("text/event-stream")

        def read_until_text():
            """Read frames off the socket until a text delta is seen. Returns
            the frames read; the response is NOT finished when this returns."""
            buf, frames = b"", []
            while True:
                chunk = resp.read1(4096)             # returns as soon as anything is available
                assert chunk, "the stream ended before any text arrived"
                buf += chunk
                while b"\n\n" in buf:
                    frame, buf = buf.split(b"\n\n", 1)
                    if frame.strip():
                        frames.append(frame)
                        if b"response.output_text.delta" in frame:
                            return frames
        frames = read_until_text()
        # a frame may arrive glued to the tail of the previous one; take the
        # event name from wherever "event: " starts in it
        names = [(f[f.index(b"event: ") + 7:].split(b"\n")[0].decode() if b"event: " in f else "?") for f in frames]
        assert names[-1] == "response.output_text.delta" and "first " in frames[-1].decode(), frames
        assert not any(n.startswith(("response.completed", "response.failed", "response.incomplete")) for n in names), \
            "a terminal event arrived while the second half was still withheld"
        assert not svc.release.is_set(), "the test must observe the text before releasing the rest"
        # the client hangs up mid-stream: the upstream handle must be closed
        conn.close()
        assert svc.closed.wait(5), "upstream handle not closed after the client left"
    finally:
        svc.set_release()
        server.should_exit = True
        thread.join(5)




def test_f06_early_error_emits_one_error_event_and_no_completion(tmp_path):
    cfg, _, app = _app(tmp_path)
    text = 'data: {"error": {"code": "stream_initialization_failed", "message": "no plan"}}\n\ndata: [DONE]\n\n'
    with TestClient(app) as client:
        _serving(app, _FakeService(text))
        r = _post(client, cfg, {"model": "GLM-5.4", "input": "x", "stream": True})
    assert r.status_code == 200
    events = _events(r.text)
    assert [e for e, _ in events] == ["error"]
    assert events[0][1] == {"type": "error", "code": "stream_initialization_failed",
                            "message": "no plan", "param": None, "sequence_number": 0}


def test_broken_opencode_does_not_stop_startup(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "zcode_gateway.opencode", None)   # import raises
    cfg, _, app = _app(tmp_path)
    cfg.opencode.enabled = True
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert app.state.app_state.opencode is None


def test_claim_all_spent_queues_only_exhausted_and_dead(tmp_path, monkeypatch):
    queued = {}
    manager = types.SimpleNamespace(
        start_claim_all=lambda mode, emails: queued.update(mode=mode, emails=emails) or {"started": True})
    monkeypatch.setattr("zcode_gateway.api_dash._generator", lambda request: manager)
    cfg, _, app = _app(tmp_path, "server:\n  host: 127.0.0.1\n  admin_key: test-admin-key\n")
    with TestClient(app) as client:
        pool = app.state.app_state.pool
        for state in AccountState:
            client.portal.call(pool.upsert, Account(state.value, email=state.value + "@x.test",
                                                    access_token="t", state=state))
        r = client.post("/admin/claims/claim_all_spent", headers={"Authorization": "Bearer test-admin-key"},
                        json={"mode": "proxy"})
        assert r.json() == {"started": True, "queued": 2}
        assert queued == {"mode": "proxy", "emails": ["dead@x.test", "exhausted@x.test"]}


def test_archive_stamps_the_build_commit():
    """The placeholder and the export-subst rule only work as a pair."""
    root = Path(__file__).resolve().parent.parent
    assert '"$Format:%h$"' in (root / "zcode_gateway/_build.py").read_text(encoding="utf-8")
    assert "zcode_gateway/_build.py export-subst" in (root / ".gitattributes").read_text(encoding="utf-8")


# ---- body intake: parsed once, no pydantic re-validation --------------------- #

@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages", "/v1/responses"])
@pytest.mark.parametrize("raw, message", [
    (b"[1, 2]", "the request body must be a JSON object"),
    (b"not json", "the request body is not valid JSON"),
    (b"", "the request body is not valid JSON"),
])
def test_malformed_body_is_the_dialects_own_400(tmp_path, path, raw, message):
    # The routes read the body with request.json() (a Body(dict) parameter
    # re-validated an already-parsed dict at up to 38 ms per request). What
    # that loses is FastAPI's generic 422, which no SDK reads usefully; a
    # malformed body must instead be the caller's own error object.
    cfg, _, app = _app(tmp_path)
    with TestClient(app) as client:
        r = client.post(path, content=raw, headers={"Authorization": f"Bearer {cfg.server.admin_key}",
                                                     "Content-Type": "application/json"})
    assert r.status_code == 400, r.text
    error = r.json()["error"]
    assert error["type"] == "invalid_request_error" and error["message"] == message

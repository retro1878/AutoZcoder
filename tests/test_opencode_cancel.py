"""A caller that hangs up mid-answer must abort the upstream, not leave it
finishing for nobody. The whole OpenCode answer is read inside the Bun shim
before any byte reaches the client, so without this the allowance is spent on
an answer nobody reads.

These run the real shim (.mjs) against a local server that stalls. They skip
where Bun is not installed, so a skip is honest and never a silent pass."""
import asyncio
import json
import threading
import time

import pytest

from zcode_gateway.opencode_shim import ClientCancelled, Shim, bun_path

needs_bun = pytest.mark.skipif(bun_path() is None, reason="bun is not installed")


class _Stalled:
    """Accepts one POST, sends headers, then holds the body open until closed.
    Records whether the connection was closed from the client side."""

    def __init__(self):
        import socket
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.closed_by_client = threading.Event()
        self.got_request = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        c, _ = self.srv.accept()
        c.settimeout(10)
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += c.recv(4096)
            self.got_request.set()
            # headers only; the body is never completed
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                      b"Transfer-Encoding: chunked\r\n\r\n")
            c.sendall(b"5\r\nfirst\r\n")
            # block until the client goes away; recv returns b"" on a clean close
            while True:
                if not c.recv(1024):
                    self.closed_by_client.set()
                    return
        except OSError:
            self.closed_by_client.set()           # reset counts as closed too

    def url(self):
        return f"http://127.0.0.1:{self.port}/v1/chat/completions"


@pytest.mark.asyncio
@needs_bun
async def test_a_disconnected_caller_aborts_the_upstream_and_is_not_a_failure():
    stalled = _Stalled()
    shim = Shim(timeout_s=20)
    gone = asyncio.Event()

    async def cancelled():
        return gone.is_set()

    task = asyncio.ensure_future(shim.post(stalled.url(), {}, "{}", None, cancelled))
    try:
        await asyncio.to_thread(stalled.got_request.wait, 10)
        gone.set()                                  # the client hangs up
        with pytest.raises(ClientCancelled):
            await asyncio.wait_for(task, 10)
        # the upstream saw the connection close: its generation is stopped
        assert await asyncio.to_thread(stalled.closed_by_client.wait, 5), \
            "the upstream connection was left open after the caller left"
    finally:
        task.cancel()
        await shim.stop()
        stalled.srv.close()


@pytest.mark.asyncio
@needs_bun
async def test_an_aborted_request_does_not_poison_the_next_one():
    """The aborted request's reply line still arrives from the shim; it must be
    consumed with its own id and never read as the next request's answer."""
    import http.server

    class Slow(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            self.rfile.read(n)
            time.sleep(0.6)
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/x"
    shim = Shim(timeout_s=20)
    try:
        gone = asyncio.Event()

        async def cancelled():
            return gone.is_set()

        first = asyncio.ensure_future(shim.post(url, {}, "{}", None, cancelled))
        await asyncio.sleep(0.1)
        gone.set()
        with pytest.raises(ClientCancelled):
            await first
        # the shim is still usable and ids stay in step
        status, text, _ = await shim.post(url, {}, "{}", None)
        assert status == 200 and json.loads(text) == {"ok": True}
    finally:
        await shim.stop()
        srv.shutdown()


def test_the_route_records_client_cancel_and_does_not_spend_the_exit(tmp_path):
    """The route half of Build 1: a cancelled call writes one client_cancel row
    with status 499 and leaves the exit ready. Does not need Bun."""
    from fastapi.testclient import TestClient
    from zcode_gateway.api_openai import _opencode_chat
    from zcode_gateway.config import load_config
    from zcode_gateway.kilo import ExitPool
    from zcode_gateway.opencode import OpenCode
    from zcode_gateway.config import OpenCodeConfig
    from zcode_gateway.app import create_app
    import types

    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"exit_ip": "10.0.0.1", "port": 20001}]), encoding="utf-8")
    pool = ExitPool(manifest, tmp_path, ledger="opencode_exits.json")
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True), exits=pool, directory=str(tmp_path))
    oc._models = [{"id": "big-pickle"}]

    async def post(url, headers, body, port, cancelled=None):
        assert cancelled is not None
        raise ClientCancelled()

    oc.post = post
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
    with TestClient(app) as client:
        state = app.state.app_state
        state.opencode = oc
        class _Http:
            async def aclose(self):
                pass
        state.opencode_http = _Http()
        r = client.post("/v1/chat/completions",
                        json={"model": "opencode/big-pickle",
                              "messages": [{"role": "user", "content": "hi"}]},
                        headers={"Authorization": f"Bearer {cfg.server.admin_key}"})
    # nobody is left to read a body; the route answers 499 and returns quietly
    assert r.status_code == 499
    recent = oc.status()["recent"]
    # The request reached Bun and was aborted there: exactly one client_cancel
    # row. (A top-of-turn 499 fires only when the caller is really gone; for a
    # connected caller the awaited check is False and the request is sent.)
    assert len(recent) == 1
    assert recent[0]["kind"] == "client_cancel" and recent[0]["status"] == 499
    # a cancelled call is nobody's fault: the exit is neither held, spent nor downed
    assert oc._pending == [] and oc._refusals == {}          # refusals are keyed by address
    assert pool.counts()["spent"] == 0 and pool.next_free_in() == 0


@pytest.mark.asyncio
@needs_bun
async def test_without_a_poller_the_shim_behaves_as_before():
    import http.server

    class Fast(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(429)
            self.send_header("retry-after", "3600")
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fast)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    shim = Shim(timeout_s=20)
    try:
        status, text, retry = await shim.post(
            f"http://127.0.0.1:{srv.server_port}/x", {}, "{}", None)
        assert (status, text, retry) == (429, "{}", 3600)
    finally:
        await shim.stop()
        srv.shutdown()

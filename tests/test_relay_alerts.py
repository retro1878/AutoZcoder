from zcode_gateway.notify import NotificationCenter
from zcode_gateway.relay_manager import REPEAT_ALERT_N, RelayManager


def _mgr(tmp_path, n):
    mgr = RelayManager(data_dir=tmp_path)
    for i in range(n):
        mgr.add_relay(f"cf{i}", f"https://cf{i}.workers.dev", "cloudflare")
    mgr._notify = NotificationCenter()
    return mgr


def _bell(mgr):
    return [e["message"] for e in mgr._notify._events]


def test_one_failure_cools_the_relay_but_does_not_ring(tmp_path, caplog):
    mgr = _mgr(tmp_path, 3)
    mgr.mark_relay_failed("https://cf0.workers.dev", reason="ConnectError: refused")
    assert "https://cf0.workers.dev" in mgr._failed_keys()
    assert _bell(mgr) == []
    assert "ConnectError: refused" in caplog.text


def test_a_relay_that_keeps_failing_rings(tmp_path):
    mgr = _mgr(tmp_path, 3)
    for _ in range(REPEAT_ALERT_N):
        mgr.mark_relay_failed("https://cf0.workers.dev", reason="ReadError")
    assert _bell(mgr) == ["relay cf0.workers.dev failed 3+ times in 10 min"]


def test_every_relay_cooling_rings(tmp_path):
    mgr = _mgr(tmp_path, 2)
    mgr.mark_relay_failed("https://cf0.workers.dev")
    assert _bell(mgr) == []
    mgr.mark_relay_failed("https://cf1.workers.dev")
    assert _bell(mgr) == ["every relay is cooling down after failures"]

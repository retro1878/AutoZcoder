"""zc-xray exits: read from their manifest, checked before use, spent by exit IP."""
import json
from pathlib import Path

import pytest

from zcode_gateway.generator import GeneratorManager, VpnUnavailable
from zcode_gateway.local_exits import LocalExitPool


def _manifest(tmp_path: Path, rows) -> Path:
    path = tmp_path / "selected.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


ROWS = [{"port": 20001, "exit_ip": "1.1.1.1", "protocol": "vless", "latency_s": 0.5},
        {"port": 20002, "exit_ip": "2.2.2.2", "protocol": "vmess", "latency_s": 0.9}]


def test_unconfigured_or_missing_manifest_offers_nothing(tmp_path):
    assert LocalExitPool(None, tmp_path).ready() == []
    missing = LocalExitPool(tmp_path / "nope.json", tmp_path)
    assert not missing.configured() and missing.ready() == []
    assert "missing" in missing.unavailable()


def test_take_checks_the_exit_and_spends_it_by_exit_ip(tmp_path):
    pool = LocalExitPool(_manifest(tmp_path, ROWS), tmp_path, check=lambda port: True)
    first = pool.take(prefer_ip="2.2.2.2")
    assert first["exit_ip"] == "2.2.2.2"
    assert [e["exit_ip"] for e in pool.ready()] == ["1.1.1.1"]
    assert set(json.loads((tmp_path / "zc_xray_used.json").read_text())) == {"2.2.2.2"}

    # a refresh maps a fresh exit onto the same port: it is ready at once
    _manifest(tmp_path, [{"port": 20002, "exit_ip": "3.3.3.3", "protocol": "vless"}])
    assert [e["exit_ip"] for e in pool.ready()] == ["3.3.3.3"]


def test_an_exit_that_fails_its_check_is_skipped_not_spent(tmp_path):
    checked = []

    def check(port):
        checked.append(port)
        return port == 20002

    pool = LocalExitPool(_manifest(tmp_path, ROWS), tmp_path, check=check)
    assert pool.take(prefer_ip="1.1.1.1")["exit_ip"] == "2.2.2.2"
    assert checked == [20001, 20002]
    assert "1.1.1.1" not in pool.used()                 # failed, not spent
    assert pool.ready() == []                           # 1.1.1.1 sits out, 2.2.2.2 spent
    assert pool.take() is None
    assert "failed their check" in pool.unavailable()


def test_status_reports_each_exit(tmp_path):
    pool = LocalExitPool(_manifest(tmp_path, ROWS), tmp_path, check=lambda port: True)
    pool.mark_used("1.1.1.1")
    st = pool.status()
    assert st["configured"] and st["total"] == 2
    states = {e["exit_ip"]: e["state"] for e in st["exits"]}
    assert states["1.1.1.1"] == "used"
    assert states["2.2.2.2"] in ("ready", "not listening")   # nothing listens in a test


def test_signup_on_local_source_gets_a_checked_exit_never_the_pool(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    mgr = GeneratorManager(tmp_path, data_dir=data)
    mgr.pool_file.write_text("socks5://127.0.0.1:20001\nsocks5://8.8.8.8:1080\n", encoding="utf-8")
    mgr.local_exits = LocalExitPool(_manifest(tmp_path, ROWS[:1]), data, check=lambda port: True)
    mgr.ip_sources = ["local"]
    env = mgr._worker_env("w1")
    assert env["ZAI_PROXY"] == "socks5://127.0.0.1:20001" and env["ZAI_REQUIRE_PROXY"] == "1"
    assert env.get("ZAI_USE_POOL") != "1"                  # the proxy pool is not involved
    assert env["_GW_WORKER_ROUTE_LABEL"] == "zc-xray · 1.1.1.1"
    with pytest.raises(VpnUnavailable, match="already served a signup"):
        mgr._worker_env("w2")


def test_manual_refresh_writes_the_trigger_and_refuses_while_running(tmp_path, monkeypatch):
    import subprocess
    import sys
    import zcode_gateway.local_exits as le
    pool = LocalExitPool(_manifest(tmp_path, ROWS), tmp_path, refresh_unit="zc-xray-refresh.service")
    monkeypatch.setattr(sys, "platform", "linux")
    state = {"ActiveState": "inactive"}

    def show(cmd, **kw):
        assert cmd[:3] == ["systemctl", "show", "zc-xray-refresh.service"]
        body = (f"ActiveState={state['ActiveState']}\nResult=success\n"
                "ExecMainStartTimestamp=@1795900000\nExecMainExitTimestamp=@1795900300\n")
        return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr="")

    monkeypatch.setattr(le.subprocess, "run", show)
    assert pool.refresh_state() == {"running": False, "result": "success",
                                    "started_at": 1795900000.0, "finished_at": 1795900300.0}
    assert pool.request_refresh() == {"requested": True}
    assert (tmp_path / "zc-xray-refresh.request").is_file()
    state["ActiveState"] = "activating"
    assert "already running" in pool.request_refresh()["error"]


def test_refresh_is_unavailable_without_a_unit(tmp_path):
    pool = LocalExitPool(_manifest(tmp_path, ROWS), tmp_path)
    assert pool.refresh_state() is None and "not set up" in pool.request_refresh()["error"]


def test_refresh_log_is_read_from_beside_the_manifest(tmp_path):
    (tmp_path / "refresh.log").write_text(
        "2432 links\ndropping a vless config xray rejects: x\nkeeping 29\n", encoding="utf-8")
    pool = LocalExitPool(_manifest(tmp_path, ROWS), tmp_path)
    assert pool.refresh_log() == ["2432 links", "keeping 29"]

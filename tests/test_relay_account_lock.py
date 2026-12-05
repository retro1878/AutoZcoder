import json
from pathlib import Path

from zcode_gateway.relay_manager import RelayManager


def _exit(ip, port):
    return {"key": f"zcx:{ip}", "group": "zcx:all", "label": ip, "url": f"socks5://127.0.0.1:{port}"}


def test_each_account_keeps_its_own_exit(tmp_path: Path):
    exits = [_exit("1.1.1.1", 20001), _exit("2.2.2.2", 20002), _exit("3.3.3.3", 20003)]
    mgr = RelayManager(data_dir=tmp_path)
    mgr.set_vpn_resolver(lambda: list(exits))
    mgr.update_options(enabled=True, vpn_ids=["zcx:all"], strategy="per_account")
    st = mgr.get_settings()
    assert [e["key"] for e in st["vpn_exits"]] == ["zcx:all"]          # one chip, not 3
    assert len(st["relays"]) == 3

    a = mgr.pick_relay_for_model("GLM-5.4", sticky="acct-a")["url"]
    b = mgr.pick_relay_for_model("GLM-5.4", sticky="acct-b")["url"]
    c = mgr.pick_relay_for_model("GLM-5.4", sticky="acct-c")["url"]
    assert len({a, b, c}) == 3                                          # one account per IP
    for _ in range(5):
        assert mgr.pick_relay_for_model("GLM-5.4", sticky="acct-a")["url"] == a

    # a cooling exit stays the account's exit; a retry gets no second address
    mgr.mark_relay_failed(a, "test")
    assert mgr.pick_relay_for_model("GLM-5.4", sticky="acct-a")["url"] == a
    assert mgr.pick_relay_for_model("GLM-5.4", exclude=(a,), sticky="acct-a") is None

    # survives a restart; a port remap keeps the IP lock
    exits[:] = [_exit("1.1.1.1", 20101), _exit("2.2.2.2", 20102), _exit("3.3.3.3", 20103)]
    again = RelayManager(data_dir=tmp_path)
    again.set_vpn_resolver(lambda: list(exits))
    port = {"1.1.1.1": "20101", "2.2.2.2": "20102", "3.3.3.3": "20103"}
    old_ip = next(e for e in ["1.1.1.1", "2.2.2.2", "3.3.3.3"] if a.endswith(str(int(port[e]) - 100)))
    assert again.pick_relay_for_model("GLM-5.4", sticky="acct-a")["url"].endswith(port[old_ip])

    # an exit that left the pool moves its account to a new one
    exits[:] = [e for e in exits if not e["key"].endswith(old_ip)] + [_exit("4.4.4.4", 20104)]
    assert again.pick_relay_for_model("GLM-5.4", sticky="acct-a")["url"].endswith("20104")
    assert json.loads((tmp_path / "relay_locks.json").read_text())["acct-a"] == "vpn:zcx:4.4.4.4"

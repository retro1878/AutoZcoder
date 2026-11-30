"""3.0.0.10: country filter across IP sources, signup outcome log."""
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import proxy_pool  # noqa: E402
from zcode_gateway.generator import GeneratorManager, _vpn_country, normalize_countries  # noqa: E402
from zcode_gateway.local_exits import LocalExitPool  # noqa: E402


def _manager(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    mgr = GeneratorManager(tmp_path, data_dir=data)
    mgr.checker.extra_env = {"ZAI_ABUSEIPDB_KEY": "k", "ZAI_ABUSE_MAX": "2"}
    return mgr


def test_normalize_countries():
    assert normalize_countries(["de", "NL", "de", "ALL", "x", 5, "USA"]) == ["DE", "NL"]
    assert normalize_countries("DE") == []


def test_vpn_country_prefers_the_traced_location():
    inst = SimpleNamespace(location="nl", extra={"server": {"countryCode": "DE"}}, region="de-fra")
    assert _vpn_country("surfshark", inst) == "NL"
    inst.location = ""
    assert _vpn_country("surfshark", inst) == "DE"
    assert _vpn_country("psiphon", SimpleNamespace(location="", extra={}, region="JP")) == "JP"


def test_zc_xray_exits_outside_the_chosen_countries_are_not_offered(tmp_path, monkeypatch):
    mgr = _manager(tmp_path)
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20001, "exit_ip": "1.1.1.1"},
                                    {"port": 20002, "exit_ip": "2.2.2.2"}]))
    mgr.local_exits = LocalExitPool(manifest, mgr.data_dir, check=lambda port: True)
    monkeypatch.setattr(mgr, "_exit_countries", lambda ips: {"1.1.1.1": "JP", "2.2.2.2": "DE"})
    mgr.ip_sources, mgr.countries = ["local"], ["DE"]
    assert [e["region"] for e in mgr._source_exits("local")] == ["2.2.2.2"]
    assert mgr._worker_env("w1")["ZAI_PROXY"] == "socks5://127.0.0.1:20002"
    assert "1.1.1.1" not in mgr.local_exits.used()
    assert mgr.countries_by_source()["local"] == {"JP": 1}      # 2.2.2.2 is spent now
    mgr.countries = ["FR"]
    with pytest.raises(Exception):
        mgr._worker_env("w2")


def test_pool_worker_gets_every_chosen_country(tmp_path):
    mgr = _manager(tmp_path)
    mgr.pool_file.write_text("socks5://8.8.8.8:1080\n", encoding="utf-8")
    (mgr.data_dir / "ip_country.json").write_text('{"8.8.8.8": "NL"}', encoding="utf-8")
    mgr.ip_sources, mgr.proxy_types, mgr.countries = ["pool"], "all", ["NL", "DE"]
    assert mgr._worker_env("w1")["ZAI_PROXY_COUNTRY"] == "DE,NL"


def test_pool_pick_accepts_any_of_several_countries(tmp_path, monkeypatch):
    proxy_pool.set_output_dir(str(tmp_path))
    now = int(time.time())
    urls = ["socks5://1.1.1.1:1080", "socks5://2.2.2.2:1080", "socks5://3.3.3.3:1080"]
    pool = {u: {"url": u, "last_ok": now, "last_check": now, "last_result": "ok", "fails": 0} for u in urls}
    (tmp_path / "pool.json").write_text(json.dumps(pool))
    (tmp_path / "ip_country.json").write_text(json.dumps({"1.1.1.1": "JP", "2.2.2.2": "DE", "3.3.3.3": "NL"}))
    probed = []
    monkeypatch.setattr(proxy_pool, "probe_detailed", lambda p, t: probed.append(p) or (0.3, "ok"))
    monkeypatch.setattr(proxy_pool.geo, "lookup_many", lambda *a, **k: {})
    picked = proxy_pool.pick_verified(tries=5, country="DE,NL")
    assert picked in urls[1:] and "socks5://1.1.1.1:1080" not in probed


def _worker(env):
    return SimpleNamespace(env=env, stopped=False, email="a@b.c", start_plan=False, starter=False,
                           proxy="", route_label="")


def test_outcomes_are_recorded_per_created_account_and_summarised(tmp_path):
    mgr = _manager(tmp_path)
    w1 = _worker({"ZAI_USE_POOL": "1", "ZAI_REPUTATION": "1"})
    w1.proxy, w1.start_plan = "socks5://u:p@1.1.1.1:1080", True
    w2 = _worker({"ZAI_PROXY": "socks5://127.0.0.1:20001"})
    w2.route_label = "zc-xray · 2.2.2.2"
    w3 = _worker({"ZAI_PROXY": "0"})
    w3.email = None                                    # no account: not an exit outcome
    for w in (w1, w2, w3):
        mgr._record_outcome(w)
    rows = [json.loads(l) for l in (mgr.data_dir / "exit_outcomes.jsonl").read_text().splitlines()]
    assert [(r["source"], r["ip"], r["plan"], r["reputation_check"]) for r in rows] == [
        ("pool", "1.1.1.1", True, True), ("local", "2.2.2.2", False, False)]
    assert "a@b.c" not in (mgr.data_dir / "exit_outcomes.jsonl").read_text()

    (mgr.data_dir / "abuse_scores.json").write_text(json.dumps({"1.1.1.1": {
        "reports": 0, "confidence": 0, "usage": "Fixed Line ISP", "country": "DE", "at": time.time()}}))
    s = mgr.outcomes_summary()
    assert s["total"] == 2 and s["with_plan"] == 1
    by = {g: {r["key"]: (r["signups"], r["plans"]) for r in rows} for g, rows in s["groups"].items()}
    assert by["source"] == {"pool": (1, 1), "local": (1, 0)}
    assert by["usage"] == {"Fixed Line ISP": (1, 1), "not scored": (1, 0)}
    assert by["country"]["DE"] == (1, 1)


def test_subscription_masks_tell_alike_urls_apart(tmp_path):
    from zcode_gateway import local_subs
    subs = local_subs.Subscriptions(tmp_path, fetch=lambda url: "vless://a@h:1\n")
    subs.add("https://raw.example/a/list.txt")
    subs.add("https://raw.example/b/list.txt")
    masks = [s["url"] for s in subs.list()]
    assert len(set(masks)) == 2 and all(m.startswith("https://raw.example/….txt #") for m in masks)


def test_auto_profile_validates_countries():
    from zcode_gateway.auto_generate import validate_config
    assert validate_config({"countries": ["de", "nl"]})["countries"] == ["DE", "NL"]
    for bad in (["DEU"], "DE", [1]):
        with pytest.raises(ValueError, match="countries"):
            validate_config({"countries": bad})

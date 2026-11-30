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


# ---- review fixes (3.0.0.12) ------------------------------------------------

def _ready_manager(tmp_path, monkeypatch):
    mgr = GeneratorManager(tmp_path)
    mgr.env_setup.check = lambda: {"all_ok": True}
    mgr.mail_cfg = {"domains": ["example.test"], "active": "example.test", "inbox_url": "https://w.invalid/i",
                    "inbox_secret": "x", "inbox_ok": True, "routing_done": ["example.test"]}
    mgr._verify_inbox = lambda *a, **kw: {"ok": True}
    mgr.auto_ai_ready = lambda: True
    monkeypatch.setattr("zcode_gateway.generator.sys.platform", "win32")
    return mgr


def test_auto_run_uses_its_own_countries_not_manual_signups(tmp_path, monkeypatch):
    mgr = _ready_manager(tmp_path, monkeypatch)
    mgr.country, mgr.countries = "DE", ["DE"]                    # Manual signup's choice
    mgr._auto_preflight({**mgr.auto_generate.config(), "countries": []})
    snap = mgr._auto_runtime_snapshot
    assert snap._country_set() == set() and mgr._country_set() == {"DE"}
    mgr._auto_preflight({**mgr.auto_generate.config(), "countries": ["NL"]})
    assert mgr._auto_runtime_snapshot._country_set() == {"NL"}


def test_auto_run_with_the_check_but_no_key_is_refused_up_front(tmp_path, monkeypatch):
    mgr = _ready_manager(tmp_path, monkeypatch)
    mgr.checker.extra_env = {}
    with pytest.raises(ValueError, match="no key is saved"):
        mgr._auto_preflight({**mgr.auto_generate.config(), "reputation_check": True})


def test_picker_counts_never_touch_the_live_country_choice(tmp_path, monkeypatch):
    mgr = _manager(tmp_path)
    mgr.countries, mgr.country = ["DE", "NL"], "ALL"
    seen = []
    monkeypatch.setattr(mgr, "_exit_countries", lambda ips: seen.append(list(mgr.countries)) or {})
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20001, "exit_ip": "1.1.1.1"}]))
    mgr.local_exits = LocalExitPool(manifest, mgr.data_dir)
    mgr.countries_by_source()
    assert seen == [["DE", "NL"]] and mgr.countries == ["DE", "NL"]


def test_concurrent_takes_never_share_an_exit(tmp_path):
    import threading
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20000 + i, "exit_ip": f"10.0.0.{i}"} for i in range(1, 7)]))
    gate = threading.Barrier(4)

    def slow_check(port):
        time.sleep(0.05)
        return True

    pool = LocalExitPool(manifest, tmp_path, check=slow_check)
    got = []

    def worker():
        gate.wait()
        got.append(pool.take()["exit_ip"])

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 4 and len(set(got)) == 4
    assert set(pool.used()) == set(got)


def test_rejection_message_names_the_run_rules_not_only_abuseipdb(tmp_path):
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20001, "exit_ip": "1.1.1.1"}]))
    pool = LocalExitPool(manifest, tmp_path, check=lambda port: True)
    assert pool.take(accept=lambda ip: (False, "exit in JP")) is None
    assert "matched this run's rules" in pool.unavailable() and "exit in JP" in pool.unavailable()


# ---- deeper review (3.0.0.13) -----------------------------------------------

def test_a_batch_that_cannot_get_every_exit_starts_none_and_gives_exits_back(tmp_path, monkeypatch):
    from zcode_gateway.generator import VpnUnavailable
    mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_ensure_display", lambda **kw: None)
    monkeypatch.setattr(mgr, "_mail_ready", lambda cfg: True)
    mgr.captcha_strategy = "classic"
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20001, "exit_ip": "10.2.0.1"},
                                    {"port": 20002, "exit_ip": "10.2.0.2"}]))
    mgr.local_exits = LocalExitPool(manifest, mgr.data_dir, check=lambda port: True)
    mgr.ip_sources = ["local"]
    real = mgr._worker_env

    def env_for(name):
        assert not mgr._lock.locked()                 # exit checks happen outside the lock
        return real(name)

    monkeypatch.setattr(mgr, "_worker_env", env_for)
    started = []
    monkeypatch.setattr("zcode_gateway.generator.GenWorker.start", lambda self: started.append(self.name))
    r = mgr.start_workers(3)                          # only 2 exits for 3 browsers
    assert "error" in r and started == [] and not mgr.workers
    assert mgr.local_exits.used() == {}               # the 2 taken exits were given back

def test_scores_from_parallel_processes_are_merged_not_overwritten(tmp_path):
    proxy_pool.set_output_dir(str(tmp_path))
    (tmp_path / "abuse_scores.json").write_text("{}")

    def lookup_writing_behind_our_back(ip, key):
        # another worker process saves its own score while our lookup is in flight
        proxy_pool._merge_abuse_cache({"9.9.9.9": {"reports": 0, "at": time.time()}})
        return 1

    proxy_pool.reputation_ok("1.1.1.1", key="k", lookup=lookup_writing_behind_our_back,
                             rules=proxy_pool.reputation_rules(mode="reports", max_reports=2,
                                                               max_confidence=25, skip_datacenter=False))
    cache = json.loads((tmp_path / "abuse_scores.json").read_text())
    assert set(cache) == {"1.1.1.1", "9.9.9.9"}


def test_a_spent_quota_stops_the_pool_pick_at_once(tmp_path, monkeypatch):
    proxy_pool.set_output_dir(str(tmp_path))
    now = int(time.time())
    urls = [f"socks5://{i}.{i}.{i}.{i}:1080" for i in range(1, 6)]
    pool = {u: {"url": u, "last_ok": now, "last_check": now, "last_result": "ok", "fails": 0} for u in urls}
    (tmp_path / "pool.json").write_text(json.dumps(pool))
    monkeypatch.setenv("ZAI_REPUTATION", "1")
    monkeypatch.setenv("ZAI_ABUSEIPDB_KEY", "k")
    monkeypatch.setattr(proxy_pool, "probe_detailed", lambda p, t: (0.3, "ok"))
    asked = []

    def quota(ip, key):
        asked.append(ip)
        return "quota"

    monkeypatch.setattr(proxy_pool, "_abuse_lookup", quota)
    monkeypatch.setattr(proxy_pool.reputation_ok, "__defaults__",
                        (None, None, quota, None))
    assert proxy_pool.pick_verified(tries=5) is None
    assert len(asked) == 1


def test_a_refused_key_stops_a_zc_xray_pick_with_a_clear_reason(tmp_path, monkeypatch):
    from zcode_gateway.generator import VpnUnavailable
    mgr = _manager(tmp_path)
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20001 + i, "exit_ip": f"10.1.0.{i}"} for i in range(3)]))
    mgr.local_exits = LocalExitPool(manifest, mgr.data_dir, check=lambda port: True)
    asked = []

    class Pool:
        @staticmethod
        def reputation_ok(ip, key=None, rules=None):
            asked.append(ip)
            raise proxy_pool.ReputationUnavailable("AbuseIPDB refused the key")

    monkeypatch.setattr(mgr, "_proxy_pool", lambda: Pool)
    mgr.ip_sources, mgr.reputation_check = ["local"], True
    with pytest.raises(VpnUnavailable, match="refused the key"):
        mgr._worker_env("w1")
    assert len(asked) == 1 and mgr.local_exits.used() == {}


def test_a_pinned_proxy_is_checked_and_my_network_is_not_claimed_as_checked(tmp_path):
    from zcode_gateway.generator import VpnUnavailable
    mgr = _manager(tmp_path)
    (mgr.data_dir / "abuse_scores.json").write_text(json.dumps({"8.8.8.8": {"reports": 9, "at": time.time()}}))
    mgr.reputation_check, mgr.ip_sources, mgr.pin_proxy = True, ["pin"], "socks5://8.8.8.8:1080"
    with pytest.raises(VpnUnavailable, match="Pinned proxy"):
        mgr._worker_env("w1")
    mgr.ip_sources = ["direct"]
    assert "ZAI_REPUTATION" not in mgr._worker_env("w2")


def test_a_vpn_signup_without_an_address_still_records_its_country(tmp_path):
    mgr = _manager(tmp_path)
    w = SimpleNamespace(env={"ZAI_PROXY": "socks5://127.0.0.1:41001"}, stopped=False, email="a@b.c",
                        start_plan=True, starter=False, proxy="", route_label="Psiphon \u00b7 Germany (DE)",
                        route_country="DE")
    mgr._record_outcome(w)
    by = {r["key"]: r["signups"] for r in mgr.outcomes_summary()["groups"]["country"]}
    assert by == {"DE": 1}

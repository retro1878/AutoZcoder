"""AbuseIPDB reputation check over the proxy pool (proxy_pool.cmd_reputation)."""
import json
import sys
import time
from pathlib import Path

import pytest

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import proxy_pool  # noqa: E402


def _seed(tmp_path, urls):
    proxy_pool.set_output_dir(str(tmp_path))
    now = int(time.time())
    pool = {u: {"url": u, "last_ok": now, "last_check": now, "last_result": "ok", "fails": 0}
            for u in urls}
    (tmp_path / "pool.json").write_text(json.dumps(pool), encoding="utf-8")


def _bad_lines(tmp_path):
    f = tmp_path / "proxies_bad.txt"
    return f.read_text(encoding="utf-8").splitlines() if f.exists() else []


def test_reputation_removes_reported_keeps_unscored_and_leaves_local_exits(tmp_path):
    clean, dirty, quota = ("http://8.8.8.8:3128", "socks5://1.1.1.1:1080",
                           "socks5://9.9.9.9:1080")
    local = "socks5://127.0.0.1:20001"
    _seed(tmp_path, [clean, dirty, quota, local])
    answers = {"8.8.8.8": 2, "1.1.1.1": 3, "9.9.9.9": "quota"}
    asked = []

    def lookup(ip, key):
        asked.append(ip)
        return answers[ip]

    res = proxy_pool.cmd_reputation(key="k", max_reports=2, budget=100, lookup=lookup)
    assert res == {"scored": 2, "lookups": 3, "removed": 1, "unscored": 1, "kept": 3}
    assert "127.0.0.1" not in asked
    # only a real score blacklists: the quota-hit proxy stays usable
    assert [l.split("\t")[0] for l in _bad_lines(tmp_path)] == [dirty]
    assert set(proxy_pool.load_good()) == {clean, quota, local}

    # cached scores are reused: a second run looks up only the unscored one
    asked.clear()
    answers["9.9.9.9"] = 0
    res = proxy_pool.cmd_reputation(key="k", max_reports=2, budget=100, lookup=lookup)
    assert asked == ["9.9.9.9"] and res["unscored"] == 0 and res["removed"] == 0


def test_a_refused_key_stops_the_run_and_removes_nothing(tmp_path):
    _seed(tmp_path, ["http://8.8.8.8:3128", "socks5://1.1.1.1:1080"])
    asked = []

    def lookup(ip, key):
        asked.append(ip)
        return "auth"

    assert proxy_pool.cmd_reputation(key="k", lookup=lookup) == {"error": "auth", "lookups": 1}
    assert len(asked) == 1 and _bad_lines(tmp_path) == []


def test_scores_spent_before_a_crash_are_kept(tmp_path):
    _seed(tmp_path, ["http://8.8.8.8:3128", "socks5://1.1.1.1:1080"])

    def lookup(ip, key):
        if ip == "1.1.1.1":
            raise KeyboardInterrupt
        return 0

    try:
        proxy_pool.cmd_reputation(key="k", lookup=lookup)
    except KeyboardInterrupt:
        pass
    cache = json.loads((tmp_path / "abuse_scores.json").read_text(encoding="utf-8"))
    assert cache["8.8.8.8"]["reports"] == 0


def test_reputation_without_a_key_changes_nothing(tmp_path):
    _seed(tmp_path, ["http://8.8.8.8:3128"])
    res = proxy_pool.cmd_reputation(key="", lookup=lambda ip, key: 99)
    assert res == {"error": "no_key"}
    assert proxy_pool.load_good() == ["http://8.8.8.8:3128"]


# ---- dashboard endpoints -------------------------------------------------

import yaml  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from zcode_gateway.api_dash import _reputation_env  # noqa: E402
from zcode_gateway.app import create_app  # noqa: E402
from zcode_gateway.config import load_config  # noqa: E402

KEY = "a1b2c3d4" * 10


def _app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    conf = tmp_path / "prod.yml"
    conf.write_text("server:\n  port: 9997\n", encoding="utf-8")
    cfg = load_config(conf)
    cfg.update.enabled = False
    cfg.pool.balance_poll_seconds = 0
    cfg.accounts.source = "pool_file"
    cfg.accounts.pool_file = str(tmp_path / "empty.json")
    (tmp_path / "empty.json").write_text('{"accounts": []}', encoding="utf-8")
    cfg.store.sqlite_path = str(tmp_path / "g.db")
    cfg.logging.capture_dir = str(tmp_path / "logs")
    return cfg, conf, create_app(cfg)


def test_key_is_saved_to_config_and_never_returned(tmp_path, monkeypatch):
    cfg, conf, app = _app(tmp_path, monkeypatch)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as c:
        assert c.get("/admin/dash/reputation", headers=h).json() == {
            "key_set": False, "key_hint": "", "limit_mode": "reports", "max_confidence": 25, "skip_datacenter": False, "max_reports": 2, "after_scrape": False}
        r = c.put("/admin/dash/reputation", headers=h,
                  json={"abuseipdb_key": KEY, "max_reports": 3}).json()
        assert r == {"key_set": True, "key_hint": KEY[-4:], "limit_mode": "reports", "max_confidence": 25, "skip_datacenter": False, "max_reports": 3,
                     "after_scrape": False}
        assert KEY not in c.get("/admin/dash/reputation", headers=h).text
        assert KEY not in c.get("/admin/dash/settings", headers=h).text
        # blank keeps the saved key; other options still change
        c.put("/admin/dash/reputation", headers=h, json={"abuseipdb_key": "", "after_scrape": False})
        assert cfg.reputation.abuseipdb_key == KEY and cfg.reputation.after_scrape is False
        assert _reputation_env(cfg.reputation) == {
            "ZAI_ABUSEIPDB_KEY": KEY, "ZAI_ABUSE_MODE": "reports", "ZAI_ABUSE_MAX_CONFIDENCE": "25", "ZAI_ABUSE_SKIP_DATACENTER": "0", "ZAI_ABUSE_MAX": "3",
            "ZAI_REPUTATION_AFTER": "0"}
        for bad in ({"max_reports": -1}, {"max_reports": "2"}, {"after_scrape": "yes"},
                    {"abuseipdb_key": "not a key!"}, {"limit_mode": "both"}, {"max_confidence": 101},
                    {"skip_datacenter": 1}):
            assert c.put("/admin/dash/reputation", headers=h, json=bad).status_code == 400
        assert c.put("/admin/dash/reputation", headers=h,
                     json={"clear_key": True}).json()["key_set"] is False
    saved = yaml.safe_load(conf.read_text(encoding="utf-8"))
    assert saved["server"]["port"] == 9997          # the rest of config.yaml survives
    assert saved["reputation"] == {"abuseipdb_key": "", "limit_mode": "reports", "max_reports": 3,
                                   "max_confidence": 25, "skip_datacenter": False, "after_scrape": False}


def test_pool_scope_keeps_local_tunnels_and_scraped_proxies_apart():
    urls = ["socks5://127.0.0.1:20001", "socks5://user:pw@localhost:20002",
            "http://8.8.8.8:3128", "socks5://1.1.1.1:1080"]
    assert proxy_pool.filter_scope(urls, "local") == urls[:2]
    assert proxy_pool.filter_scope(urls, "external") == urls[2:]
    assert proxy_pool.filter_scope(urls, "") == urls


def test_reputation_settings_reach_the_proxy_checker(tmp_path, monkeypatch):
    from types import SimpleNamespace
    cfg, _, app = _app(tmp_path, monkeypatch)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    checker = SimpleNamespace(extra_env={})
    with TestClient(app) as c:
        app.state.app_state.generator = SimpleNamespace(checker=checker)
        c.put("/admin/dash/reputation", headers=h, json={"abuseipdb_key": KEY})
    assert checker.extra_env == {"ZAI_ABUSEIPDB_KEY": KEY, "ZAI_ABUSE_MODE": "reports", "ZAI_ABUSE_MAX_CONFIDENCE": "25", "ZAI_ABUSE_SKIP_DATACENTER": "0", "ZAI_ABUSE_MAX": "2",
                                 "ZAI_REPUTATION_AFTER": "0"}


def test_country_filter_applies_to_scraped_proxies(tmp_path):
    from zcode_gateway.generator import GeneratorManager
    data = tmp_path / "data"
    data.mkdir()
    mgr = GeneratorManager(tmp_path, data_dir=data)
    mgr.pool_file.write_text("\n".join([
        "socks5://8.8.8.8:1080", "socks5://1.1.1.1:1080", "http://4.4.4.4:80"]) + "\n",
        encoding="utf-8")
    (data / "ip_country.json").write_text('{"8.8.8.8": "US", "1.1.1.1": "DE"}', encoding="utf-8")
    mgr.country = "US"
    assert mgr._types_counts("external")["all"] == 1       # only the US one


def test_ipv6_loopback_counts_as_local():
    from zcode_gateway.generator import _is_local_proxy
    for url in ("socks5://[::1]:20001", "socks5://u:p@127.0.0.1:20002", "http://localhost:1"):
        assert proxy_pool.is_local_proxy(url) and _is_local_proxy(url), url
    for url in ("socks5://[2001:db8::1]:1080", "http://8.8.8.8:80", "garbage"):
        assert not proxy_pool.is_local_proxy(url) and not _is_local_proxy(url), url


def test_an_address_that_failed_is_not_looked_up_again_in_the_same_run(tmp_path):
    _seed(tmp_path, ["http://8.8.8.8:3128", "socks5://8.8.8.8:1080", "socks4://8.8.8.8:4145"])
    asked = []

    def lookup(ip, key):
        asked.append(ip)
        return "error"

    res = proxy_pool.cmd_reputation(key="k", lookup=lookup)
    assert asked == ["8.8.8.8"] and res["unscored"] == 3 and res["removed"] == 0


def test_mail_off_list_tolerates_a_bom_and_non_ascii(tmp_path, monkeypatch):
    from tests.test_mail_multi_domain import _catch_all_mail_class
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mail_domains_off.txt").write_text(
        "\ufeffbad.com\n  # کامنت فارسی\nworse.org\n", encoding="utf-8")
    mail = _catch_all_mail_class({"ZAI_MAIL_DOMAINS": "bad.com,good.net,worse.org"})()
    assert {mail._pick_domain() for _ in range(50)} == {"good.net"}


def test_every_mailbox_name_carries_a_number():
    import re
    from tests.test_mail_multi_domain import _catch_all_mail_class
    mail = _catch_all_mail_class({})
    assert all(re.search(r"\d", mail._human_local()) for _ in range(500))


def test_an_empty_captcha_model_falls_back_to_the_default(monkeypatch):
    import importlib.util
    monkeypatch.setenv("ZAI_GATEWAY_AI_MODEL", "")
    monkeypatch.delenv("ZAI_CUSTOM_AI", raising=False)
    spec = importlib.util.spec_from_file_location("gen_config_under_test", GEN / "config.py")
    gen_config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen_config)
    assert gen_config.CONFIG["gateway_ai_model"] == "GLM-5.3-Flash"


def test_claim_picks_ask_for_scraped_proxies_only():
    from zcode_gateway.generator import _pick_scraped
    asked = []

    class New:
        def pick_verified(self, **kw):
            asked.append(kw)
            return "socks5://8.8.8.8:1080"

    class Old:                      # a generator folder from before `scope`
        def pick_verified(self, tries, socks):
            return "socks5://9.9.9.9:1080"

    assert _pick_scraped(New(), tries=3, socks=True) == "socks5://8.8.8.8:1080"
    assert asked == [{"scope": "external", "tries": 3, "socks": True}]
    assert _pick_scraped(Old(), tries=3, socks=True) == "socks5://9.9.9.9:1080"


# ---- per-run check at the point of use ------------------------------------

def test_reputation_ok_passes_only_a_real_score_within_the_limit(tmp_path):
    proxy_pool.set_output_dir(str(tmp_path))
    answers = {"1.1.1.1": 2, "2.2.2.2": 3, "3.3.3.3": "quota"}
    asked = []

    def lookup(ip, key):
        asked.append(ip)
        return answers[ip]

    assert proxy_pool.reputation_ok("1.1.1.1", key="k", max_reports=2, lookup=lookup)[0] is True
    assert proxy_pool.reputation_ok("2.2.2.2", key="k", max_reports=2, lookup=lookup) == (
        False, "3 AbuseIPDB reports (limit 2)")
    with pytest.raises(proxy_pool.ReputationUnavailable, match="quota"):
        proxy_pool.reputation_ok("3.3.3.3", key="k", max_reports=2, lookup=lookup)
    assert proxy_pool.reputation_ok("1.1.1.1", key="k", max_reports=2, lookup=lookup)[0] is True
    assert asked == ["1.1.1.1", "2.2.2.2", "3.3.3.3"]          # the second 1.1.1.1 came from the cache
    assert proxy_pool.reputation_ok("1.1.1.1", key="", lookup=lookup) == (False, "no AbuseIPDB key set")


def test_pool_pick_skips_reported_candidates_when_the_run_asks(tmp_path, monkeypatch):
    dirty, clean = "socks5://2.2.2.2:1080", "socks5://1.1.1.1:1080"
    _seed(tmp_path, [dirty, clean])
    monkeypatch.setenv("ZAI_REPUTATION", "1")
    monkeypatch.setenv("ZAI_ABUSEIPDB_KEY", "k")
    monkeypatch.setenv("ZAI_ABUSE_MAX", "2")
    (tmp_path / "abuse_scores.json").write_text(json.dumps({
        "2.2.2.2": {"reports": 9, "at": time.time()}, "1.1.1.1": {"reports": 0, "at": time.time()}}))
    probed = []
    monkeypatch.setattr(proxy_pool, "probe_detailed", lambda p, t: probed.append(p) or (0.3, "ok"))
    assert proxy_pool.pick_verified(tries=5) == clean
    # scored only after passing the connection test; the reported one is not handed out
    assert set(probed) <= {clean, dirty} and clean in probed
    assert dirty not in proxy_pool.load_used()


def _manager(tmp_path):
    from zcode_gateway.generator import GeneratorManager
    data = tmp_path / "data"
    data.mkdir()
    mgr = GeneratorManager(tmp_path, data_dir=data)
    mgr.checker.extra_env = {"ZAI_ABUSEIPDB_KEY": "k", "ZAI_ABUSE_MAX": "2"}
    return mgr


def test_run_with_the_check_passes_it_to_the_pool_worker(tmp_path):
    mgr = _manager(tmp_path)
    mgr.pool_file.write_text("socks5://8.8.8.8:1080\n", encoding="utf-8")
    mgr.ip_sources, mgr.proxy_types, mgr.reputation_check = ["pool"], "all", True
    env = mgr._worker_env("w1")
    assert env["ZAI_REPUTATION"] == "1" and env["ZAI_ABUSEIPDB_KEY"] == "k" and env["ZAI_ABUSE_MAX"] == "2"
    mgr.reputation_check = False
    assert "ZAI_REPUTATION" not in mgr._worker_env("w2")


def test_run_with_the_check_skips_a_reported_zc_xray_exit(tmp_path):
    from zcode_gateway.local_exits import LocalExitPool
    mgr = _manager(tmp_path)
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20001, "exit_ip": "2.2.2.2"},
                                     {"port": 20002, "exit_ip": "1.1.1.1"}]))
    mgr.local_exits = LocalExitPool(manifest, mgr.data_dir, check=lambda port: True)
    (mgr.data_dir / "abuse_scores.json").write_text(json.dumps({
        "2.2.2.2": {"reports": 9, "at": time.time()}, "1.1.1.1": {"reports": 1, "at": time.time()}}))
    mgr.ip_sources, mgr.reputation_check = ["local"], True
    assert mgr._worker_env("w1")["ZAI_PROXY"] == "socks5://127.0.0.1:20002"
    assert "2.2.2.2" not in mgr.local_exits.used()              # skipped, not spent


def test_run_with_the_check_traces_and_checks_vpn_exits(tmp_path, monkeypatch):
    import zcode_gateway.vpn as vpn
    from zcode_gateway.generator import VpnUnavailable
    mgr = _manager(tmp_path)
    (mgr.data_dir / "abuse_scores.json").write_text(json.dumps({
        "2.2.2.2": {"reports": 9, "at": time.time()}, "1.1.1.1": {"reports": 0, "at": time.time()}}))
    exits = {"DE": {"source": "psiphon", "region": "DE", "port": 41001, "label": "Psiphon DE"},
             "NL": {"source": "psiphon", "region": "NL", "port": 41002, "label": "Psiphon NL"}}
    ips = {41001: "2.2.2.2", 41002: "1.1.1.1"}
    monkeypatch.setattr(vpn, "trace_exit", lambda port, timeout=20.0: {"ip": ips[port], "loc": ""})
    monkeypatch.setattr(mgr, "_source_exits", lambda s: list(exits.values()) if s == "psiphon" else [])
    mgr.ip_sources = ["psiphon"]
    rep = mgr._reputation_gate()
    picked = mgr._vpn_exit_checked(exits["DE"], rep)
    assert picked["port"] == 41002 and picked["label"].endswith("1.1.1.1")
    mgr.ip_mode = "single"                                     # stay on one: never swap exits
    with pytest.raises(VpnUnavailable, match="9 AbuseIPDB reports"):
        mgr._vpn_exit_checked(exits["DE"], rep)


def test_auto_profile_validates_the_check(tmp_path):
    from zcode_gateway.auto_generate import validate_config
    assert validate_config({"reputation_check": True})["reputation_check"] is True
    with pytest.raises(ValueError, match="reputation_check"):
        validate_config({"reputation_check": "yes"})

"""AbuseIPDB reputation check over the proxy pool (proxy_pool.cmd_reputation)."""
import json
import sys
import time
from pathlib import Path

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


def test_reputation_removes_reported_and_unscored_and_leaves_local_exits(tmp_path):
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
    assert res == {"scored": 2, "lookups": 3, "removed": 2, "unscored": 1, "kept": 2}
    assert "127.0.0.1" not in asked
    usable = set(proxy_pool.load_good())
    assert usable == {clean, local}

    # cached scores are reused: a second run spends a lookup only on the unscored one
    asked.clear()
    answers["9.9.9.9"] = 0
    proxy_pool.cmd_reputation(key="k", max_reports=2, budget=100, lookup=lookup)
    assert asked == []          # the clean one is cached; the others are blacklisted now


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
            "key_set": False, "key_hint": "", "max_reports": 2, "after_scrape": True}
        r = c.put("/admin/dash/reputation", headers=h,
                  json={"abuseipdb_key": KEY, "max_reports": 3}).json()
        assert r == {"key_set": True, "key_hint": KEY[-4:], "max_reports": 3, "after_scrape": True}
        assert KEY not in c.get("/admin/dash/reputation", headers=h).text
        assert KEY not in c.get("/admin/dash/settings", headers=h).text
        # blank keeps the saved key; other options still change
        c.put("/admin/dash/reputation", headers=h, json={"abuseipdb_key": "", "after_scrape": False})
        assert cfg.reputation.abuseipdb_key == KEY and cfg.reputation.after_scrape is False
        assert _reputation_env(cfg.reputation) == {
            "ZAI_ABUSEIPDB_KEY": KEY, "ZAI_ABUSE_MAX": "3", "ZAI_REPUTATION_AFTER": "0"}
        for bad in ({"max_reports": -1}, {"max_reports": "2"}, {"after_scrape": "yes"},
                    {"abuseipdb_key": "not a key!"}):
            assert c.put("/admin/dash/reputation", headers=h, json=bad).status_code == 400
        assert c.put("/admin/dash/reputation", headers=h,
                     json={"clear_key": True}).json()["key_set"] is False
    saved = yaml.safe_load(conf.read_text(encoding="utf-8"))
    assert saved["server"]["port"] == 9997          # the rest of config.yaml survives
    assert saved["reputation"] == {"abuseipdb_key": "", "max_reports": 3, "after_scrape": False}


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
    assert checker.extra_env == {"ZAI_ABUSEIPDB_KEY": KEY, "ZAI_ABUSE_MAX": "2",
                                 "ZAI_REPUTATION_AFTER": "1"}

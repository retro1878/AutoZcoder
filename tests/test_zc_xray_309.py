"""3.0.0.9: reputation rules, countries for exits, zc-xray subscriptions."""
import base64
import json
import sys
import time
from pathlib import Path

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import proxy_pool  # noqa: E402
from zcode_gateway import local_subs  # noqa: E402

DC = "Data Center/Web Hosting/Transit"


def _facts(reports, confidence, usage="Fixed Line ISP", country="DE"):
    return {"reports": reports, "confidence": confidence, "usage": usage, "country": country,
            "isp": "x", "tor": False}


def test_rules_reports_or_confidence_and_optional_datacentre():
    by_reports = proxy_pool.reputation_rules(mode="reports", max_reports=2, max_confidence=25,
                                             skip_datacenter=False)
    by_conf = proxy_pool.reputation_rules(mode="confidence", max_reports=2, max_confidence=25,
                                          skip_datacenter=False)
    noisy = _facts(reports=5, confidence=10)          # many old reports, low confidence
    assert proxy_pool.judge(noisy, by_reports)[0] is False
    assert proxy_pool.judge(noisy, by_conf)[0] is True
    dc = _facts(0, 0, usage=DC)
    assert proxy_pool.judge(dc, by_reports)[0] is True
    assert proxy_pool.judge(dc, {**by_reports, "skip_datacenter": True}) == (False, "data-centre address")


def test_old_cache_entries_are_looked_up_again_only_when_the_rules_need_more(tmp_path):
    proxy_pool.set_output_dir(str(tmp_path))
    (tmp_path / "abuse_scores.json").write_text(json.dumps({"1.1.1.1": {"reports": 0, "at": time.time()}}))
    asked = []

    def lookup(ip, key):
        asked.append(ip)
        return _facts(0, 3)

    reports = proxy_pool.reputation_rules(mode="reports", max_reports=2, max_confidence=25, skip_datacenter=False)
    assert proxy_pool.reputation_ok("1.1.1.1", key="k", lookup=lookup, rules=reports)[0] and asked == []
    conf = {**reports, "mode": "confidence"}
    assert proxy_pool.reputation_ok("1.1.1.1", key="k", lookup=lookup, rules=conf)[0] and asked == ["1.1.1.1"]


def test_countries_come_from_caches_before_any_lookup(tmp_path):
    proxy_pool.set_output_dir(str(tmp_path))
    (tmp_path / "abuse_scores.json").write_text(json.dumps({"1.1.1.1": {**_facts(0, 0, country="NL"), "at": time.time()}}))
    (tmp_path / "ip_country.json").write_text(json.dumps({"2.2.2.2": "US"}))
    asked = []

    def geo(ips, budget_s):
        asked.extend(ips)
        return {"3.3.3.3": "TR"}

    got = proxy_pool.countries_for(["1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4"], lookup=geo)
    assert got == {"1.1.1.1": "NL", "2.2.2.2": "US", "3.3.3.3": "TR"}
    assert asked == ["3.3.3.3", "4.4.4.4"]                  # only the unknown ones
    assert json.loads((tmp_path / "ip_country.json").read_text())["3.3.3.3"] == "TR"


LINKS = "vless://a@h:1#x\nvmess://e30=\ntrojan://p@h:2\nhysteria2://p@h:3\n"


def test_add_saves_only_a_usable_subscription_and_masks_it(tmp_path):
    bodies = {"https://good.example/sub?token=SECRETabcd": base64.b64encode(LINKS.encode()).decode(),
              "https://empty.example/s": "hysteria2://p@h:3\n",
              "https://down.example/s": None}

    def fetch(url):
        if bodies[url] is None:
            raise ConnectionError("refused")
        return bodies[url]

    subs = local_subs.Subscriptions(tmp_path, fetch=fetch)
    ok = subs.add("https://good.example/sub?token=SECRETabcd")
    assert ok["ok"] and ok["subscription"]["usable"] == 3
    assert ok["subscription"]["url"].startswith("https://good.example/…abcd #")
    assert "SECRET" not in json.dumps(subs.list())
    bad = subs.add("https://empty.example/s")
    assert not bad["ok"] and "No usable links" in bad["error"] and "1 hysteria2" in bad["error"]
    assert "refused" in subs.add("https://down.example/s")["error"]
    assert not subs.add("ftp://x/y")["ok"]
    assert "already" in subs.add("https://good.example/sub?token=SECRETabcd")["error"]
    assert [s["url"][:26] for s in subs.list()] == ["https://good.example/…abcd"]   # only the good one saved

    bodies["https://good.example/sub?token=SECRETabcd"] = None             # it breaks later
    row = subs.recheck()[0]
    assert row["error"] and row["usable"] == 3                             # kept, marked failing
    assert subs.remove(row["id"]) and subs.list() == []


def test_an_unplaceable_address_is_not_looked_up_on_every_poll(tmp_path):
    proxy_pool.set_output_dir(str(tmp_path))
    proxy_pool._GEO_MISSES.clear()
    asked = []

    def geo(ips, budget_s):
        asked.extend(ips)
        return {}

    for _ in range(3):
        assert proxy_pool.countries_for(["9.9.9.9"], lookup=geo) == {}
    assert asked == ["9.9.9.9"]

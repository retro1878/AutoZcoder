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

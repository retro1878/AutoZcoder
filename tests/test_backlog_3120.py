"""3.1.2.0: Claim all over plan-holders, the pool auto-refill, the claim
history, and Kilo's own exit manifest."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

from zcode_gateway.generator import GeneratorManager, ProxyChecker
from zcode_gateway.kilo import ExitPool


# ---- #2: plan holders -------------------------------------------------------- #

def _ledger(tmp_path, rows):
    (tmp_path / "accounts.txt").write_text("".join(r + "\n" for r in rows), encoding="utf-8")


def _jwt(email):
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return "eyJhbGciOiJIUzI1NiJ." + payload + ".sig"


def test_plan_holders_are_the_granted_saved_signups(tmp_path):
    held = f"held@x.sbs:pw1:r1:{_jwt('held@x.sbs')}"
    fresh = f"fresh@x.sbs:pw2:r2:{_jwt('fresh@x.sbs')}"
    _ledger(tmp_path, [held, fresh])
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "startplan_claimed.txt").write_text(held + "\n", encoding="utf-8")
    m = GeneratorManager(tmp_path, data_dir=tmp_path)
    assert [a["email"] for a in m.unclaimed_accounts()] == ["fresh@x.sbs"]   # the gap: held never re-checked
    assert [a["email"] for a in m.plan_holders()] == ["held@x.sbs"]


def test_claim_all_includes_holders_only_when_asked(tmp_path, monkeypatch):
    held = f"held@x.sbs:pw1:r1:{_jwt('held@x.sbs')}"
    _ledger(tmp_path, [held])
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "startplan_claimed.txt").write_text(held + "\n", encoding="utf-8")
    m = GeneratorManager(tmp_path, data_dir=tmp_path)
    seen = []
    monkeypatch.setattr(m, "start_claim_start", lambda email, mode="direct", **k: seen.append(email) or {"error": "stop"})
    m.recheck_holders = False
    m.claim_all_pending("direct")
    assert seen == []                                       # nothing pending, nothing done (today)
    m.recheck_holders = True
    m.claim_all_pending("direct")
    assert seen == ["held@x.sbs"]                           # the holder is re-run for a campaign card


# ---- #4: claim history ------------------------------------------------------- #

def test_every_finished_claim_is_recorded_even_when_nothing_landed(tmp_path):
    m = GeneratorManager(tmp_path, data_dir=tmp_path)
    ok = SimpleNamespace(kind="start", mode="proxy", email="a@x.sbs", state="exited", finished=time.time(),
                         dry_run=False, lines=["verified proxy found — starting"],
                         result={"claimed": True, "plans": ["zcode-v3-start-plan-0817"], "granted": [], "error": ""})
    fail = SimpleNamespace(kind="start", mode="proxy", email="b@x.sbs", state="failed", finished=time.time(),
                           dry_run=False, lines=["no usable proxy in the pool (run a proxy scan first)"], result=None)
    m._log_claim(ok)
    m._log_claim(fail)
    rows = m.claim_history()
    assert [r["email"] for r in rows] == ["b@x.sbs", "a@x.sbs"]      # newest first
    assert rows[1]["landed"] is True and rows[1]["plans"] == ["zcode-v3-start-plan-0817"]
    assert rows[0]["landed"] is False and "no usable proxy" in rows[0]["error"]
    assert Path(m._claim_history_path()).name == "claim_history.jsonl"


def test_claim_done_writes_history_before_the_landed_gate(tmp_path, monkeypatch):
    m = GeneratorManager(tmp_path, data_dir=tmp_path)
    job = SimpleNamespace(kind="start", mode="direct", email="c@x.sbs", state="failed", finished=time.time(),
                          dry_run=False, lines=["x"], result=None)
    monkeypatch.setattr(m, "_claim_settle", lambda j: None, raising=False)
    m._claim_done(job)                                      # result None: the early-return path
    assert len(m.claim_history()) == 1


def test_claims_history_endpoint(tmp_path, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient
    from zcode_gateway.app import create_app
    from zcode_gateway.config import load_config
    monkeypatch.chdir(tmp_path)
    conf = tmp_path / "config.yaml"
    conf.write_text("server:\n  host: 127.0.0.1\n", encoding="utf-8")
    cfg = load_config(conf)
    cfg.update.enabled = False
    cfg.pool.balance_poll_seconds = 0
    cfg.accounts.source = "pool_file"
    cfg.accounts.pool_file = str(tmp_path / "empty.json")
    (tmp_path / "empty.json").write_text('{"accounts": []}', encoding="utf-8")
    cfg.store.sqlite_path = str(tmp_path / "g.db")
    app = create_app(cfg)
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        fake = SimpleNamespace(claim_history=lambda limit: [{"email": "z@x.sbs", "landed": False}][:limit])
        monkeypatch.setattr("zcode_gateway.api_dash._generator", lambda _: fake)
        r = client.get("/admin/dash/claims/history")
        assert r.status_code == 200 and r.json()["rows"][0]["email"] == "z@x.sbs"


# ---- #3: the auto-verify loop fetches ------------------------------------------ #

def test_auto_loop_fetches_every_n_ticks_and_only_when_idle(monkeypatch):
    c = ProxyChecker(Path("."), data_dir=Path("."))
    busy = {"v": False}
    c.on_busy = lambda: busy["v"]
    c.auto_fetch_every = 4
    assert [c._auto_action(t) for t in (1, 2, 3, 4, 5, 8)] == [
        "recheck", "recheck", "recheck", "all", "recheck", "all"]
    busy["v"] = True
    assert c._auto_action(4) == "recheck"                  # a signup is running: never fetch under it


def test_checker_reports_busy_from_the_manager(tmp_path):
    m = GeneratorManager(tmp_path, data_dir=tmp_path)
    assert m.checker.on_busy() is False
    m._claim_all_running = True
    assert m.checker.on_busy() is True


# ---- Kilo: own manifest --------------------------------------------------------- #

def test_kilo_pool_prefers_the_kilo_manifest_when_published(tmp_path):
    (tmp_path / "selected.json").write_text(json.dumps([{"port": 20001, "exit_ip": "1.1.1.1"}]), encoding="utf-8")
    pool = ExitPool(tmp_path / "selected.json", tmp_path)
    assert pool.counts()["total"] == 1 and pool.pick().port == 20001
    (tmp_path / "selected_kilo.json").write_text(json.dumps([
        {"port": 20001, "exit_ip": "1.1.1.1"}, {"port": 20630, "exit_ip": "9.9.9.9"}]), encoding="utf-8")
    pool._fetched_at = 0.0
    ips = {e.ip for e in [pool.pick(), pool.pick()]}
    assert ips == {"1.1.1.1", "9.9.9.9"}                  # the signup-burned exit is there for Kilo


def test_kilo_pool_falls_back_to_the_signup_manifest(tmp_path):
    (tmp_path / "selected.json").write_text(json.dumps([{"port": 20001, "exit_ip": "1.1.1.1"}]), encoding="utf-8")
    pool = ExitPool(tmp_path / "selected.json", tmp_path)     # no selected_kilo.json
    assert pool.counts()["total"] == 1 and pool.pick().ip == "1.1.1.1"

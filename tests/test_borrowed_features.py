"""Three features borrowed from Polygate: artifact pruning, a webhook that
carries bell events off the box, and a gateway-wide Direct-off switch."""
import time
from pathlib import Path
from types import SimpleNamespace

from zcode_gateway.config import Config
from zcode_gateway.generator import GeneratorManager
from zcode_gateway.notify import NotificationCenter


# ---- pruning --------------------------------------------------------------- #

def _touch(path: Path, age: int) -> None:
    path.write_text("x")
    stamp = time.time() - age
    import os
    os.utime(path, (stamp, stamp))


def test_prune_keeps_the_newest_files_and_never_touches_subfolders(tmp_path):
    logs = tmp_path / "logs" / "workers"
    shots = tmp_path / "screenshots"
    for folder in (logs, shots):
        folder.mkdir(parents=True)
        for i in range(205):
            _touch(folder / f"w{i:03d}.log", age=1000 - i)       # i=204 newest
    (logs / "keep-me-dir").mkdir()                              # not ours to judge
    GeneratorManager._prune_dir(logs, 200)
    GeneratorManager._prune_dir(shots, 200)
    left = sorted(p.name for p in logs.iterdir() if p.is_file())
    assert len(left) == 200 and left[0] == "w005.log" and left[-1] == "w204.log"
    assert (logs / "keep-me-dir").is_dir()
    assert sum(1 for p in shots.iterdir() if p.is_file()) == 200


def test_cleanup_layout_prunes_on_manager_start(tmp_path):
    (tmp_path / "logs" / "workers").mkdir(parents=True)
    (tmp_path / "screenshots").mkdir()
    for i in range(203):
        _touch(tmp_path / "screenshots" / f"s{i}.png", age=500 - i)
    GeneratorManager(tmp_path, data_dir=tmp_path)
    assert sum(1 for p in (tmp_path / "screenshots").iterdir()) == 200


# ---- webhook --------------------------------------------------------------- #

def _settings_app(tmp_path, monkeypatch):
    """A gateway whose config lives in a real file, so Settings can save."""
    import os
    from zcode_gateway.config import load_config
    from zcode_gateway.app import create_app
    if monkeypatch is not None:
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
    return cfg, conf, create_app(cfg)


def _center(posts):
    c = NotificationCenter(post=lambda url, payload: posts.append((url, payload)))
    c._test_posts = posts
    return c


def _delivered(c, n, timeout=3.0):
    """Delivery runs on a daemon thread: wait for the outbox to drain."""
    end = time.time() + timeout
    while time.time() < end:
        if len(c._test_posts) >= n and c._outbox.unfinished_tasks == 0:
            return True
        time.sleep(0.01)
    return False


def test_webhook_receives_new_events_at_or_above_the_min_level():
    posts = []
    c = _center(posts)
    c.configure_webhook("https://hook.example/t", "warning")
    c.emit("pool_empty", "no account can serve", "error")
    c.emit("zcode_release", "ZCode 4.3.0 is out", "info")        # below the bar
    c.emit("update", "checked", "info")
    assert _delivered(c, 1)
    assert [p[1]["level"] for p in posts] == ["error"]
    assert posts[0][0] == "https://hook.example/t"
    assert posts[0][1]["message"] == "no account can serve"
    assert posts[0][1]["source"] == "zcode-gateway"


def test_webhook_stays_quiet_for_a_repeat_inside_the_dedupe_window():
    posts = []
    c = _center(posts)
    c.configure_webhook("https://hook.example/t", "warning")
    c.emit("edge_block", "403 from the edge", "warning")
    c.emit("edge_block", "403 from the edge", "warning")          # same shape, same window
    assert _delivered(c, 1)
    assert len(posts) == 1
    assert c.list()[0]["count"] == 2                               # the bell still bumped it


def test_no_webhook_means_nothing_leaves_and_deliver_says_so():
    posts = []
    c = _center(posts)
    c.emit("pool_empty", "no account can serve", "error")
    assert posts == []
    assert c.deliver("Test", "x") is False


def test_a_failing_webhook_never_breaks_emit(monkeypatch):
    def boom(url, payload):
        raise OSError("connection refused")
    c = NotificationCenter(post=boom)
    c.configure_webhook("https://dead.example/", "info")
    assert c.emit("pool_empty", "still recorded", "error") > 0
    assert c.list()[0]["message"] == "still recorded"


def test_settings_save_configures_the_webhook_live_and_never_echoes_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    cfg, cfg_path, app = _settings_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        state = client.app.state.app_state
        posts = []
        state.notifications._post = lambda url, payload: posts.append(payload)
        state.notifications._test_posts = posts
        r = client.put("/admin/dash/settings", json={"values": {
            "notify.webhook_url": "https://hook.example/secret-token",
            "notify.min_level": "warning"}})
        assert r.status_code == 200, r.text
        assert r.json()["restart_required"] is False
        assert state.cfg.notify.webhook_url == "https://hook.example/secret-token"
        state.notifications.emit("pool_empty", "drained", "error")
        assert _delivered(state.notifications, 1)
        assert len(posts) == 1
        # the URL is a secret: the GET never returns it whole
        shown = client.get("/admin/dash/settings").json()
        assert shown["values"]["notify.webhook_url"] == ""
        assert shown["notify_hint"].endswith("secret-token")
        assert client.get("/admin/dash/server").json()["notify"] == {
            "configured": True, "hint": "…secret-token"}
        assert client.post("/admin/dash/notifications/test").status_code == 200
        assert _delivered(state.notifications, 2)
        assert posts[-1]["title"] == "Test notification"
        # a non-http URL is refused before it reaches config.yaml
        bad = client.put("/admin/dash/settings", json={"values": {"notify.webhook_url": "ftp://x"}})
        assert bad.status_code == 400
        # the stored file carries the secret only once, under notify:
        import yaml
        assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["notify"] == {
            "webhook_url": "https://hook.example/secret-token", "min_level": "warning"}


# ---- Direct-off ------------------------------------------------------------ #

def _mgr(tmp_path, allow_direct):
    m = GeneratorManager.__new__(GeneratorManager)
    m.allow_direct = allow_direct
    m.reputation_check = False
    m.__dict__.update(_closed=__import__("threading").Event())
    return m


def test_direct_off_removes_my_network_from_the_signup_sources(tmp_path):
    assert _mgr(tmp_path, True)._source_exits("direct") == [{"source": "direct", "label": "My network"}]
    assert _mgr(tmp_path, False)._source_exits("direct") == []


def test_direct_off_fails_a_claim_that_would_have_gone_direct(tmp_path, monkeypatch):
    import threading
    from zcode_gateway.generator import ClaimJob
    m = GeneratorManager(tmp_path, data_dir=tmp_path)
    m.allow_direct = False
    started = []
    monkeypatch.setattr(m, "_proxy_for_claim", lambda *a, **k: "")
    seq = [True]
    monkeypatch.setattr(m.checker, "alive", lambda: seq.pop(0) if seq else False)
    monkeypatch.setattr(ClaimJob, "start", lambda self: started.append(self.mode))
    res = m.start_claim_start("x@y.z", "proxy")                 # allow_direct_fallback defaults True
    job = m.claims[res["started"]]
    import tests.test_claim_route as tcr
    assert tcr._wait(lambda: job.state == "failed")
    assert started == []
    assert any("direct is switched off" in ln for ln in job.lines)
    # the offer check still reads: it claims nothing, so it may go direct
    started.clear()
    seq.append(True)
    res = m.start_claim_start("x@y.z", "proxy", dry_run=True)
    job = m.claims[res["started"]]
    assert tcr._wait(lambda: started) and started == ["direct"]


def test_settings_toggle_flips_the_live_manager(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    cfg, _, app = _settings_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        state = client.app.state.app_state
        state.generator = SimpleNamespace(allow_direct=True, shutdown=lambda: None)
        r = client.put("/admin/dash/settings", json={"values": {"server.allow_direct": "false"}})
        assert r.status_code == 200 and r.json()["restart_required"] is False
        assert state.cfg.server.allow_direct is False and state.generator.allow_direct is False

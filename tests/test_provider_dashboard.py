"""The dashboard's view of the two free providers: what the status API says
about saved-vs-running state, and that every setting the API accepts is
actually offered in the Settings page (an `opencode.*` row existed in the API
for a day before any UI exposed it: the exit source could not be chosen)."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zcode_gateway.app import create_app
from zcode_gateway.config import load_config
from zcode_gateway.kilo import Kilo, KiloConfig
from zcode_gateway.opencode import OpenCode
from zcode_gateway.opencode_exits import VpnExitAdapter
from zcode_gateway.config import OpenCodeConfig

DASH = Path(__file__).resolve().parents[1] / "zcode_gateway" / "dashboard" / "assets" / "js"


def _app(tmp_path, config="server:\n  host: 127.0.0.1\n"):
    conf = tmp_path / "config.yaml"
    conf.write_text(config, encoding="utf-8")
    cfg = load_config(conf)
    cfg.update.enabled = False
    cfg.pool.balance_poll_seconds = 0
    cfg.accounts.source = "pool_file"
    cfg.accounts.pool_file = str(tmp_path / "empty.json")
    (tmp_path / "empty.json").write_text('{"accounts": []}', encoding="utf-8")
    cfg.store.sqlite_path = str(tmp_path / "g.db")
    cfg.logging.capture_dir = str(tmp_path / "logs")
    return cfg, create_app(cfg)


@pytest.mark.parametrize("prefix", ["kilo", "opencode"])
def test_restart_pending_is_false_when_saved_and_running_agree(tmp_path, prefix):
    cfg, app = _app(tmp_path)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        r = client.get(f"/admin/dash/{prefix}", headers=h).json()
    assert r["enabled"] is False and r["restart_pending"] is False


@pytest.mark.parametrize("prefix", ["kilo", "opencode"])
def test_enabling_without_a_restart_is_pending_and_the_card_is_not_told_it_runs(tmp_path, prefix):
    """Saved on, not built: the payload must say so, and must not say enabled."""
    cfg, app = _app(tmp_path)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        setattr(state.cfg, prefix, getattr(state.cfg, prefix).model_copy(update={"enabled": True}))
        r = client.get(f"/admin/dash/{prefix}", headers=h).json()
    assert r["restart_pending"] is True
    assert r["enabled"] is False, "the provider is not running; saved is not the same as active"


def test_disabling_a_running_provider_applies_at_once_and_nothing_is_pending(tmp_path):
    cfg, app = _app(tmp_path, "server:\n  host: 127.0.0.1\nkilo:\n  enabled: true\n")
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        assert state.kilo is not None and state.kilo.serving
        r = client.put("/admin/dash/settings", headers=h, json={"values": {"kilo.enabled": False}})
        assert r.json()["restart_required"] is False
        st = client.get("/admin/dash/kilo", headers=h).json()
        assert st["enabled"] is False, "the routes will not serve it: say so"
        assert st["restart_pending"] is False                 # nothing is owed
        # turning it back on is the direction that owes a restart
        # turning it back on while the object still exists is live again too:
        # the restart is only owed when the object was never built
        back = client.put("/admin/dash/settings", headers=h, json={"values": {"kilo.enabled": True}})
        assert back.json()["restart_required"] is False
        assert state.kilo.serving and client.get("/admin/dash/kilo", headers=h).json()["enabled"] is True


def test_swapping_the_exit_source_is_pending_until_restart(tmp_path):
    cfg, app = _app(tmp_path, "server:\n  host: 127.0.0.1\nopencode:\n  enabled: true\n")
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        assert state.opencode.source == "zc_xray"
        assert client.get("/admin/dash/opencode", headers=h).json()["restart_pending"] is False
        state.cfg.opencode.exit_source = "psiphon"          # saved, adapter not rebuilt
        r = client.get("/admin/dash/opencode", headers=h).json()
        assert r["restart_pending"] is True and r["source"] == "zc_xray", "reports what runs"


def test_status_reports_the_saved_intent_apart_from_the_effect():
    """`rotate` is the effect (needs a ready exit); `rotate_exits` is the intent.
    The card needs both to tell 'off' from 'configured, none connected'."""
    # the real adapter pointed at a generator whose Psiphon pool is not up
    never_ready = VpnExitAdapter(lambda: None, "psiphon")
    oc = OpenCode(OpenCodeConfig(enabled=True, rotate_exits=True, exit_source="psiphon"),
                  exits=never_ready, directory="/srv/app")
    st = oc.status()
    assert st["rotate"] is False and st["rotate_exits"] is True
    assert st["source"] == "psiphon" and st["shape_fault"] is False and st["holds"] == 0
    assert never_ready.configured is False


# ---- the Settings page must expose every key the API accepts ------------------ #

def _api_keys():
    from zcode_gateway import api_dash
    return {k for k in api_dash._EDITABLE if k.startswith(("kilo.", "opencode."))}


def _ui_keys():
    text = (DASH / "views" / "settings.js").read_text(encoding="utf-8")
    return set(re.findall(r'\["((?:kilo|opencode)\.[a-z_]+)",\s*"', text))


def test_every_provider_setting_the_api_accepts_is_offered_in_the_ui():
    missing = _api_keys() - _ui_keys()
    assert not missing, f"settings the API takes but the page never shows: {sorted(missing)}"


def test_the_opencode_card_is_mounted_and_imports_resolve():
    proxy = (DASH / "views" / "proxy.js").read_text(encoding="utf-8")
    card = DASH / "views" / "proxy" / "opencode.js"
    assert 'from "./proxy/opencode.js"' in proxy and "opencode.node" in proxy
    assert card.is_file()
    text = card.read_text(encoding="utf-8")
    # the three states the badge must distinguish
    assert '"exits: off · direct, one address"' in text
    assert "none connected yet" in text
    assert "restart needed" in text
    assert "shape_fault" in text and "client_cancel" in text


def test_both_cards_show_the_restart_badge_and_stay_visible_while_pending():
    for name in ("kilo.js", "opencode.js"):
        text = (DASH / "views" / "proxy" / name).read_text(encoding="utf-8")
        assert "restart_needed" not in text and "restart needed" in text, name
        assert "!d?.restart_pending" in text, f"{name} hides a card that owes a restart"


# ---- the switch must switch: after "disable", nothing reaches the provider ---- #

class _Upstream:
    """Stands in for the provider's HTTP client and records every call."""
    def __init__(self):
        self.calls = []
    async def aclose(self):
        pass
    async def get(self, *a, **kw):
        self.calls.append(("GET", a[0] if a else None))
        import httpx
        return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", "http://x/models"))


def _serving_app(tmp_path, provider, enabled):
    cfg, app = _app(tmp_path, f"server:\n  host: 127.0.0.1\n{provider}:\n  enabled: {str(enabled).lower()}\n")
    return cfg, app


@pytest.mark.parametrize("provider,prefix", [("kilo", "kilo"), ("opencode", "opencode")])
def test_disabling_stops_routing_the_models_to_the_provider(tmp_path, provider, prefix):
    cfg, app = _serving_app(tmp_path, provider, True)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    model = f"{prefix}/some-model"
    with TestClient(app) as client:
        state = app.state.app_state
        obj = getattr(state, provider)
        assert obj is not None and obj.serving
        reached = []
        obj._record = lambda *a, **kw: reached.append(a)          # any provider-side activity
        # the ZCode path has no accounts, so a request that falls through answers 503
        client.put("/admin/dash/settings", headers=h, json={"values": {f"{provider}.enabled": False}})
        r = client.post("/v1/chat/completions", json={"model": model, "messages": [
            {"role": "user", "content": "hi"}]}, headers=h)
        assert not reached, f"a {prefix}/ request still reached the provider after it was switched off"
        # the request falls through to the ZCode path, which does not know the
        # prefix: that is the proof it was not served by the provider
        assert r.status_code == 400 and "unknown" in r.text.lower(), r.text
        # and the models list no longer advertises it
        ids = {m["id"] for m in client.get("/v1/models", headers=h).json()["data"]}
        assert not any(i.startswith(prefix + "/") for i in ids)


def test_switching_off_makes_no_outbound_calls(tmp_path):
    cfg, app = _serving_app(tmp_path, "opencode", True)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        up = _Upstream()
        state.opencode_http = up
        client.put("/admin/dash/settings", headers=h, json={"values": {"opencode.enabled": False}})
        client.get("/v1/models", headers=h)                 # would refresh the catalog if serving
        assert up.calls == [], "a switched-off provider still called its upstream"


def test_the_fallback_chain_skips_a_provider_that_was_switched_off(tmp_path):
    cfg, app = _serving_app(tmp_path, "kilo", True)
    h = {"Authorization": f"Bearer {cfg.server.admin_key}"}
    with TestClient(app) as client:
        state = app.state.app_state
        state.cfg.models.auto_free_fallback.enabled = True
        state.cfg.models.auto_free_fallback.chain = ["GLM-5.4", "kilo/kilo-auto/free"]
        from zcode_gateway.api_openai import _kilo_fallback
        import asyncio
        # the stub client answers the catalog with no models, so the path ends
        # at a 404 from Kilo itself and never touches the network
        up = _Upstream()
        state.kilo_http = up
        # while serving, the chain's tail is Kilo's: the fallback consults Kilo
        asyncio.run(_kilo_fallback(state, {"model": "GLM-5.4"}, "GLM-5.4"))
        assert len(up.calls) > 0, "while serving, the fallback should reach Kilo"
        up.calls.clear()
        client.put("/admin/dash/settings", headers=h, json={"values": {"kilo.enabled": False}})
        assert asyncio.run(_kilo_fallback(state, {"model": "GLM-5.4"}, "GLM-5.4")) is None
        assert up.calls == [], "the fallback still reached a provider that was switched off"

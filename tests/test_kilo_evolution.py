"""Kilo evolution (3.1.1.0): exit rotation, the fallback chain, the kilo/free
router alias, health/status, settings rows, and reasoning passthrough."""
import asyncio
import json
import time
from pathlib import Path

import pytest

from zcode_gateway.config import KiloConfig
from zcode_gateway.kilo import ExitPool, Kilo, ROUTER_ALIAS


# ---- ExitPool -------------------------------------------------------------- #

def _pool(tmp_path, exits):
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps(exits), encoding="utf-8")
    return ExitPool(manifest, tmp_path)


def test_exit_pool_picks_lru_and_never_a_spent_exit(tmp_path):
    exits = [{"port": 20001, "exit_ip": "1.1.1.1"}, {"port": 20002, "exit_ip": "2.2.2.2"}]
    pool = _pool(tmp_path, exits)
    picks = [pool.pick().ip for _ in range(2)]
    assert picks == ["1.1.1.1", "2.2.2.2"] or picks == ["2.2.2.2", "1.1.1.1"]  # lru order, both serve
    pool.note_spent("1.1.1.1")
    assert pool.pick().ip == ("2.2.2.2" if picks[0] == "1.1.1.1" else "1.1.1.1")
    assert pool.counts()["spent"] == 1


def test_exit_pool_never_writes_the_signup_burn_ledger(tmp_path):
    # the contract: zc-xray retires any IP in zc_xray_used.json; Kilo must not
    # put anything there. Its own state lives in kilo_exits.json.
    pool = _pool(tmp_path, [{"port": 20001, "exit_ip": "3.3.3.3"}])
    pool.pick(); pool.note_spent("3.3.3.3"); pool.note_down("3.3.3.3")
    assert not (tmp_path / "zc_xray_used.json").exists()
    st = json.loads((tmp_path / "kilo_exits.json").read_text())["3.3.3.3"]
    assert st["spent_until"] > time.time() and st["down_until"] > time.time()


def test_exit_pool_state_survives_restart_and_drops_stale_entries(tmp_path):
    pool = _pool(tmp_path, [{"port": 20001, "exit_ip": "4.4.4.4"}])
    pool.note_spent("4.4.4.4", pause_s=60)
    fresh = ExitPool(pool.manifest, tmp_path)                 # "restarted"
    assert fresh.counts()["spent"] == 1                       # the pause survived
    # once the pause has lifted, a manifest that drops the exit drops its state too
    fresh._exits["4.4.4.4"].spent_until = time.time() - 1
    fresh._load_manifest()
    manifest = tmp_path / "selected.json"
    manifest.write_text("[]", encoding="utf-8")
    fresh._fetched_at = 0.0
    fresh.pick()
    assert fresh.counts()["total"] == 0


def test_exit_pool_manifest_updates_take_effect(tmp_path):
    manifest = tmp_path / "selected.json"
    manifest.write_text(json.dumps([{"port": 20001, "exit_ip": "5.5.5.5"}]), encoding="utf-8")
    pool = ExitPool(manifest, tmp_path)
    assert pool.pick().port == 20001
    manifest.write_text(json.dumps([{"port": 20999, "exit_ip": "5.5.5.5"}]), encoding="utf-8")
    pool._fetched_at = 0.0                                    # the 2 s manifest cache expired
    assert pool.pick().port == 20999                          # zc-xray remapped the port


def test_all_exits_spent_reports_the_wait(tmp_path):
    pool = _pool(tmp_path, [{"port": 1, "exit_ip": "6.6.6.6"}])
    assert pool.next_free_in() == 0
    pool.note_spent("6.6.6.6", pause_s=120)
    assert 0 < pool.next_free_in() <= 120 and pool.pick() is None


# ---- kilo/free router alias ------------------------------------------------- #

def _kilo_with_models(cfg=None):
    k = Kilo(cfg or KiloConfig())
    k._models = [
        {"id": "nvidia/big", "context_window": 1000000, "max_output_tokens": 65536,
         "reasoning": True, "tools": True, "params": ["tools", "reasoning"]},
        {"id": "nvidia/small", "context_window": 32000, "max_output_tokens": 4096,
         "reasoning": False, "tools": False, "params": ["max_tokens"]},
    ]
    return k


def test_router_alias_resolves_by_need():
    k = _kilo_with_models()
    tools = {"messages": [{"role": "user", "content": "x"}], "tools": [{"type": "function"}]}
    plain = {"messages": [{"role": "user", "content": "x"}]}
    big = {"messages": [{"role": "user", "content": "x" * 200000}]}
    assert k.resolve("kilo/free", tools) == "nvidia/big"
    assert k.resolve("kilo/free", plain) == "nvidia/big"       # most context wins ties
    assert k.resolve("kilo/free", big) == "nvidia/big"         # small ctx cannot fit
    assert k.resolve("kilo/nvidia/small", plain) == "nvidia/small"  # explicit stays


def test_router_alias_skips_a_recently_limited_model():
    k = _kilo_with_models()
    k._models.append({"id": "a/third", "context_window": 500000, "max_output_tokens": 8192,
                      "reasoning": True, "tools": True, "params": ["tools"]})
    k._health[("direct", "nvidia/big")] = {"ok": 0, "fail": 5, "last_429": time.time(), "ms_total": 0, "n": 5}
    assert k.resolve("kilo/free", {"messages": [{"role": "user", "content": "x"}]}) == "a/third"


def test_prepare_strips_prefix_and_gates_effort():
    k = _kilo_with_models()
    model, body, _ = k.prepare("kilo/nvidia/big", {"model": "kilo/nvidia/big",
                                                    "messages": [{"role": "user", "content": "x"}],
                                                    "reasoning_effort": "high", "_affinity_scope": "s"})
    assert model == "nvidia/big" and "_affinity_scope" not in body
    assert body.get("reasoning_effort") == "high"              # the model takes reasoning
    k2 = _kilo_with_models()
    _, body2, _ = k2.prepare("kilo/nvidia/small", {"model": "kilo/nvidia/small",
                                                    "messages": [{"role": "user", "content": "x"}],
                                                    "reasoning_effort": "high"})
    assert "reasoning_effort" not in body2                     # the model does not


# ---- health / status --------------------------------------------------------- #

def test_status_and_reasoning_note():
    k = _kilo_with_models()
    k._record("nvidia/big", "1.1.1.1", 200, 800, "http")
    k._record("nvidia/big", "1.1.1.1", 429, 300, "http")
    st = k.status()
    assert st["models"][0]["ok"] == 1 and st["models"][0]["fail"] == 1 and st["models"][0]["last_429"]
    out = k.decorate({"choices": [{"message": {"role": "assistant", "content": None, "reasoning": "think"},
                                   "finish_reason": "length"}]})
    assert out["choices"][0]["message"]["reasoning_content"] == "think"
    assert "x_kilo_note" in out
    plain = k.decorate({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    assert "x_kilo_note" not in plain


def test_provider_errors_name_the_provider_and_the_cause():
    # the exact shape Kilo returned on 2026-12-20 for nemotron-3-ultra
    status, code, message = Kilo.translate_error(400, {"error": {
        "message": "Provider returned error", "code": 400,
        "metadata": {"raw": "{\"status\":400,\"title\":\"Bad Request\",\"detail\":"
                           "\"Function id '948fe171': DEGRADED function cannot be invoked\"}",
                     "provider_name": "Nvidia"}}})
    assert status == 400 and code == "provider_degraded"
    assert message.startswith("[Nvidia]") and "DEGRADED" in message
    # a plain error without metadata keeps Kilo's own message
    assert Kilo.translate_error(500, {"error": {"message": "boom", "code": "server_error"}}) == (
        500, "server_error", "boom")


def test_all_exits_spent_fires_the_bell_once(tmp_path):
    class Center:
        def __init__(self): self.events = []
        def emit(self, category, message, level="info"): self.events.append((category, level))
    pool = _pool(tmp_path, [{"port": 1, "exit_ip": "7.7.7.7"}])
    center = Center()
    k = Kilo(KiloConfig(rotate_exits=True), exits=pool, notifications=center)
    k.note_limit("7.7.7.7")                                   # the only exit -> all spent
    assert ("kilo_allowance", "error") in center.events
    k.note_limit("7.7.7.7")                                   # again -> no new event
    assert len(center.events) == 1
    k.note_success("7.7.7.7")
    assert ("kilo_recovered", "success") in center.events


# ---- fallback chain ----------------------------------------------------------- #

def test_kilo_fallback_only_when_the_chain_names_kilo():
    from zcode_gateway.api_openai import _kilo_fallback
    from types import SimpleNamespace

    async def run(state, body, requested):
        return await _kilo_fallback(state, body, requested)

    kilo = _kilo_with_models(KiloConfig(enabled=True))
    kilo._models = [{"id": "kilo-auto/free", "context_window": 1, "max_output_tokens": 1,
                     "reasoning": False, "tools": False, "params": []}]
    chain = SimpleNamespace(enabled=True, chain=["GLM-5.4", "kilo/kilo-auto/free"])
    state = SimpleNamespace(kilo=kilo, kilo_http=object(),           # never reached: model is known
                            cfg=SimpleNamespace(models=SimpleNamespace(auto_free_fallback=chain)))
    body = {"model": "GLM-5.4", "messages": [{"role": "user", "content": "x"}]}
    loop = asyncio.new_event_loop()
    try:
        # chain names kilo -> the retry goes to Kilo (no upstream here, so the
        # send itself fails with 502 — the point is it was routed, not None)
        out = loop.run_until_complete(run(state, body, "GLM-5.4"))
        assert out is not None and out.status_code == 502
        # chain without kilo -> None (the ZCode error stands)
        state2 = SimpleNamespace(kilo=kilo, cfg=SimpleNamespace(
            models=SimpleNamespace(auto_free_fallback=SimpleNamespace(enabled=True, chain=["GLM-5.3-Flash"]))))
        assert loop.run_until_complete(run(state2, body, "GLM-5.4")) is None
        # chain disabled -> None
        state3 = SimpleNamespace(kilo=kilo, cfg=SimpleNamespace(
            models=SimpleNamespace(auto_free_fallback=SimpleNamespace(enabled=False, chain=["kilo/x"]))))
        assert loop.run_until_complete(run(state3, body, "GLM-5.4")) is None
        # already a kilo request -> None (never re-route a kilo model to kilo)
        assert loop.run_until_complete(run(state, {**body, "model": "kilo/x"}, "kilo/x")) is None
    finally:
        loop.close()


# ---- settings rows ------------------------------------------------------------ #

def test_kilo_settings_rows_exist_and_validate():
    from zcode_gateway.api_dash import _EDITABLE, _CHOICES
    assert "kilo.enabled" in _EDITABLE and "kilo.rotate_exits" in _EDITABLE
    assert "kilo.api_key" in _EDITABLE and _EDITABLE["kilo.api_key"] is str
    assert "kilo.exit_spent_s" in _EDITABLE


def test_settings_get_masks_the_kilo_key(tmp_path, monkeypatch):
    cfg, _, app = _settings_app(tmp_path, monkeypatch)
    cfg.kilo.enabled = True
    cfg.kilo.api_key = "kil-secret-token"
    from fastapi.testclient import TestClient
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {cfg.server.admin_key}"})
        shown = client.get("/admin/dash/settings").json()
        assert shown["values"]["kilo.api_key"] == "" and shown["kilo_key_set"] is True
        st = client.get("/admin/dash/kilo").json()
        assert st["enabled"] is True and "models" in st


# shared helper (mirrors tests/test_borrowed_features.py)
def _settings_app(tmp_path, monkeypatch):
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

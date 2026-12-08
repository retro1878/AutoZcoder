"""Gateway AI judge model/effort: picked in the dashboard, persisted, sent to workers."""
import importlib
from zcode_gateway.generator import GeneratorManager


def _mgr(tmp_path):
    m = GeneratorManager.__new__(GeneratorManager)
    m.data_dir = tmp_path
    m.captcha = "ai"
    m.save_options = lambda: None
    return m


def test_judge_choice_survives_save_and_load(tmp_path):
    m = _mgr(tmp_path)
    m.set_options(judge_model="GLM-5.4", judge_effort="max")
    data = {"judge_model": m.judge_model_saved, "judge_effort": m.judge_effort}
    assert data == {"judge_model": "GLM-5.4", "judge_effort": "max"}
    assert {"judge_model", "judge_effort"} <= set(GeneratorManager._OPTION_FIELDS)
    m2 = _mgr(tmp_path)
    m2.set_options(**data)
    assert (m2.judge_model, m2.judge_effort) == ("GLM-5.4", "max")


def test_bad_values_are_ignored(tmp_path):
    m = _mgr(tmp_path)
    m.set_options(judge_model="gpt-4o", judge_effort="extreme")
    assert m.judge_model_saved == "" and m.judge_effort == "low"


def test_worker_reads_effort(monkeypatch):
    import sys
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "generator"))
    monkeypatch.setenv("ZAI_GATEWAY_AI_EFFORT", "high")
    monkeypatch.delenv("ZAI_CUSTOM_AI", raising=False)
    sys.modules.pop("config", None)
    cfg = importlib.import_module("config")
    try:
        assert cfg.CONFIG["gateway_ai_effort"] == "high"
    finally:
        sys.modules.pop("config", None)

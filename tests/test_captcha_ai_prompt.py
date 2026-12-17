"""Regressions for the AI judge's prompt handling (captcha_solver).

Two live-path failures drive these:

* `_method_gateway_ai` parsed answers with
  `js = content[content.find('{'):content.rfind('}') + 1]; json.loads(js)['percent']`.
  A prose reply ("the hole is at 62%") or a missing key raised out of the
  method, so one non-JSON answer lost the only method that can see wisp holes.
* The grid is 5% wide between ticks, so every reading is quantized and the
  judge landed a consistent ~3% right of the hole. The confirm pass re-asks on
  a magnified window with a 1% grid.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import captcha_solver as cs  # noqa: E402

parse = cs.DistanceCalculator._parse_percent


class _Quiet:
    def __init__(self):
        self.lines = []

    def info(self, msg):
        self.lines.append(("info", msg))

    def warning(self, msg):
        self.lines.append(("warning", msg))

    def debug(self, msg):
        self.lines.append(("debug", msg))


def _calc(config=None):
    return cs.DistanceCalculator(None, _Quiet(), config or {})


# --- reply parsing ---------------------------------------------------------

def test_parses_the_expected_json():
    assert parse('{"percent": 47.5}') == 47.5


def test_parses_json_with_extra_keys():
    assert parse('{"percent": 47, "confidence": 0.8}') == 47.0


def test_parses_prose_answer():
    assert parse("The hole is at 62% of the width.") == 62.0


def test_parses_json_embedded_in_prose():
    assert parse('here: {   "percent" :  55.0  } done') == 55.0


def test_parses_numeric_string_value():
    assert parse('{"percent": "44.5"}') == 44.5


def test_parses_bare_number_when_json_has_no_percent():
    assert parse('{"reasoning": "thinking"} 58') == 58.0


def test_returns_none_without_a_number():
    assert parse("no number at all") is None
    assert parse("") is None
    assert parse(None) is None


def test_prefers_json_over_a_stray_number():
    """A confidence or step count in prose must not win over the JSON answer."""
    assert parse('step 3 of 7: {"percent": 41.5}') == 41.5


# --- confirm pass ----------------------------------------------------------

PIL = pytest.importorskip("PIL.Image")


def _img(w=300, h=150):
    """A real PIL image — ImageDraw needs the actual type, a stub will not do."""
    return PIL.new("RGB", (w, h), (120, 130, 140))


def _needs_pil():
    if not cs._HAS_PIL:
        pytest.skip("PIL not installed")


def _fake_judge(reply_percent, seen=None):
    def judge(prompt, images, timeout):
        if seen is not None:
            seen.append((prompt, images, timeout))
        if reply_percent is None:
            return None, "no answer"
        return float(reply_percent), "stop"
    return judge


def test_confirm_maps_window_fraction_back_to_full_image():
    _needs_pil()
    # window spans 35%-59% of a 300px image; answer 50% of the window -> 47%
    seen = []
    out = _calc({"ai_confirm_span": 0.12})._confirm_pass(
        _fake_judge(50.0, seen), _img(300, 150), _img(40, 40), 47.0, 45)
    assert out is not None
    refined, (lo, hi) = out
    expected = (lo + (hi - lo) * 0.5) / 300.0 * 100.0
    assert refined == pytest.approx(expected, abs=0.01)
    assert abs(refined - 47.0) < 1.0
    assert seen and len(seen[0][1]) == 2


def test_confirm_rejects_a_wild_answer():
    _needs_pil()
    # window 47% +-12% is 105..177px of 300 => 35%-59%; answering 100% of the
    # window lands on 59%, exactly 12% from the first answer, and the default
    # drift limit is 12.0 — set it lower so the rejection is unambiguous.
    out = _calc({"ai_confirm_max_drift": 5.0})._confirm_pass(
        _fake_judge(100.0), _img(300, 150), _img(40, 40), 47.0, 45)
    assert out is None


def test_confirm_accepts_an_answer_inside_the_drift_limit():
    _needs_pil()
    out = _calc({"ai_confirm_max_drift": 12.0})._confirm_pass(
        _fake_judge(100.0), _img(300, 150), _img(40, 40), 47.0, 45)
    assert out is not None
    refined, _ = out
    assert abs(refined - 47.0) <= 12.0


def test_confirm_keeps_first_answer_when_the_judge_is_silent():
    _needs_pil()
    out = _calc({})._confirm_pass(_fake_judge(None), _img(300, 150),
                                  _img(40, 40), 47.0, 45)
    assert out is None


def test_confirm_is_skipped_when_the_window_is_too_narrow():
    _needs_pil()
    out = _calc({"ai_confirm_span": 0.01})._confirm_pass(
        _fake_judge(50.0), _img(300, 150), _img(40, 40), 50.0, 45)
    assert out is None


def test_confirm_prompt_states_the_window_span():
    _needs_pil()
    seen = []
    _calc({})._confirm_pass(_fake_judge(50.0, seen), _img(300, 150),
                            _img(40, 40), 50.0, 45)
    prompt = seen[0][0]
    assert "ZOOMED" in prompt
    assert "THIS WINDOW" in prompt
    assert "%" in prompt


# --- budgets ---------------------------------------------------------------

def test_confirm_pass_has_its_own_timeout_not_a_share_of_the_first_call():
    """Both calls used to share one ceiling: a slow model spent it all on the
    first answer and the refinement was abandoned anyway.

    Live failure: 90 s elapsed, `gateway_ai: no answer within 90s hard
    deadline`, while the gateway had already answered 200 — the confirm pass
    never got a chance.
    """
    import config

    first = config.CONFIG.get("gateway_ai_timeout")
    confirm = config.CONFIG.get("ai_confirm_timeout")
    assert first and confirm, "both budgets must exist"
    assert confirm < first, (
        f"the refinement ({confirm}s) must be cheaper than the answer the drag "
        f"depends on ({first}s), or it can consume the whole budget")


def test_confirm_timeout_falls_back_below_the_first_call(monkeypatch):
    """Lowering gateway_ai_timeout must not let the confirm pass outlive it."""
    import config

    monkeypatch.setitem(config.CONFIG, "gateway_ai_timeout", 10)
    timeout = int(config.CONFIG.get("gateway_ai_timeout", 45))
    assert int(config.CONFIG.get("ai_confirm_timeout", min(timeout, 40))) <= 40


def test_confirm_pass_is_off_by_default():
    """Latency audit: the confirm pass timed out on 23/34 drags (40s each) with
    zero accepted refinements. It must not run unless explicitly enabled."""
    import config

    assert config.CONFIG.get("ai_confirm_pass") is False
    assert _calc({}).config.get("ai_confirm_pass", False) is False


def test_judge_wait_defaults_to_the_full_budget():
    """The judge is the best method (6/9 on real solves) and needs a median 69s.
    A 25s cap was tried: judge presence fell 58% -> 21% of drags and the solve
    rate 10% -> 7%. The wait must NOT be shorter than the judge needs."""
    import config

    wait = config.CONFIG.get("ai_wait_with_cv")
    full = config.CONFIG.get("gateway_ai_timeout")
    assert wait and full
    assert wait >= full, (
        f"the wait ({wait}s) is shorter than the judge's budget ({full}s): it "
        f"would time out on calls it would have answered")


def test_bounded_wait_only_applies_when_cv_has_a_candidate():
    """With no CV answer the judge gets its FULL budget — it is the only method."""
    import config

    calc = _calc({"ai_wait_with_cv": 25, "gateway_ai_timeout": 90,
                  "enable_gateway_ai": True, "gateway_key": "k"})
    seen = {}

    def fake_ai(data, timeout_override=None):
        seen["budget"] = timeout_override
        return None

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(calc, "_method_gateway_ai", fake_ai)
        # no CV methods can run (no ddddocr, no images) -> no CV candidate
        calc.calculate({"bg_bytes": b"", "shadow_bytes": b""})
    finally:
        monkey.undo()
    assert seen["budget"] == 90, "judge must get the full budget when CV is empty"


# --- grid drawing ----------------------------------------------------------

def test_grid_background_upscales_and_keeps_aspect():
    _needs_pil()
    img = cs.DistanceCalculator._grid_background(_img(120, 60), upscale=2, step=5)
    assert img.size == (240, 120)


def test_grid_background_can_skip_upscaling():
    _needs_pil()
    img = cs.DistanceCalculator._grid_background(_img(120, 60), upscale=1, step=1)
    assert img.size == (120, 60)

"""Regressions for the CV + AI vote (captcha_solver.DistanceCalculator).

The live-path fails these pin down, all from real generator logs:

* A weighted median landed EXACTLY on the widest outlier: methods
  {36, 36, 99, 133, 199, 223, 248} produced vote 248 while two methods agreed
  on 36. The drag went ~200px wrong and the close pair was never tried first.
* Methods that failed their own threshold still vote: `cv2_edge: low confidence
  0.087` reached the fused answer and dragged it toward the piece's origin.
* The AI short-circuit required EVERY method within 8px, which never happens
  with 6-7 methods, so "local methods agree — skipping AI call" was dead code.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import captcha_solver as cs  # noqa: E402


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


def _r(method, distance, confidence):
    return cs.DistanceResult(method=method, distance=distance, confidence=confidence)


LIVE_WISP = [
    _r("gradient", 36.0, 0.75),
    _r("laplacian", 36.0, 0.75),
    _r("ddddocr_full", 99.0, 0.85),
    _r("gateway_ai", 133.0, 0.70),
    _r("cv2_gray", 199.0, 0.80),
    _r("ddddocr_cropped", 223.0, 0.90),
    _r("variance", 248.0, 0.50),
]


# --- vote: the median must not sit on the outlier --------------------------

def test_vote_does_not_sit_on_the_widest_outlier():
    """The old weighted median returned exactly 248.0, the largest value.

    36/36 are gradient+laplacian, which are now folded into ONE vote, so this
    is no longer "a pair beats the outlier" — with the clones merged every
    method disagrees and the vote has no majority, which the judge-preference
    rule then resolves. What must stay true: the answer is not the outlier and
    not a value nothing backs.
    """
    vote = _calc()._vote(LIVE_WISP)
    assert abs(vote.distance - 248.0) > 12.0, (
        f"vote landed on the widest outlier ({vote.distance:.1f}px)")


def test_vote_on_the_live_wisp_prefers_the_judge():
    """Every method disagreed, so the judge's answer must win.

    Real log: gradient+laplacian (a clone pair) said 234, every other method
    disagreed, and the old code dragged 234 while the truth was ~50.
    """
    live = [
        _r("gateway_ai", 45.0, 0.70),
        _r("gradient", 103.0, 0.75),
        _r("laplacian", 104.0, 0.75),
        _r("ddddocr_cropped", 168.5, 0.90),
        _r("cv2_gray", 203.0, 0.80),
    ]
    vote = _calc()._vote(live)
    assert abs(vote.distance - 45.0) < 2.0, (
        f"expected the judge's 45px, got {vote.distance:.1f}px")


def test_a_strong_backer_keeps_the_vote():
    """When a method that passed its own gate backs the cluster, keep it."""
    strong = [
        _r("gateway_ai", 45.0, 0.70),
        _r("gradient", 103.0, 0.75),
        _r("laplacian", 104.0, 0.75),
        _r("ddddocr_cropped", 104.0, 0.90),
    ]
    vote = _calc()._vote(strong)
    assert abs(vote.distance - 104.0) < 8.0


def test_vote_stays_inside_the_data_range():
    vote = _calc()._vote(LIVE_WISP)
    assert min(r.distance for r in LIVE_WISP) <= vote.distance <= max(
        r.distance for r in LIVE_WISP)


def test_vote_reports_every_method_even_abstaining_ones():
    vote = _calc()._vote(LIVE_WISP)
    assert len(vote.methods) == len(LIVE_WISP)


def test_tight_vote_is_not_disturbed():
    results = [_r("a", 100.0, 0.8), _r("b", 102.0, 0.8), _r("c", 101.0, 0.8)]
    vote = _calc()._vote(results)
    assert 100.0 <= vote.distance <= 102.0
    assert vote.confidence > 0.9


# --- vote: abstention ------------------------------------------------------

def test_low_confidence_methods_do_not_drag_the_answer():
    results = [_r("ddddocr_cropped", 200.0, 0.90),
               _r("ddddocr_full", 200.0, 0.85),
               _r("cv2_edge", 20.0, 0.087)]      # failed its own threshold
    vote = _calc()._vote(results)
    assert abs(vote.distance - 200.0) < 15.0, (
        f"the 0.087-confidence cv2_edge answer moved the vote to "
        f"{vote.distance:.1f}px")


def test_abstention_keeps_a_single_confident_voter():
    results = [_r("gateway_ai", 150.0, 0.70), _r("cv2_edge", 10.0, 0.05)]
    vote = _calc()._vote(results)
    assert abs(vote.distance - 150.0) < 5.0


def test_abstention_is_configurable():
    results = [_r("a", 100.0, 0.9), _r("b", 300.0, 0.05)]
    strict = _calc({"vote_min_confidence": 0.0})._vote(results)
    lax = _calc({"vote_min_confidence": 0.5})._vote(results)
    assert abs(lax.distance - 100.0) < abs(strict.distance - 100.0)


def test_all_weak_still_answers():
    results = [_r("a", 100.0, 0.01), _r("b", 104.0, 0.01)]
    vote = _calc()._vote(results)
    assert 100.0 <= vote.distance <= 104.0


def test_single_result_is_halved():
    vote = _calc()._vote([_r("only", 77.0, 0.8)])
    assert vote.distance == 77.0
    assert vote.confidence == pytest.approx(0.4)


# --- candidates: AI must not jump a backed cluster -------------------------

def _vote_with(methods, spread, distance):
    return cs.VoteResult(distance=distance,
                         confidence=0.5,
                         methods=methods,
                         spread=spread)


def _solver(config=None):
    solver = cs.CaptchaSolver.__new__(cs.CaptchaSolver)
    solver.config = dict(config or {})
    solver.logger = _Quiet()
    return solver


def test_ai_does_not_displace_a_backed_cluster():
    """Methods agree on 100 (3 backers); the AI alone says 250."""
    vote = _vote_with({"ddddocr_cropped": 100.0, "ddddocr_full": 101.0,
                       "gradient": 99.0, "gateway_ai": 250.0}, spread=151.0,
                      distance=100.0)
    cands = _solver()._build_candidates(vote)
    assert abs(cands[0] - 100.0) <= 12.0, (
        f"a lone AI answer jumped a cluster of 3; top candidate {cands[0]}")


def test_lone_ai_leads_when_nothing_backs_the_top_cluster():
    vote = _vote_with({"ddddocr_cropped": 40.0, "gateway_ai": 250.0},
                      spread=210.0, distance=40.0)
    cands = _solver()._build_candidates(vote)
    assert abs(cands[0] - 250.0) <= 12.0


def test_ai_second_when_cluster_leads_tightly():
    vote = _vote_with({"ddddocr_cropped": 150.0, "ddddocr_full": 151.0,
                       "gradient": 152.0, "gateway_ai": 210.0},
                      spread=60.0, distance=150.0)
    cands = _solver()._build_candidates(vote)
    assert abs(cands[0] - 150.0) <= 12.0
    assert any(abs(c - 210.0) <= 12.0 for c in cands)


def test_candidates_are_ordered_by_agreement():
    vote = _vote_with({"a": 100.0, "b": 101.0, "c": 102.0,
                       "d": 300.0, "e": 302.0, "f": 500.0},
                      spread=400.0, distance=101.0)
    cands = _solver()._build_candidates(vote)
    assert abs(cands[0] - 101.0) <= 12.0
    assert len(cands) >= 2


def test_candidates_lead_with_the_vote_not_the_clone_pair():
    """Live bug: the vote chose the judge's 145 but the drag went 36.

    `_vote` folded gradient+laplacian into one voter, `_build_candidates` read
    the raw methods dict and still saw them as TWO backers, so the clone pair
    took rank 1 while the log printed vote=145.
    """
    results = [
        cs.DistanceResult("gradient", 36.0, 0, 0, 0.75),
        cs.DistanceResult("laplacian", 36.0, 0, 0, 0.75),
        cs.DistanceResult("variance", 56.0, 0, 0, 0.25),
        cs.DistanceResult("gateway_ai", 145.0, 0, 0, 0.70),
        cs.DistanceResult("ddddocr_full", 158.5, 0, 0, 0.85),
        cs.DistanceResult("cv2_gray", 188.0, 0, 0, 0.15),
        cs.DistanceResult("cv2_edge", 258.0, 0, 0, 0.12),
    ]
    vote = _calc()._vote(results)
    cands = _solver()._build_candidates(vote)
    assert abs(cands[0] - vote.distance) <= 12.0, (
        f"vote said {vote.distance:.1f}px but rank 1 is {cands[0]}; the drag "
        f"follows rank 1, so the judge's answer was never tried")


def test_candidates_lead_with_the_vote_on_the_fast_skip_path():
    """3 agreeing methods skip the AI call; rank 1 must still be the vote."""
    results = [
        cs.DistanceResult("variance", 68.0, 0, 0, 0.25),
        cs.DistanceResult("ddddocr_cropped", 93.0, 0, 0, 0.85),
        cs.DistanceResult("ddddocr_full", 93.0, 0, 0, 0.85),
        cs.DistanceResult("cv2_edge", 93.0, 0, 0, 0.12),
        cs.DistanceResult("gradient", 251.0, 0, 0, 0.75),
        cs.DistanceResult("laplacian", 251.0, 0, 0, 0.75),
    ]
    vote = _calc()._vote(results)
    cands = _solver()._build_candidates(vote)
    assert abs(cands[0] - 93.0) <= 12.0


def test_correlated_pair_counts_as_one_voter():
    """gradient+laplacian must not outvote a real cluster by being two."""
    clone_heavy = [
        cs.DistanceResult("gradient", 36.0, 0, 0, 0.75),
        cs.DistanceResult("laplacian", 36.0, 0, 0, 0.75),
        cs.DistanceResult("gateway_ai", 150.0, 0, 0, 0.70),
        cs.DistanceResult("ddddocr_cropped", 152.0, 0, 0, 0.90),
    ]
    vote = _calc()._vote(clone_heavy)
    # ddddocr_cropped passes its own gate and backs the judge: 150 wins
    assert abs(vote.distance - 150.0) < 12.0


# --- measured weights ------------------------------------------------------

def test_confidence_table_matches_the_measured_hit_rates():
    """Weights are ranked by hits against real solved drags, not intuition.

    captcha_labels.jsonl, 5 distinct solves, +-6px: cv2_gray 3/5, gateway_ai
    1/3, ddddocr_cropped 1/4, masked_match 1/5, variance 1/5, and gradient,
    laplacian, ddddocr_full all 0/5. The old table had ddddocr_cropped (0.90)
    above cv2_gray (0.80) — close to inverted.
    """
    w = cs.DistanceCalculator.DEFAULT_CONFIDENCE
    assert w["cv2_gray"] > w["ddddocr_cropped"], "best measured hitter must outrank a 25% one"
    assert w["cv2_gray"] > w["masked_match"]
    assert w["gateway_ai"] > w["masked_match"]


def test_the_measured_noise_methods_cannot_vote():
    """gradient/laplacian were 0/5 and answered ~36px regardless of puzzle.

    At 0.00 they fall below vote_min_confidence, so the vote ignores them while
    they still appear in `methods` for the labels.
    """
    w = cs.DistanceCalculator.DEFAULT_CONFIDENCE
    assert w["gradient"] == 0.0 and w["laplacian"] == 0.0
    results = [
        cs.DistanceResult("gradient", 36.0, 0, 0, w["gradient"]),
        cs.DistanceResult("laplacian", 36.0, 0, 0, w["laplacian"]),
        cs.DistanceResult("cv2_gray", 144.0, 0, 0, w["cv2_gray"]),
    ]
    vote = _calc()._vote(results)
    assert abs(vote.distance - 144.0) < 2.0
    assert "gradient" in vote.methods and "laplacian" in vote.methods


def test_energy_methods_report_the_table_weight():
    """The energy sweep used to hard-code 0.75; it must read the table."""
    import io
    from PIL import Image
    calc = _calc()
    bg = io.BytesIO()
    Image.new("RGB", (300, 150), (110, 120, 130)).save(bg, format="PNG")
    piece = io.BytesIO()
    Image.new("RGBA", (40, 40), (200, 60, 60, 255)).save(piece, format="PNG")
    data = {"bg_bytes": bg.getvalue(), "shadow_bytes": piece.getvalue(),
            "bg_css_width": 300.0, "bg_natural_width": 300,
            "puzzle_css_width": 40.0, "puzzle_natural_width": 40,
            "puzzle_left_css": 0.0}
    for kind in ("gradient", "laplacian"):
        if not cs._HAS_CV2:
            pytest.skip("cv2 not installed")
        r = calc._method_energy(data, kind)
        if r is not None:
            assert r.confidence == cs.DistanceCalculator.DEFAULT_CONFIDENCE[kind]


def test_candidates_empty_vote_is_safe():
    assert _solver()._build_candidates(None) == []


def test_candidates_single_method():
    vote = _vote_with({"gateway_ai": 88.0}, spread=0.0, distance=88.0)
    assert _solver()._build_candidates(vote) == [88.0]

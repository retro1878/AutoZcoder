"""Ground-truth label capture (CaptchaSolver._record_label).

Every comparison in this captcha work so far has been guess-vs-guess. A solved
drag IS a label: the target that passed is where the slot really was. These
tests pin the row shape and, more importantly, that label writing can never
break a solve.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import captcha_solver as cs  # noqa: E402


class _Quiet:
    def __init__(self):
        self.lines = []

    def info(self, m):
        self.lines.append(("info", m))

    def warning(self, m):
        self.lines.append(("warning", m))

    def debug(self, m):
        self.lines.append(("debug", m))


def _solver(config=None):
    solver = cs.CaptchaSolver.__new__(cs.CaptchaSolver)
    solver.config = dict(config or {})
    solver.logger = _Quiet()
    solver.attempts = 1
    solver._last_target = 147
    solver._last_target_pct = 42.5
    solver._last_methods = {"masked_match": 144.0, "gateway_ai": 145.0}
    return solver


def _rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def test_a_solved_drag_writes_a_ground_truth_row(tmp_path):
    out = tmp_path / "labels.jsonl"
    _solver({"captcha_labels_file": str(out)})._record_label("solved")
    rows = _rows(out)
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "solved"
    assert row["target"] == 147
    assert row["target_pct"] == 42.5
    assert row["methods"] == {"masked_match": 144.0, "gateway_ai": 145.0}


def test_a_failure_is_recorded_with_its_target(tmp_path):
    """Failures bound the answer to "not here" and count toward the sample."""
    out = tmp_path / "labels.jsonl"
    _solver({"captcha_labels_file": str(out)})._record_label("failed")
    rows = _rows(out)
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["target"] == 147


def test_rows_append_across_attempts(tmp_path):
    out = tmp_path / "labels.jsonl"
    solver = _solver({"captcha_labels_file": str(out)})
    solver._record_label("failed")
    solver._last_target = 200
    solver._record_label("solved")
    rows = _rows(out)
    assert [r["outcome"] for r in rows] == ["failed", "solved"]
    assert rows[1]["target"] == 200


def test_default_path_is_under_the_output_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_OUTPUT_DIR", str(tmp_path))
    _solver()._record_label("solved")
    assert (tmp_path / "captcha_labels.jsonl").exists()


def test_capture_can_be_disabled(tmp_path):
    out = tmp_path / "labels.jsonl"
    _solver({"captcha_labels": False,
             "captcha_labels_file": str(out)})._record_label("solved")
    assert not out.exists()


def test_an_unwritable_path_does_not_raise(tmp_path):
    solver = _solver({"captcha_labels_file": str(tmp_path / "nope" / "x.jsonl")})
    solver._record_label("solved")          # would raise if it created nothing
    assert (tmp_path / "nope" / "x.jsonl").exists()


def test_a_truly_bad_path_is_swallowed(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a dir", encoding="utf-8")
    solver = _solver({"captcha_labels_file": str(blocked / "x.jsonl")})
    solver._record_label("solved")          # parent is a file, must not raise
    assert any(k == "debug" for k, _ in solver.logger.lines)


def test_methods_are_rounded_to_one_decimal(tmp_path):
    out = tmp_path / "labels.jsonl"
    solver = _solver({"captcha_labels_file": str(out)})
    solver._last_methods = {"a": 12.3456789}
    solver._record_label("solved")
    assert _rows(out)[0]["methods"]["a"] == 12.3


def test_missing_state_fields_do_not_break_the_row(tmp_path):
    out = tmp_path / "labels.jsonl"
    solver = _solver({"captcha_labels_file": str(out)})
    solver._last_target = None
    solver._last_target_pct = None
    solver._last_methods = {}
    solver._record_label("solved")
    row = _rows(out)[0]
    assert row["target"] is None and row["methods"] == {}


# --- every drag saves its raw pair -----------------------------------------

def _png_bytes(color=(90, 100, 110), size=(300, 300)):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _raw_solver(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_OUTPUT_DIR", str(tmp_path))
    solver = cs.CaptchaSolver.__new__(cs.CaptchaSolver)
    solver.config = {}
    solver.logger = _Quiet()
    solver.attempts = 1
    solver._last_target = 147
    solver._last_target_pct = 49.0
    solver._last_methods = {"masked_match": 144.0}
    solver._drag_stamp = None
    solver._last_labels = str(tmp_path / "labels.jsonl")
    return solver


def test_every_drag_saves_its_raw_pair(tmp_path, monkeypatch):
    """Images used to be saved only on the AI-judge path, so judge-less solves
    left no picture — exactly the known-correct ones we needed."""
    solver = _raw_solver(tmp_path, monkeypatch)
    data = {"bg_bytes": _png_bytes(), "shadow_bytes": _png_bytes((1, 2, 3, 4), (40, 50))}
    solver._save_drag_pair(data)
    shots = tmp_path / "screenshots"
    bgs = list(shots.glob("raw_bg_*.png"))
    pieces = list(shots.glob("raw_piece_*.png"))
    assert len(bgs) == 1 and len(pieces) == 1
    assert bgs[0].read_bytes() == data["bg_bytes"]
    assert solver._drag_stamp == int(bgs[0].stem.replace("raw_bg_", ""))


def test_label_row_joins_its_image_by_stamp(tmp_path, monkeypatch):
    solver = _raw_solver(tmp_path, monkeypatch)
    solver.config = {"captcha_labels_file": str(tmp_path / "labels.jsonl")}
    solver._save_drag_pair({"bg_bytes": _png_bytes(), "shadow_bytes": _png_bytes()})
    solver._record_label("solved")
    row = _rows(tmp_path / "labels.jsonl")[0]
    assert row["stamp"] == solver._drag_stamp
    assert (tmp_path / "screenshots" / f"raw_bg_{row['stamp']}.png").exists()


def test_a_failed_save_never_costs_the_solve(tmp_path, monkeypatch):
    solver = _raw_solver(tmp_path, monkeypatch)
    solver._save_drag_pair({"bg_bytes": b"not-an-image"})   # no shadow_bytes
    assert solver._drag_stamp is None
    assert any(k == "debug" for k, _ in solver.logger.lines)

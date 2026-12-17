"""Jev as a voter (captcha_solver._method_jev).

Jev is off by default and must stay harmless when off, keyless, or unsure:
measured on 12 real puzzles it was weaker than the masked matcher and returned
confidence as low as 0.05, so it abstains rather than dragging the vote.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import captcha_solver as cs  # noqa: E402

Image = pytest.importorskip("PIL.Image")


class _Quiet:
    def __init__(self):
        self.lines = []

    def info(self, m):
        self.lines.append(("info", m))

    def warning(self, m):
        self.lines.append(("warning", m))

    def debug(self, m):
        self.lines.append(("debug", m))


def _calc(config=None):
    return cs.DistanceCalculator(None, _Quiet(), config or {})


def _png(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _data(bg_w=600, bg_h=600):
    return {
        "bg_bytes": _png(Image.new("RGB", (bg_w, bg_h), (90, 100, 110))),
        "shadow_bytes": _png(Image.new("RGBA", (60, 120), (200, 180, 60, 255))),
        "bg_css_width": float(bg_w),
        "bg_css_height": float(bg_h),
        "bg_natural_width": bg_w,
        "puzzle_css_width": 60.0,
        "puzzle_natural_width": 60,
        "puzzle_left_css": 30.0,
        "puzzle_top_css": 200.0,
        "puzzle_css_height": 120.0,
    }


ENABLED = {"jev_enabled": True, "jev_key": "k", "jev_timeout": 5}


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def read(self):
        return json.dumps(self._p).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _patch(monkeypatch, payload=None, raises=None):
    class Opener:
        def open(self, req, timeout=None):
            if raises:
                raise raises
            return _Resp(payload)

    monkeypatch.setattr("urllib.request.build_opener", lambda *a, **k: Opener())


def _payload(left, right, conf):
    return {"answers": {"slot": {"type": "box",
                                 "box": {"left": left, "right": right,
                                         "top": 0.1, "bottom": 0.9},
                                 "confidence": conf}}}


# --- gating ----------------------------------------------------------------

def test_jev_is_off_by_default():
    assert _calc().config.get("jev_enabled", False) is False
    assert _calc()._method_jev(_data()) is None


def test_jev_needs_a_key():
    calc = _calc({"jev_enabled": True})
    assert calc._method_jev(_data()) is None


def test_jev_without_images_abstains():
    data = _data()
    data.pop("bg_bytes")
    assert _calc(ENABLED)._method_jev(data) is None


# --- mapping ---------------------------------------------------------------

def test_jev_maps_the_box_centre_to_a_distance(monkeypatch):
    """Box centre 50% of 600px = 300px hole; piece centre at 30+30 = 60px."""
    _patch(monkeypatch, _payload(0.40, 0.60, 0.40))
    result = _calc(ENABLED)._method_jev(_data())
    assert result is not None
    assert result.method == "jev"
    assert abs(result.distance - 240.0) < 2.0


def test_jev_uses_its_own_confidence(monkeypatch):
    _patch(monkeypatch, _payload(0.40, 0.60, 0.33))
    result = _calc(ENABLED)._method_jev(_data())
    assert result is not None
    assert abs(result.confidence - 0.33) < 0.01


def test_jev_abstains_below_the_confidence_floor(monkeypatch):
    _patch(monkeypatch, _payload(0.40, 0.60, 0.05))
    assert _calc(ENABLED)._method_jev(_data()) is None


def test_jev_floor_is_configurable(monkeypatch):
    _patch(monkeypatch, _payload(0.40, 0.60, 0.05))
    cfg = dict(ENABLED)
    cfg["jev_min_confidence"] = 0.01
    assert _calc(cfg)._method_jev(_data()) is not None


def test_jev_ignores_a_box_at_the_extremes(monkeypatch):
    _patch(monkeypatch, _payload(0.00, 0.01, 0.9))
    assert _calc(ENABLED)._method_jev(_data()) is None


def test_jev_answers_without_a_box_abstain(monkeypatch):
    _patch(monkeypatch, {"answers": {"slot": {"confidence": 0.9}}})
    assert _calc(ENABLED)._method_jev(_data()) is None


def test_jev_transport_error_is_soft(monkeypatch):
    _patch(monkeypatch, raises=OSError("boom"))
    assert _calc(ENABLED)._method_jev(_data()) is None


# --- request shape ---------------------------------------------------------

def test_request_carries_the_danger_zone_header_and_sized_images(monkeypatch):
    seen = {}

    class Opener:
        def open(self, req, timeout=None):
            seen["headers"] = dict(req.header_items())
            seen["body"] = json.loads(req.data)
            return _Resp(_payload(0.4, 0.6, 0.4))

    monkeypatch.setattr("urllib.request.build_opener", lambda *a, **k: Opener())
    _calc(ENABLED)._method_jev(_data())

    headers = {k.lower(): v for k, v in seen["headers"].items()}
    assert headers.get("typesafe-danger-zone-images") == "true"
    assert "authorization" in headers
    # both images must sit inside TypeSafe's 280..1568 window on BOTH sides
    import base64
    for asset in seen["body"]["assets"].values():
        img = Image.open(io.BytesIO(base64.b64decode(asset["data_base64"])))
        assert min(img.size) >= 280, f"{img.size} under the documented minimum"
        assert max(img.size) <= 1568, f"{img.size} over the documented maximum"


def test_a_tall_thin_piece_is_padded_not_stretched(monkeypatch):
    """Live failure: a 35x300 sprite was scaled to 280x2400 to meet the 280px
    minimum and TypeSafe rejected it: "Invalid image dimensions". Small images
    must be padded onto a square, never stretched past the 1568px ceiling."""
    seen = {}

    class Opener:
        def open(self, req, timeout=None):
            seen["body"] = json.loads(req.data)
            return _Resp(_payload(0.4, 0.6, 0.4))

    monkeypatch.setattr("urllib.request.build_opener", lambda *a, **k: Opener())
    import base64
    data = _data()
    # a real shape from the server: 35 wide, 300 tall, opaque strip in the middle
    tall = Image.new("RGBA", (35, 300), (0, 0, 0, 0))
    for y in range(103, 132):
        for x in range(35):
            tall.putpixel((x, y), (200, 180, 60, 255))
    data["shadow_bytes"] = _png(tall)
    _calc(ENABLED)._method_jev(data)

    import base64 as b64mod
    pz = Image.open(io.BytesIO(b64mod.b64decode(
        seen["body"]["assets"]["pz"]["data_base64"])))
    assert max(pz.size) <= 1568, f"piece sent at {pz.size}, over the ceiling"
    assert min(pz.size) >= 280


def test_request_uses_the_configured_endpoint_and_model(monkeypatch):
    seen = {}

    class Opener:
        def open(self, req, timeout=None):
            seen["url"] = req.full_url
            seen["model"] = json.loads(req.data)["model"]
            return _Resp(_payload(0.4, 0.6, 0.4))

    monkeypatch.setattr("urllib.request.build_opener", lambda *a, **k: Opener())
    cfg = dict(ENABLED)
    cfg["jev_url"] = "https://relay.test/v1/systemone"
    cfg["jev_model"] = "typesafe-ai/jev-1.14.0"
    _calc(cfg)._method_jev(_data())
    assert seen["url"] == "https://relay.test/v1/systemone"
    assert seen["model"] == "typesafe-ai/jev-1.14.0"


def test_jev_is_registered_as_a_default_confidence():
    assert "jev" in cs.DistanceCalculator.DEFAULT_CONFIDENCE

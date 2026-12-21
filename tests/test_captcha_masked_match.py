"""The masked matcher and the vertical band (captcha_solver).

Two ideas lifted from code that already worked:

* `_ai_seed_refine` proves an alpha-masked, normalised correlation finds the hole
  when it is only asked to look near a seed — but it was reachable only through
  an AI answer. `_method_masked_match` runs the same scoring across the width,
  so the vote has a wisp specialist that needs no AI call.
* The piece sprite is parked at the hole's own height while unsolved, so its
  `top` is where the hole must be. Every CV method used to scan the full height
  and happily match a row the piece can never occupy.
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

GEN = Path(__file__).resolve().parent.parent / "generator"
if str(GEN) not in sys.path:
    sys.path.insert(0, str(GEN))

import captcha_solver as cs  # noqa: E402

Image = pytest.importorskip("PIL.Image")
# the method itself answers None unless numpy is present too (the Windows
# desktop runtime ships neither numpy nor OpenCV on purpose: AI judge only),
# so a host without numpy cannot exercise it — skip, as the sibling files do
if cs.np is None:
    pytest.skip("numpy not installed", allow_module_level=True)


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


def _bandy_data(bg_w=300, bg_h=150, piece_h=40, piece_top=55, **extra):
    """A background plus the page geometry describing where the piece sits."""
    bg = Image.new("RGB", (bg_w, bg_h), (110, 120, 130))
    piece = Image.new("RGBA", (40, piece_h), (0, 0, 0, 0))
    for x in range(6, 34):                       # a shape, not a full square
        for y in range(4, piece_h - 4):
            piece.putpixel((x, y), (200, 60, 60, 255))
    data = {
        "bg_bytes": _png(bg),
        "shadow_bytes": _png(piece),
        "bg_css_width": float(bg_w),
        "bg_css_height": float(bg_h),
        "bg_natural_width": bg_w,
        "puzzle_css_width": 40.0,
        "puzzle_natural_width": 40,
        "puzzle_left_css": 10.0,
        "puzzle_top_css": float(piece_top),
        "puzzle_css_height": float(piece_h),
    }
    data.update(extra)
    return data


# --- vertical band ---------------------------------------------------------

def test_band_is_centred_on_the_piece_row():
    data = _bandy_data(piece_top=55, piece_h=40, bg_h=150)
    band = _calc({"vertical_band_margin": 0.10})._vertical_band(data, 150)
    assert band is not None
    y0, y1 = band
    assert y0 < 55 and y1 > 95          # the piece's own rows are inside
    assert y0 >= 0 and y1 <= 150


def test_band_margin_pads_the_range():
    data = _bandy_data(piece_top=55, piece_h=40, bg_h=150)
    tight = _calc({"vertical_band_margin": 0.0})._vertical_band(data, 150)
    loose = _calc({"vertical_band_margin": 0.20})._vertical_band(data, 150)
    assert (loose[1] - loose[0]) > (tight[1] - tight[0])


def test_band_is_none_without_geometry():
    data = _bandy_data()
    for key in ("puzzle_top_css", "puzzle_css_height", "bg_css_height"):
        data.pop(key)
    assert _calc()._vertical_band(data, 150) is None


def test_band_clamps_at_the_image_edges():
    data = _bandy_data(bg_h=100, piece_top=0, piece_h=100)
    y0, y1 = _calc({"vertical_band_margin": 0.30})._vertical_band(data, 100)
    assert y0 == 0 and y1 == 100


def test_band_scales_with_a_resized_background():
    """The band is in native pixels; CSS geometry must be scaled to them."""
    data = _bandy_data(bg_h=150, piece_top=75, piece_h=20)
    data["bg_css_height"] = 300.0     # native is half the CSS size
    y0, y1 = _calc({"vertical_band_margin": 0.0})._vertical_band(data, 150)
    assert 30 <= y0 <= 40 and 40 <= y1 <= 50


# --- masked match ----------------------------------------------------------

def _spot_data():
    """A background with one bright patch, and the piece that belongs on it."""
    bg = Image.new("RGB", (300, 150), (90, 95, 100))
    piece = Image.new("RGBA", (60, 50), (0, 0, 0, 0))
    for x in range(8, 52):
        for y in range(6, 44):
            # a recognisable glyph so correlation has something to lock onto
            on = (x // 6 + y // 6) % 2 == 0
            piece.putpixel((x, y), (235, 225, 205, 255) if on else (70, 65, 60, 255))
    for x in range(180, 240):
        for y in range(60, 110):
            on = ((x - 180) // 6 + (y - 60) // 6) % 2 == 0
            bg.putpixel((x, y), (235, 225, 205) if on else (70, 65, 60))
    data = {
        "bg_bytes": _png(bg),
        "shadow_bytes": _png(piece),
        "bg_css_width": 300.0,
        "bg_css_height": 150.0,
        "bg_natural_width": 300,
        "puzzle_css_width": 60.0,
        "puzzle_natural_width": 60,
        "puzzle_left_css": 20.0,
        "puzzle_top_css": 60.0,
        "puzzle_css_height": 50.0,
    }
    return data


def test_masked_match_finds_the_patch():
    result = _calc()._method_masked_match(_spot_data())
    assert result is not None
    assert result.method == "masked_match"
    # hole centre at x=210, piece centre at 20+30 => distance 160
    assert abs(result.distance - 160.0) < 12.0


def test_masked_match_uses_the_band_to_avoid_a_distractor():
    """A same-shaped region outside the band must not win."""
    data = _spot_data()
    # paste a second copy of the pattern near the top, outside the band
    bg = Image.open(io.BytesIO(data["bg_bytes"])).convert("RGB")
    piece = Image.open(io.BytesIO(data["shadow_bytes"])).convert("RGBA")
    bg.paste(piece, (40, 2), piece)
    data["bg_bytes"] = _png(bg)

    boxed = _calc()._method_masked_match(data)
    data.pop("puzzle_top_css")
    unboxed = _calc()._method_masked_match(data)
    assert boxed is not None
    if unboxed is not None:
        # the banded search must be at least as close to the real hole
        assert abs(boxed.distance - 160.0) <= abs(unboxed.distance - 160.0) + 1


def test_masked_match_can_be_disabled():
    assert _calc({"enable_masked_match": False})._method_masked_match(_spot_data()) is None


def test_masked_match_respects_the_score_floor():
    assert _calc({"masked_match_floor": 0.999})._method_masked_match(_spot_data()) is None


def test_masked_match_rejects_an_undersized_piece():
    data = _spot_data()
    data["shadow_bytes"] = _png(Image.new("RGBA", (3, 3), (255, 255, 255, 255)))
    assert _calc()._method_masked_match(data) is None


def test_masked_match_confidence_stays_in_range():
    result = _calc()._method_masked_match(_spot_data())
    if result is not None:
        assert 0.0 < result.confidence <= 0.95


# --- registration ----------------------------------------------------------

def test_energy_and_edge_scan_the_band_without_crashing():
    """The band path must not break the existing methods."""
    data = _spot_data()
    calc = _calc()
    for name in ("_method_energy", "_method_cv2_edge", "_method_cv2_gray"):
        if name == "_method_energy":
            r = calc._method_energy(data, "gradient") if cs._HAS_CV2 else None
        else:
            r = getattr(calc, name)(data) if cs._HAS_CV2 else None
        assert r is None or abs(r.distance) >= 0

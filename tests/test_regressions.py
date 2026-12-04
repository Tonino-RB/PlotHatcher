"""Regression tests for bugs found in the 2026-09 audit (see docs/AUDIT.md)."""

import dataclasses
from pathlib import Path

import pytest
from lxml import etree
from shapely.ops import unary_union

from fonthatch.core.hatch import FillType, HatchParams
from fonthatch.core.layers import _render_cache_key
from fonthatch.core.pipeline import extract_glyph_outlines, process_svg_to_string
from fonthatch.core.render import RenderMode, RenderParams

FIXTURES = Path(__file__).parent / "fixtures"


def _line_bounds(path: Path) -> dict[str, tuple]:
    polys: dict[str, list] = {}
    for glyph in extract_glyph_outlines(str(path)):
        if glyph.polygon is not None and not glyph.polygon.is_empty:
            polys.setdefault(glyph.run.text, []).append(glyph.polygon)
    return {text: unary_union(p).bounds for text, p in polys.items()}


def test_multiline_middle_anchor_centres_every_line_on_its_own():
    bounds = _line_bounds(FIXTURES / "anchor_multiline.svg")
    for text in ("I", "WWWWWW"):
        minx, _, maxx, _ = bounds[text]
        assert (minx + maxx) / 2 == pytest.approx(100, abs=0.5), text


def test_multiline_end_anchor_right_aligns_every_line_on_its_own():
    bounds = _line_bounds(FIXTURES / "anchor_multiline.svg")
    for text in ("i", "MMMM"):
        # A glyph's ink stops a little short of its advance (right side
        # bearing), so "ends near x=180" rather than exactly on it.
        assert bounds[text][2] == pytest.approx(180, abs=2.5), text


def test_render_cache_key_distinguishes_guarantee_coverage():
    on = RenderParams(hatch=HatchParams(guarantee_coverage=True))
    off = dataclasses.replace(on, hatch=dataclasses.replace(on.hatch, guarantee_coverage=False))
    assert _render_cache_key(on) != _render_cache_key(off)


def _styles(svg_text: str) -> dict[str, str | None]:
    root = etree.fromstring(svg_text.encode("utf-8"))
    return {
        etree.QName(el).localname + ":" + (el.get("fill") or ""): el.get("style")
        for el in root.iter()
        if etree.QName(el).localname in ("rect", "circle")
    }


def test_singleline_mode_keeps_filled_shapes_visible():
    """SINGLELINE draws nothing for a shape, so hiding the original dropped
    it from the output entirely."""
    styles = _styles(process_svg_to_string(str(FIXTURES / "shapes.svg"), RenderParams(mode=RenderMode.SINGLELINE)))
    assert "display:none" not in (styles["rect:red"] or "")
    assert "display:none" not in (styles["circle:blue"] or "")


def test_hatch_mode_leaves_filled_shapes_alone():
    """Only text is replaced: a filled path is often a stroke exported as an
    outline (an Affinity brush stroke), and hatching it drew its contour."""
    styles = _styles(process_svg_to_string(str(FIXTURES / "shapes.svg"), RenderParams(mode=RenderMode.HATCH)))
    assert "display:none" not in (styles["rect:red"] or "")
    assert "display:none" not in (styles["circle:blue"] or "")


def test_per_layer_modes_keep_every_shape():
    """Layer 2 (text + blue circle) goes singleline; layer 1 (red rect) is hatched."""
    svg = process_svg_to_string(
        str(FIXTURES / "shapes.svg"),
        RenderParams(hatch=HatchParams(fill_type=FillType.LINES)),
        layer_render_params={2: RenderParams(mode=RenderMode.SINGLELINE)},
    )
    styles = _styles(svg)
    assert "display:none" not in (styles["rect:red"] or "")
    assert "display:none" not in (styles["circle:blue"] or "")


def test_stylesheet_classes_are_applied_like_illustrator_exports():
    from fonthatch.core.shapes import extract_shape_outlines
    from fonthatch.core.svg_text import extract_text_blocks

    path = str(FIXTURES / "illustrator_css.svg")
    run = extract_text_blocks(path)[0].runs[0]
    assert run.font_family.strip("'\"") == "Georgia"
    # inline style beats the class rule
    assert run.font_size == pytest.approx(30)

    shapes = extract_shape_outlines(path)
    # only the class-filled circle: the fill:none frame and the display:none rect are skipped
    assert len(shapes) == 1
    minx, miny, maxx, maxy = shapes[0].polygon.bounds
    assert (minx, maxx) == pytest.approx((145, 175), abs=0.5)


def test_stylesheet_frame_stays_visible_in_output():
    svg = process_svg_to_string(str(FIXTURES / "illustrator_css.svg"), RenderParams())
    root = etree.fromstring(svg.encode("utf-8"))
    frame = next(el for el in root.iter() if el.get("class") == "st0")
    assert "display:none" not in (frame.get("style") or "")
    assert any(el.get("class") == "st2" for el in root.iter())  # the filled circle is kept as it was

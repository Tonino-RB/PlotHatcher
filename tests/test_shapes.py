from pathlib import Path

from lxml import etree

from fonthatch.core.hatch import FillType, HatchParams
from fonthatch.core.pipeline import extract_all_outlines, process_svg_to_string
from fonthatch.core.shapes import ShapeRun, extract_shape_outlines

FIXTURES = Path(__file__).parent / "fixtures"


def _groups_by_id(svg_text: str) -> dict[str, etree._Element]:
    root = etree.fromstring(svg_text.encode("utf-8"))
    return {el.get("id"): el for el in root.iter() if el.get("id")}


def _hatched(svg_text: str, layer_id: int = 1) -> etree._Element:
    return _groups_by_id(svg_text)[f"fonthatch-hatched-{layer_id}"]


def _rects(svg_text: str) -> list[etree._Element]:
    root = etree.fromstring(svg_text.encode("utf-8"))
    return [el for el in root.iter() if el.tag.endswith("}rect")]


def _circles(svg_text: str) -> list[etree._Element]:
    root = etree.fromstring(svg_text.encode("utf-8"))
    return [el for el in root.iter() if el.tag.endswith("}circle")]


def test_extracts_only_the_filled_shape_not_the_stroke_only_one():
    outlines = extract_shape_outlines(str(FIXTURES / "shapes.svg"))
    assert len(outlines) == 2
    assert all(o.polygon is not None and not o.polygon.is_empty for o in outlines)


def test_shape_layer_indices_match_their_toplevel_group():
    outlines = extract_shape_outlines(str(FIXTURES / "shapes.svg"))
    layer_indices = sorted(o.run.layer_index for o in outlines)
    assert layer_indices == [1, 2]


def test_shape_run_duck_types_as_text_run_for_layer_grouping():
    outlines = extract_shape_outlines(str(FIXTURES / "shapes.svg"))
    assert all(isinstance(o.run, ShapeRun) for o in outlines)
    assert all(o.run.text == "" for o in outlines)
    assert all(o.shaped_run is None and o.shaped_glyph is None for o in outlines)


def test_unstyled_shape_defaults_to_filled_black(tmp_path):
    """SVG's initial value for `fill` is black, not none — a shape with no
    fill styling anywhere in its ancestor chain must still be extracted, the
    same way a browser would still render it filled."""
    svg = tmp_path / "unstyled_rect.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50" viewBox="0 0 50 50">'
        '<rect x="0" y="0" width="10" height="10"/>'
        "</svg>"
    )
    outlines = extract_shape_outlines(str(svg))
    assert len(outlines) == 1


def test_hidden_group_shapes_are_skipped(tmp_path):
    svg = tmp_path / "hidden_shape.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50" viewBox="0 0 50 50">'
        '<g style="display:none"><rect x="0" y="0" width="10" height="10" fill="red"/></g>'
        "</svg>"
    )
    assert extract_shape_outlines(str(svg)) == []


def test_defs_and_clippath_shapes_are_not_treated_as_visible_content(tmp_path):
    svg = tmp_path / "defs_shape.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50" viewBox="0 0 50 50">'
        '<defs><rect x="0" y="0" width="10" height="10" fill="red" id="defrect"/></defs>'
        '<clipPath id="cp"><rect width="5" height="5" fill="red"/></clipPath>'
        "</svg>"
    )
    assert extract_shape_outlines(str(svg)) == []


def test_unclosed_path_is_still_filled(tmp_path):
    """SVG implicitly closes every subpath for filling purposes, regardless
    of whether the source data has a trailing Z/z."""
    svg = tmp_path / "unclosed_path.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50" viewBox="0 0 50 50">'
        '<path d="M0,0 L10,0 L5,10" fill="purple"/>'
        "</svg>"
    )
    outlines = extract_shape_outlines(str(svg))
    assert len(outlines) == 1
    assert outlines[0].polygon.area > 0


def test_stroke_only_shape_without_explicit_fill_none_is_skipped(tmp_path):
    """A shape that sets a stroke and never mentions fill is a stroke-only
    outline in practice — common in hand-written/plotter SVGs, which often
    omit the `fill="none"` Inkscape/Illustrator always write. Strict SVG
    would paint it black (fill's initial value), but hatch-filling it would
    be actively wrong, so it's skipped. Covers the stroke coming from the
    element itself and from an ancestor."""
    svg = tmp_path / "stroke_only.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" viewBox="0 0 100 100">'
        '<path d="M0,0 L10,0 L5,10" stroke="black"/>'
        '<g stroke="blue"><polyline points="20,20 30,20 25,30"/></g>'
        "</svg>"
    )
    assert extract_shape_outlines(str(svg)) == []


def test_explicit_fill_still_wins_over_a_stroke(tmp_path):
    """The stroke heuristic only applies when fill is absent everywhere — an
    explicitly filled shape is hatched no matter how it's stroked, whether
    the fill is its own or inherited."""
    svg = tmp_path / "filled_and_stroked.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" viewBox="0 0 100 100">'
        '<rect x="0" y="0" width="9" height="9" fill="red" stroke="black"/>'
        '<polygon points="20,20 30,20 25,30" style="fill:orange;stroke:black"/>'
        '<g fill="green"><path d="M40,40 L50,40 L45,50" stroke="black"/></g>'
        "</svg>"
    )
    assert len(extract_shape_outlines(str(svg))) == 3


def test_line_elements_are_never_extracted(tmp_path):
    """<line> has no fillable interior by definition, so it's never a
    hatch candidate even with a fill attribute set on it."""
    svg = tmp_path / "lines.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" viewBox="0 0 100 100">'
        '<line x1="0" y1="0" x2="10" y2="10" fill="red" stroke="black"/>'
        "</svg>"
    )
    assert extract_shape_outlines(str(svg)) == []


def _mixed_lines_svg(path):
    """A layer of lines + text, and a layer of lines + a filled shape."""
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        'width="200" height="120" viewBox="0 0 200 120">'
        '<g inkscape:label="1">'
        '<line x1="0" y1="0" x2="50" y2="50" stroke="black"/>'
        '<path d="M0,60 L50,60 L25,90" stroke="black" fill="none"/>'
        '<text x="10" y="110" font-size="14">Hi</text>'
        "</g>"
        '<g inkscape:label="2">'
        '<line x1="100" y1="0" x2="150" y2="50" stroke="black"/>'
        '<rect x="100" y="60" width="30" height="30" fill="red"/>'
        "</g>"
        "</svg>"
    )


def test_only_text_is_hatched_and_every_shape_is_left_alone(tmp_path):
    """A layer of lines + text, and a layer of lines + a filled shape: only
    the text is replaced. Shapes — filled or not — are never hatched,
    hidden or moved: a filled path is often a stroke exported as an outline
    (an Affinity brush stroke), and hatching it drew its contour."""
    src = tmp_path / "mixed_lines.svg"
    _mixed_lines_svg(src)

    outlines = extract_all_outlines(str(src))
    assert outlines and not any(isinstance(o.run, ShapeRun) for o in outlines)
    assert {o.run.layer_index for o in outlines} == {1}

    svg_text = process_svg_to_string(
        str(src), HatchParams(fill_type=FillType.LINES, spacing=3.0, pen_width=0.3)
    )
    root = etree.fromstring(svg_text.encode("utf-8"))

    def hidden(tag: str) -> list[bool]:
        return [
            "display:none" in el.get("style", "")
            for el in root.iter()
            if el.tag.endswith("}" + tag) and not (el.getparent().get("id") or "").startswith("fonthatch")
        ]

    assert hidden("line") == [False, False]
    assert hidden("path") == [False]
    assert hidden("rect") == [False]  # filled, but not text: kept
    assert hidden("text") == []  # replaced

    groups = _groups_by_id(svg_text)
    assert list(_hatched(svg_text, layer_id=1))
    assert [gid for gid in groups if gid.startswith("fonthatch-")] == ["fonthatch-hatched-1"]


def test_process_svg_keeps_filled_and_stroke_only_shapes():
    svg_text = process_svg_to_string(
        str(FIXTURES / "shapes.svg"),
        HatchParams(fill_type=FillType.LINES, spacing=2.0, pen_width=0.3),
    )
    assert sorted(r.get("fill") for r in _rects(svg_text)) == ["none", "red"]
    assert [c.get("fill") for c in _circles(svg_text)] == ["blue"]
    assert not any("display:none" in el.get("style", "") for el in _rects(svg_text) + _circles(svg_text))
    assert list(_hatched(svg_text, layer_id=2))  # the text beside the circle is still hatched

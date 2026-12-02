"""Extract closed, filled non-text shapes (``<rect>``, ``<circle>``,
``<ellipse>``, ``<polygon>``, ``<polyline>``, ``<path>``) from an SVG, as
document-space shapely polygons — the shape-side counterpart to
``svg_text.py``'s ``<text>`` extraction, feeding the same hatch/contour
pipeline (``outlines.GlyphOutline`` -> ``hatch.py`` -> ``render.py``).

Reuses ``svg_text.py``'s own tree-walking conventions (top-level-layer
numbering, transform accumulation, style/attribute inheritance) rather than
duplicating them, so a shape's ``layer_index`` lines up with the exact same
layer a ``<text>`` run in the same ``<g>`` would get.

Each matched element is handed to ``svgelements`` (already a dependency, see
outlines.py's use of it for matrix math) purely to flatten its own *local*
geometry — rect corners, circle/ellipse arcs, a path's curve/arc commands —
into polylines; the ancestor-transform chain is accumulated by hand (via
``svg_text._parse_transform``), exactly the way ``svg_text.py`` already does
for ``<text>``, rather than trusting ``svgelements``' own document-tree
transform handling — ``svgelements``' own document-level parse
(``SVG.parse``) happens to apply the same viewBox/width/height ->
document-px scaling ``svg_text.root_viewport_matrix`` does, but going
through ``svgelements`` for structure/layering as well would mean
re-deriving layer numbering and style inheritance a second, independent way
— reusing ``svg_text.py``'s already-correct implementation is both less code
and one less place for the two extractors to silently disagree.

A subpath is filled even if the source SVG never explicitly closed it (no
trailing ``Z``/``z``): per the SVG fill model, every subpath is treated as
implicitly closed for filling purposes regardless of how it's stroked — and
``shapely.Polygon`` already closes its input ring on construction, so no
explicit closing point needs adding here either.

**What counts as "filled"** (``_is_filled``): an element whose resolved
``fill`` (own ``style``/attribute, else inherited from an ancestor) is set
to anything other than ``none``. An element with no ``fill`` anywhere in its
ancestor chain is filled **only if it also has no stroke** there. That last
rule is a deliberate departure from strict SVG rendering, where ``fill``'s
initial value is black and a browser would paint an unstyled shape solid: in
practice an element that sets a stroke and never mentions fill (common in
hand-written and plotter-oriented SVGs, which often omit the ``fill="none"``
that Inkscape/Illustrator always write) is meant as a stroke-only outline,
and hatch-filling it would be actively wrong. A genuinely unstyled shape
(no fill *and* no stroke) is still treated as filled, matching what a
browser draws. ``<line>`` is never in ``_SHAPE_TAGS`` at all — it has no
fillable interior by definition — and ``<use>`` is skipped along with
everything under it, since this walk never resolves its href target.

Non-rendering containers (``defs``, ``symbol``, ``clipPath``, ``mask``,
``pattern``, ``marker``, ``metadata``, ``title``, ``desc``) and any subtree
whose own ``display`` resolves to ``none`` are skipped entirely — neither
their own shapes nor anything nested under them is extracted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import svgelements as se
from lxml import etree
from shapely.geometry.base import BaseGeometry

from .css import stylesheet_props
from .geometry import EVENODD, NONZERO, combine_contours
from .svg_text import _local_name, _parse_num, _parse_style, _parse_transform, _toplevel_layer_ids, root_viewport_matrix

_CURVE_STEPS = 8

_SHAPE_TAGS = {"rect", "circle", "ellipse", "polygon", "polyline", "path"}
"""Elements with a fillable interior. Deliberately excludes ``<line>`` (two
endpoints, no interior) and ``<use>`` (an instance of geometry defined
elsewhere, which this walk never resolves)."""

_NON_RENDERING_CONTAINERS = {"defs", "symbol", "clipPath", "mask", "pattern", "marker", "metadata", "title", "desc"}

_NUM_TOKEN_RE = re.compile(r"-?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?")


@dataclass
class ShapeRun:
    """`GlyphOutline.run` for a shape outline — duck-types as a `TextRun`
    for every consumer outside this module (see `outlines.GlyphOutline`'s
    docstring): just enough to group shapes by source layer
    (`layer_index`, numbered exactly like `svg_text.TextRun.layer_index`)
    and to describe them in the GUI's layer picker (`text`, always empty —
    `sketch.py` tells shape entries apart from text ones by their `run`'s
    type, not by an empty string, so this is never mistaken for a
    position-only empty `TextRun`)."""

    layer_index: int
    text: str = ""


def _own_prop(el, name: str) -> str | None:
    """One presentation property as set on `el` itself — never inherited —
    with `style="..."` winning over the same-named presentation attribute,
    per CSS. `None` means "not set here at all", which callers need to tell
    apart from an explicit value (see `_is_filled`).

    Deliberately not `svg_text._own_props`: that only surfaces attributes
    listed in its `_INHERITED_PROPS` (a text-shaping set — `fill` is in it,
    but `stroke` and `display` are not), so a `stroke="black"` *attribute*
    would be invisible to it while `style="stroke:black"` would not."""
    style = el.get("style")
    if style:
        parsed = _parse_style(style)
        if name in parsed:
            return parsed[name]
    sheet = stylesheet_props(el)
    if name in sheet:
        return sheet[name]
    return el.get(name)


def _is_none(value: str | None) -> bool:
    return value is not None and value.strip().lower() == "none"


def _is_hidden(el) -> bool:
    return _is_none(_own_prop(el, "display"))


def _is_filled(fill: str | None, stroke: str | None) -> bool:
    """Whether a shape with these *resolved* (own-else-inherited) fill and
    stroke values should be hatched — see the module docstring's
    "What counts as filled"."""
    if fill is not None:
        return not _is_none(fill)
    return stroke is None or _is_none(stroke)


def _points_from_attr(value: str | None) -> list[tuple[float, float]]:
    if not value:
        return []
    nums = [float(n) for n in _NUM_TOKEN_RE.findall(value)]
    return list(zip(nums[0::2], nums[1::2]))


def _shape_from_element(tag: str, el) -> se.Shape | None:
    """A local (untransformed, unscaled — literal attribute values as
    authored) `svgelements.Shape` for `el`, or None if it's degenerate
    (zero/negative size, too few points, unparseable `d`) — used only to
    flatten `el`'s own curve/arc geometry into polylines; positioning
    (the element's own `transform` plus every ancestor's) is applied
    separately, by `_walk`, the same way `svg_text.py` positions glyphs."""
    if tag == "rect":
        width = _parse_num(el.get("width")) or 0.0
        height = _parse_num(el.get("height")) or 0.0
        if width <= 0 or height <= 0:
            return None
        rx = _parse_num(el.get("rx"))
        ry = _parse_num(el.get("ry"))
        if rx is None:
            rx = ry
        if ry is None:
            ry = rx
        return se.Rect(
            x=_parse_num(el.get("x")) or 0.0,
            y=_parse_num(el.get("y")) or 0.0,
            width=width,
            height=height,
            rx=rx,
            ry=ry,
        )
    if tag == "circle":
        r = _parse_num(el.get("r")) or 0.0
        if r <= 0:
            return None
        return se.Circle(cx=_parse_num(el.get("cx")) or 0.0, cy=_parse_num(el.get("cy")) or 0.0, r=r)
    if tag == "ellipse":
        rx = _parse_num(el.get("rx"))
        ry = _parse_num(el.get("ry"))
        if rx is None and ry is None:
            return None
        rx = rx if rx is not None else ry
        ry = ry if ry is not None else rx
        if rx <= 0 or ry <= 0:
            return None
        return se.Ellipse(cx=_parse_num(el.get("cx")) or 0.0, cy=_parse_num(el.get("cy")) or 0.0, rx=rx, ry=ry)
    if tag in ("polygon", "polyline"):
        points = _points_from_attr(el.get("points"))
        if len(points) < 3:
            return None
        cls = se.Polygon if tag == "polygon" else se.Polyline
        return cls(points=points)
    if tag == "path":
        d = el.get("d")
        if not d or not d.strip():
            return None
        try:
            return se.Path(d=d)
        except (ValueError, IndexError):
            return None
    return None


def _flatten_shape(shape: se.Shape) -> list[list[tuple[float, float]]]:
    """Local-space contours (one per subpath), curves/arcs sampled at
    `_CURVE_STEPS` steps each — the shape-geometry equivalent of
    `outlines._FlatteningPen`."""
    subpaths: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    for seg in shape.segments():
        if isinstance(seg, se.Move):
            if len(current) >= 3:
                subpaths.append(current)
            current = [(seg.end.x, seg.end.y)]
        elif isinstance(seg, se.Close):
            if len(current) >= 3:
                subpaths.append(current)
            current = []
        elif isinstance(seg, se.Line):
            current.append((seg.end.x, seg.end.y))
        elif isinstance(seg, (se.QuadraticBezier, se.CubicBezier, se.Arc)):
            for i in range(1, _CURVE_STEPS + 1):
                p = seg.point(i / _CURVE_STEPS)
                current.append((p.x, p.y))
    if len(current) >= 3:
        subpaths.append(current)
    return subpaths


def _apply(x: float, y: float, transform: se.Matrix) -> tuple[float, float]:
    p = se.Point(x, y) * transform
    return (p.x, p.y)


def _hatchable_polygon(tag: str, el, transform: se.Matrix, fill_rule: str = NONZERO) -> BaseGeometry | None:
    """`el`'s filled interior as a document-space geometry, or None if it has
    none to speak of — degenerate dimensions, too few points, unparseable
    path data, or contours that collapse to zero area.

    The single source of truth for "is this element something we actually
    hatch", used by both `extract_shape_outlines` (to build the outline) and
    `hide_filled_shape_elements` (to decide whether hiding the original is
    matched by a replacement). Those two must agree exactly: hiding an
    element that produced no hatch geometry would silently drop content the
    source document actually renders."""
    shape = _shape_from_element(tag, el)
    if shape is None:
        return None
    contours = [[_apply(x, y, transform) for x, y in contour] for contour in _flatten_shape(shape)]
    polygon = combine_contours(contours, fill_rule)
    if polygon is None or polygon.is_empty:
        return None
    return polygon


def _walk(
    el, transform: se.Matrix, fill: str | None, stroke: str | None, layer_index: int, visit, fill_rule: str = NONZERO
) -> None:
    """Recursive tree walk shared by `extract_shape_outlines` and
    `hide_filled_shape_elements` — the two need the exact same "is this
    element a hatchable shape" eligibility logic (skip hidden/non-rendering
    subtrees, resolve inherited fill/stroke, match `_SHAPE_TAGS`), just
    different things done with each match (`visit(tag, el, node_transform,
    layer_index, fill_rule)`): build a polygon, or set `display:none` in
    place. ``fill-rule`` is inherited like fill, defaulting to SVG's own
    ``nonzero``.

    `fill`/`stroke` are the values inherited from `el`'s ancestors (None
    where an ancestor never set one), which `el`'s own `style`/attribute
    overrides for itself and everything below it."""
    if _is_hidden(el):
        return
    tag = _local_name(el.tag)
    if tag in _NON_RENDERING_CONTAINERS or tag == "text":
        return

    node_transform = _parse_transform(el.get("transform")) * transform
    own_fill = _own_prop(el, "fill")
    own_stroke = _own_prop(el, "stroke")
    node_fill = own_fill if own_fill is not None else fill
    node_stroke = own_stroke if own_stroke is not None else stroke
    own_rule = (_own_prop(el, "fill-rule") or "").strip().lower()
    node_rule = own_rule if own_rule in (NONZERO, EVENODD) else fill_rule

    if tag in _SHAPE_TAGS and _is_filled(node_fill, node_stroke):
        visit(tag, el, node_transform, layer_index, node_rule)

    # <use> instances its href target, which this walk never resolves (its
    # own direct children, if any, aren't rendered content either) — so
    # there's nothing under it worth recursing into.
    if tag != "use":
        for child in el:
            _walk(child, node_transform, node_fill, node_stroke, layer_index, visit, node_rule)


def extract_shape_outlines(svg_path: str):
    """Returns one `outlines.GlyphOutline` per closed, filled shape found in
    `svg_path` (see module docstring for exactly which elements count),
    ready to append onto the list `outlines.extract_outlines`/
    `pipeline.extract_all_outlines` builds for `<text>` glyphs — both flow
    through the same hatch/contour/layer-picker pipeline from there on."""
    from .outlines import GlyphOutline

    root = etree.parse(svg_path).getroot()
    viewport_matrix, _width, _height = root_viewport_matrix(root)
    layer_ids = _toplevel_layer_ids(root)

    raw: list[tuple[BaseGeometry, int]] = []

    def visit(tag, el, transform, layer_index, fill_rule) -> None:
        polygon = _hatchable_polygon(tag, el, transform, fill_rule)
        if polygon is not None:
            raw.append((polygon, layer_index))

    for i, child in enumerate(root):
        _walk(child, viewport_matrix, None, None, layer_ids[i], visit)

    return [
        GlyphOutline(run=ShapeRun(layer_index=layer_index), polygon=polygon, shaped_run=None, shaped_glyph=None)
        for polygon, layer_index in raw
    ]


def filled_shape_elements(root: etree._Element, include_layer=None) -> list[etree._Element]:
    """Every element ``extract_shape_outlines`` would actually produce hatch
    geometry for, found by re-running that same eligibility walk directly
    against ``root``.

    Goes through ``_hatchable_polygon``, not just the tag/fill test, so an
    element that looks eligible but yields no geometry (unparseable ``d``,
    zero-size ``rect``, a ``<polyline>`` with two points) is left out rather
    than removed or hidden with nothing put in its place.

    Independent of any previously extracted ``ShapeRun``/polygon: ``compose.py``
    parses its own fresh copy of the source tree, so there's no element
    identity to carry over — re-deriving the same eligible set against
    whichever tree the caller hands over sidesteps that. Seeded with the
    identity matrix rather than ``root_viewport_matrix``: the only thing the
    transform affects here is where the polygon lands, not whether there is
    one.

    ``include_layer``, if given, is called with each top-level layer id and
    limits the result to the layers it returns true for."""
    layer_ids = _toplevel_layer_ids(root)
    found: list[etree._Element] = []

    def visit(tag, el, transform, layer_index, fill_rule) -> None:
        if include_layer is not None and not include_layer(layer_index):
            return
        if _hatchable_polygon(tag, el, transform, fill_rule) is not None:
            found.append(el)

    for i, child in enumerate(root):
        _walk(child, se.Matrix(), None, None, layer_ids[i], visit)
    return found


def hide_filled_shape_elements(root: etree._Element, include_layer=None) -> None:
    """Sets ``display:none`` in place on every element
    :func:`filled_shape_elements` returns — the preview's way of taking a
    replaced shape out of view while keeping it available to show again."""
    from .svg_output import set_display_none

    for el in filled_shape_elements(root, include_layer):
        set_display_none(el)

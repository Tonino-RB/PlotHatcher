"""Compose the final output SVG by replacing the text and filled shapes of
chosen layers, in place, on an otherwise untouched copy of the original
document tree.

Unlike the vpype-based path in layers.py/svg_output.py (used for hidden-line
removal and the vsketch GUI — vpype can only carry line geometry), this
never runs the source SVG through vpype's own reader/writer. Every element
the original author wrote — gradients, clip-paths, nested groups,
per-element styling, the document's own layer structure and labels — is
carried through unchanged, except in the layers chosen for hatching
(``layers``; all layers with text or a fillable shape when not given):

1. Their ``<text>`` elements, and the closed, filled non-text shapes hatched
   here (``<rect>``/``<circle>``/``<ellipse>``/``<polygon>``/``<polyline>``/
   ``<path>`` — see ``shapes.py``), are removed. Everything else in those
   layers — stroke-only lines, images, open paths — stays where it was.
2. The hatch geometry goes into that same layer, as a ``<g>`` appended to
   it, so the layer keeps its name, position and id: it is *replaced*, not
   duplicated. With ``contour_separate_layer`` the outlines go on a new
   top-level "<label> contour" layer right after it, since plotter software
   changes pens per top-level layer. A layer made only of bare top-level
   elements (no ``<g>`` to hold the hatching) gets a "<label> hatched" layer
   in their place.

Layers that aren't chosen are not touched at all.

The hatch/contour geometry itself comes from outlines.py -> hatch.py ->
render.py via ``layers.add_text_hatched_layers``, in a throwaway
single-layer-worth-of-content vpype.Document whose layers are written out as
``<g>`` groups the way ``vpype.write_svg`` would write them (see
``_layer_group_bytes``). Their coordinates are "document px", the space
extract_outlines places glyphs in (see svg_text.root_viewport_matrix), so
each grafted ``<g>`` carries a ``transform`` undoing the viewBox mapping and
the host layer's own transform, keeping the new geometry exactly where the
text it replaces was.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import vpype
from lxml import etree

from .layers import add_text_hatched_layers
from .outlines import GlyphOutline
from .render import RenderMode, RenderParams
from .shapes import filled_shape_elements
from .svg_output import set_display_none
from .svg_text import (
    _INKSCAPE_LABEL,
    _local_name,
    _parse_transform,
    root_viewport_matrix,
    toplevel_layer_ids,
    toplevel_layer_labels,
)

__all__ = ["compose_svg_string", "compose_svg", "hide_replaced_originals", "replaced_originals", "refuse_input_overwrite"]


def refuse_input_overwrite(input_svg_path: str, output_svg_path: str) -> None:
    """Guard every "SVG in, SVG out" entry point shares: the input is re-read
    (and, in ``pipeline``'s occulted path, read a second time by vpype)
    while the output is being written, so overwriting it in place would
    truncate the source out from under the pipeline."""
    if Path(input_svg_path).resolve() == Path(output_svg_path).resolve():
        raise ValueError(
            f"Refusing to write output over the input file ({input_svg_path}) — "
            "choose a different output path."
        )


def replaced_originals(
    root: etree._Element,
    render_params: RenderParams,
    layer_render_params: dict[int, RenderParams] | None = None,
    layers: set[int] | None = None,
) -> list[etree._Element]:
    """Every original element the hatching replaces, on ``layers`` (all
    layers when ``None``): each ``<text>``, plus the filled shapes on layers
    rendered in HATCH mode. SINGLELINE mode only substitutes text glyphs and
    draws nothing for a shape, so a shape on such a layer stays — removing
    it would drop it from the output with nothing drawn in its place."""
    overrides = layer_render_params or {}
    chosen = (lambda lid: True) if layers is None else (lambda lid: lid in layers)
    found: list[etree._Element] = []
    for child, lid in zip(root, toplevel_layer_ids(root)):
        if chosen(lid):
            found.extend(el for el in child.iter() if _local_name(el.tag) == "text")
    found.extend(
        filled_shape_elements(
            root, include_layer=lambda lid: chosen(lid) and overrides.get(lid, render_params).mode == RenderMode.HATCH
        )
    )
    return found


def hide_replaced_originals(
    root: etree._Element,
    render_params: RenderParams,
    layer_render_params: dict[int, RenderParams] | None = None,
    layers: set[int] | None = None,
) -> None:
    """``display:none`` on every element :func:`replaced_originals` finds —
    what the preview does instead of removing them, so they can be shown
    again for comparison."""
    for el in replaced_originals(root, render_params, layer_render_params, layers):
        set_display_none(el)


def _remove(el: etree._Element) -> None:
    """Removes ``el`` but keeps the whitespace that followed it."""
    parent = el.getparent()
    if parent is None:
        return
    if el.tail:
        previous = el.getprevious()
        if previous is not None:
            previous.tail = (previous.tail or "") + el.tail
        else:
            parent.text = (parent.text or "") + el.tail
    parent.remove(el)


def _identity(matrix) -> bool:
    return (matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f) == (1, 0, 0, 1, 0, 0)


def _matrix_transform_attr(matrix) -> str | None:
    """``matrix``'s inverse as an SVG ``transform`` value, or ``None`` if
    it's the identity (no viewBox, or a viewBox that already matches
    document-px 1:1) — in which case grafted geometry needs no correction at
    all and adding a no-op ``transform="matrix(1,0,0,1,0,0)"`` would just be
    clutter."""
    if _identity(matrix):
        return None
    inv = ~matrix
    return f"matrix({inv.a},{inv.b},{inv.c},{inv.d},{inv.e},{inv.f})"


def _unique_id(used_ids: set[str], base: str) -> str:
    if base not in used_ids:
        used_ids.add(base)
        return base
    n = 2
    while f"{base}-{n}" in used_ids:
        n += 1
    candidate = f"{base}-{n}"
    used_ids.add(candidate)
    return candidate


def fragment_cache_key(layer_id: int, params: RenderParams) -> tuple:
    """Everything one source layer's serialized hatched/contour groups
    depend on, given the same glyph outlines: its id and every resolved
    setting (colour and stroke order included, which the per-glyph render
    cache deliberately leaves out)."""
    return (layer_id, dataclasses.astuple(params))


_SVG_NS = "http://www.w3.org/2000/svg"
_INKSCAPE_NS = "http://www.inkscape.org/namespaces/inkscape"


def _fmt(values: np.ndarray) -> list[str]:
    """Coordinates to 3 decimals (0.26 microns at 96 dpi, far below any
    plotter's resolution), trailing zeros dropped."""
    return [f"{v:.3f}".rstrip("0").rstrip(".") for v in values.tolist()]


def _layer_group_bytes(lc: vpype.LineCollection, color_index: int) -> bytes:
    """One vpype layer as the ``<g>`` ``vpype.write_svg`` would write for it
    — same attributes, default colour cycle and ``line``/``polygon``/
    ``polyline`` choice — built directly instead. vpype's writer goes through
    svgwrite, one Python object and formatting call per point, and was ~75%
    of the time a redraw took once the geometry itself was cached."""
    if lc.property_exists(vpype.METADATA_FIELD_COLOR):
        color = vpype.Color(lc.property(vpype.METADATA_FIELD_COLOR))
    else:
        scheme = vpype.METADATA_DEFAULT_COLOR_SCHEME
        color = scheme[color_index % len(scheme)]
    attrs = [f'fill="none" stroke="{color.as_rgb_hex()}"']
    if color.alpha < 255:
        attrs.append(f'stroke-opacity="{color.alpha / 255:.3f}"')
    if lc.property_exists(vpype.METADATA_FIELD_PEN_WIDTH):
        attrs.append(f'stroke-width="{float(lc.property(vpype.METADATA_FIELD_PEN_WIDTH)):.4f}"')
    parts = [f'<g xmlns="{_SVG_NS}" xmlns:inkscape="{_INKSCAPE_NS}" inkscape:groupmode="layer" style="display:inline" {" ".join(attrs)}>']
    for line in lc:
        if len(line) <= 1:
            continue
        xs, ys = _fmt(line.real), _fmt(line.imag)
        if len(line) == 2:
            parts.append(f'<line x1="{xs[0]}" y1="{ys[0]}" x2="{xs[1]}" y2="{ys[1]}"/>')
            continue
        closed = line[0] == line[-1]
        count = len(line) - 1 if closed else len(line)
        points = " ".join(f"{x},{y}" for x, y in zip(xs[:count], ys[:count]))
        parts.append(f'<{"polygon" if closed else "polyline"} points="{points}"/>')
    parts.append("</g>")
    return "".join(parts).encode("utf-8")


def _build_layer_fragment(
    glyph_outlines: list[GlyphOutline],
    render_params: RenderParams,
    *,
    overrides: dict[int, RenderParams] | None,
    render_cache: dict[tuple, tuple] | None,
) -> tuple[bytes | None, bytes | None]:
    """Renders one source layer's worth of glyphs through the existing
    hatch/contour pipeline and returns the resulting ``<g>`` element(s)
    (hatched, contour-or-None) serialized — ready to be parsed and
    re-parented wherever the caller likes (see :func:`_layer_group_bytes`
    for the format). Coordinates are left in document px; the caller adds
    whatever ``transform`` maps them onto the original's viewBox. Returned
    as bytes so a caller can cache them, and so every caller re-parses the
    same bytes: output is identical whether or not it came from a cache."""
    doc = vpype.Document()
    _text_id, hatched_id, contour_id = add_text_hatched_layers(
        doc,
        glyph_outlines,
        render_params,
        overrides=overrides,
        render_cache=render_cache,
        include_text_layer=False,
    )
    # The colour cycle runs over the layers in id order, as in vpype's writer.
    order = sorted(doc.layers)
    hatched = _layer_group_bytes(doc.layers[hatched_id], order.index(hatched_id))
    contour = _layer_group_bytes(doc.layers[contour_id], order.index(contour_id)) if contour_id is not None else None
    return hatched, contour


_GROUPMODE = f"{{{_INKSCAPE_NS}}}groupmode"


def _finalize_layer_group(
    el: etree._Element, used_ids: set[str], base_id: str, label: str, transform: str | None, *, layer: bool = True
) -> None:
    """Names a grafted group. ``layer=False`` makes it a plain group inside
    its host layer rather than a (sub)layer of its own."""
    el.set("id", _unique_id(used_ids, base_id))
    el.set(_INKSCAPE_LABEL, label)
    if not layer:
        el.attrib.pop(_GROUPMODE, None)
    if transform:
        el.set("transform", transform)
    title = etree.Element("title")
    title.text = label
    el.insert(0, title)


def compose_svg(
    input_svg_path: str,
    glyph_outlines: list[GlyphOutline],
    render_params: RenderParams,
    *,
    layer_render_params: dict[int, RenderParams] | None = None,
    render_cache: dict[tuple, tuple] | None = None,
    remove_originals: bool = True,
    fragment_cache: dict | None = None,
    layers: set[int] | None = None,
) -> etree._Element:
    """Returns the fully composed output document root (see module
    docstring). ``glyph_outlines`` are bucketed by ``run.layer_index``
    (which of the source SVG's own top-level layers each came from — see
    ``svg_text.toplevel_layer_ids``); each chosen bucket is rendered with
    ``layer_render_params``'s entry for that layer id if present, else
    ``render_params``.

    ``layers`` chooses which source layers are hatched and replaced; the rest
    pass through untouched. ``None`` means every layer with text or a
    fillable shape (what the CLI does). ``remove_originals=False`` leaves the
    replaced originals in the tree, for a caller that hides them instead
    (the browser preview, which can show them again).

    ``fragment_cache``, if given, keeps each layer's serialized groups by
    :func:`fragment_cache_key` (and is filled in place): a redraw then only
    re-serializes the layers whose settings changed. Only valid across
    calls sharing the same ``glyph_outlines``, like ``render_cache``."""
    root = etree.parse(input_svg_path).getroot()
    layer_render_params = layer_render_params or {}

    by_layer: dict[int, list[GlyphOutline]] = {}
    for glyph in glyph_outlines:
        if layers is None or glyph.run.layer_index in layers:
            by_layer.setdefault(glyph.run.layer_index, []).append(glyph)

    # Found before anything is grafted, so nothing new is mistaken for one.
    originals = replaced_originals(root, render_params, layer_render_params, set(by_layer)) if remove_originals else []

    viewport_matrix, _width, _height = root_viewport_matrix(root)
    root_transform = _matrix_transform_attr(viewport_matrix)
    layer_ids = toplevel_layer_ids(root)
    labels = toplevel_layer_labels(root)
    # The layer's last top-level <g> hosts its hatching; a layer made only of
    # bare elements has none, and gets a new layer after its last element.
    hosts: dict[int, etree._Element] = {}
    last_element: dict[int, etree._Element] = {}
    for child, lid in zip(root, layer_ids):
        last_element[lid] = child
        if _local_name(child.tag) == "g":
            hosts[lid] = child

    used_ids = {el.get("id") for el in root.iter() if el.get("id")}

    for layer_id in sorted(by_layer):
        params = layer_render_params.get(layer_id, render_params)
        key = fragment_cache_key(layer_id, params)
        fragments = fragment_cache.get(key) if fragment_cache is not None else None
        if fragments is None:
            fragments = _build_layer_fragment(by_layer[layer_id], params, overrides=None, render_cache=render_cache)
            if fragment_cache is not None:
                fragment_cache[key] = fragments
        hatched_el, contour_el = (etree.fromstring(f) if f is not None else None for f in fragments)
        label = labels.get(layer_id, f"layer {layer_id}")
        host = hosts.get(layer_id)
        anchor = host if host is not None else last_element[layer_id]
        pos = root.index(anchor) + 1

        if hatched_el is not None:
            base_id = f"fonthatch-hatched-{layer_id}"
            if host is not None:
                # Inside the host layer: undo its own transform as well as the
                # viewBox mapping, since its transform now applies on top.
                inner = _parse_transform(host.get("transform")) * viewport_matrix
                _finalize_layer_group(hatched_el, used_ids, base_id, f"{label} hatching", _matrix_transform_attr(inner), layer=False)
                host.append(hatched_el)
            else:
                _finalize_layer_group(hatched_el, used_ids, base_id, f"{label} hatched", root_transform)
                root.insert(pos, hatched_el)
                pos += 1
        if contour_el is not None:
            _finalize_layer_group(contour_el, used_ids, f"fonthatch-contour-{layer_id}", f"{label} contour", root_transform)
            root.insert(pos, contour_el)

    for el in originals:
        _remove(el)
    return root


def compose_svg_string(
    input_svg_path: str,
    glyph_outlines: list[GlyphOutline],
    render_params: RenderParams,
    *,
    layer_render_params: dict[int, RenderParams] | None = None,
    render_cache: dict[tuple, tuple] | None = None,
    remove_originals: bool = True,
    layers: set[int] | None = None,
) -> str:
    root = compose_svg(
        input_svg_path,
        glyph_outlines,
        render_params,
        layer_render_params=layer_render_params,
        render_cache=render_cache,
        remove_originals=remove_originals,
        layers=layers,
    )
    return etree.tostring(root, xml_declaration=True, encoding="utf-8", standalone=False).decode("utf-8")


def compose_svg_to_file(
    input_svg_path: str,
    output_svg_path: str,
    glyph_outlines: list[GlyphOutline],
    render_params: RenderParams,
    *,
    layer_render_params: dict[int, RenderParams] | None = None,
    render_cache: dict[tuple, tuple] | None = None,
    remove_originals: bool = True,
    layers: set[int] | None = None,
) -> None:
    refuse_input_overwrite(input_svg_path, output_svg_path)
    svg_text = compose_svg_string(
        input_svg_path,
        glyph_outlines,
        render_params,
        layer_render_params=layer_render_params,
        render_cache=render_cache,
        remove_originals=remove_originals,
        layers=layers,
    )
    with open(output_svg_path, "w", encoding="utf-8") as f:
        f.write(svg_text)

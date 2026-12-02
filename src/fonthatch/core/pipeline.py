"""End-to-end orchestration: SVG in -> original document + hatched layers -> SVG out.

Two ways out, picked by whether hidden-line removal is asked for: `compose.py`
grafts the new layers onto the original markup and changes nothing else,
while `_occulted_svg_string` goes through vpype's own reader/writer because
occlusion has to cut geometry that the passthrough route never turns into
geometry at all. See that function for the trade-off."""

from __future__ import annotations

from .compose import compose_svg_string, refuse_input_overwrite
from .compose import compose_svg_to_file as _compose_svg_to_file
from .hatch import HatchParams
from .layers import build_document_per_layer
from .occlusion import OccultParams, apply_occlusion
from .outlines import GlyphOutline, extract_outlines
from .render import RenderMode, RenderParams
from .shaping import shape_block
from .shapes import extract_shape_outlines
from .svg_output import render_svg
from .svg_text import extract_text_blocks


def extract_glyph_outlines(input_svg_path: str) -> list[GlyphOutline]:
    """Every `<text>` glyph in `input_svg_path`, as a hatchable outline.
    Text-only, deliberately: this is what `cli.vpype_plugin` uses, and a
    `vpype read` pipeline already reads non-text shapes as ordinary line
    geometry into the document on its own (unlike `<text>`, which it skips
    entirely — see `layers.py`'s module docstring) — adding a *second*,
    hatched copy of the same shape on top, with no way to hide the first,
    would double-plot it. See `extract_all_outlines` for the text-and-shapes
    combination used by the standalone CLI/library and the GUI, both of
    which go through `compose.py`, which hides each original in place."""
    outlines: list[GlyphOutline] = []
    for block in extract_text_blocks(input_svg_path):
        outlines.extend(extract_outlines(shape_block(block)))
    return outlines


def extract_all_outlines(input_svg_path: str) -> list[GlyphOutline]:
    """Every hatchable outline in `input_svg_path`: `extract_glyph_outlines`'s
    `<text>` glyphs, plus one per closed, filled non-text shape (see
    `shapes.py`). Both flow through the rest of the pipeline (layer
    grouping, hatch/contour rendering, the GUI's layer picker) identically
    from here on, since a shape outline's `run` (a `shapes.ShapeRun`)
    duck-types as the `TextRun` the rest of the pipeline expects (see
    `outlines.GlyphOutline`). Only safe where the original is hidden once
    hatched — see `extract_glyph_outlines`'s docstring for why the vpype
    plugin uses that one instead of this one."""
    outlines = extract_glyph_outlines(input_svg_path)
    outlines.extend(extract_shape_outlines(input_svg_path))
    return outlines


def _normalize_params(params: RenderParams | HatchParams) -> RenderParams:
    if isinstance(params, HatchParams):
        return RenderParams(mode=RenderMode.HATCH, hatch=params)
    return params


def _occulted_svg_string(
    input_svg_path: str,
    glyph_outlines: list[GlyphOutline],
    render_params: RenderParams,
    occult_params: OccultParams,
    *,
    layer_render_params: dict[int, RenderParams] | None = None,
) -> str:
    """What `process_svg_to_string` returns instead of `compose.py`'s output
    once hidden-line removal is switched on.

    Occlusion cuts geometry, and there is nothing to cut in a document whose
    original elements are carried through as the untouched markup their
    author wrote — a ``<path>`` with a gradient fill is not a set of
    plottable strokes until something turns it into one. So ``--occult``
    swaps `compose.py`'s graft-onto-the-original approach for the vpype
    document `layers.build_document_per_layer` builds (the same one the GUI
    previews), where every last thing in the file *is* line geometry and can
    therefore be occulted. The trade is real and one-way: gradients, fills,
    nested groups and per-element styling do not survive it, only the lines
    a pen would actually draw.

    The "text" layer — the glyph outlines — is the occlusion mask and is
    written hidden, exactly as `compose.py` hides the original ``<text>``."""
    document, text_id, _layer_ids = build_document_per_layer(
        input_svg_path, glyph_outlines, render_params, layer_render_params=layer_render_params, label_layers=True
    )
    document = apply_occlusion(document, occult_params, mask_layer_ids=(text_id,))
    return render_svg(document, hidden_layer_ids=[text_id])


def process_svg_to_string(
    input_svg_path: str,
    params: RenderParams | HatchParams,
    *,
    layer_render_params: dict[int, RenderParams] | None = None,
    occult_params: OccultParams | None = None,
) -> str:
    render_params = _normalize_params(params)
    glyph_outlines = extract_all_outlines(input_svg_path)
    if occult_params is not None and occult_params.enabled:
        return _occulted_svg_string(
            input_svg_path,
            glyph_outlines,
            render_params,
            occult_params,
            layer_render_params=layer_render_params,
        )
    return compose_svg_string(input_svg_path, glyph_outlines, render_params, layer_render_params=layer_render_params)


def process_svg(
    input_svg_path: str,
    output_svg_path: str,
    params: RenderParams | HatchParams,
    *,
    layer_render_params: dict[int, RenderParams] | None = None,
    occult_params: OccultParams | None = None,
) -> None:
    render_params = _normalize_params(params)
    glyph_outlines = extract_all_outlines(input_svg_path)
    if occult_params is not None and occult_params.enabled:
        refuse_input_overwrite(input_svg_path, output_svg_path)
        svg_text = _occulted_svg_string(
            input_svg_path,
            glyph_outlines,
            render_params,
            occult_params,
            layer_render_params=layer_render_params,
        )
        with open(output_svg_path, "w", encoding="utf-8") as f:
            f.write(svg_text)
        return
    _compose_svg_to_file(
        input_svg_path, output_svg_path, glyph_outlines, render_params, layer_render_params=layer_render_params
    )

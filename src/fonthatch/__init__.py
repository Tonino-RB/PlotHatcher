"""fonthatch: turn SVG text (and closed, filled shapes) into pen-plotter
hatch-filled outlines.

Given an SVG, the original document — every group and layer — is read and
written back unchanged, except that in each top-level layer with text or a
closed, filled non-text shape (``<rect>``/``<circle>``/``<ellipse>``/
``<polygon>``/``<polyline>``/``<path>`` — see ``core.shapes``) those
elements are replaced, in that same layer, by pen strokes: each glyph/shape
keeps its outline while its interior is filled with a plotter-style hatch
pattern. Everything else in the layer stays where it was.

    from fonthatch import process_svg, HatchParams, FillType

    process_svg("in.svg", "out.svg", HatchParams(fill_type=FillType.SPIRALING, pen_width=0.35))

``OccultParams`` switches on hidden-line removal, so the text hides whatever
is drawn behind it — at the cost of the untouched-original passthrough above,
since only line geometry can be cut (see ``core.occlusion``)::

    from fonthatch import process_svg, OccultParams

    process_svg("in.svg", "out.svg", HatchParams(), occult_params=OccultParams(enabled=True))
"""

from importlib import import_module

# Exported names resolve on first use: the pipeline pulls in matplotlib's
# font manager, whose import scans every installed font (~11 s the first
# time on a Mac). Loading it lazily lets the desktop app put its window up
# before that happens, and keeps ``import fonthatch.<submodule>`` cheap.
_EXPORTS = {
    "FillType": "fonthatch.core.hatch",
    "HatchParams": "fonthatch.core.hatch",
    "hatch_polygon": "fonthatch.core.hatch",
    "RenderMode": "fonthatch.core.render",
    "RenderParams": "fonthatch.core.render",
    "OccultParams": "fonthatch.core.occlusion",
    "process_svg": "fonthatch.core.pipeline",
    "process_svg_to_string": "fonthatch.core.pipeline",
    "extract_glyph_outlines": "fonthatch.core.pipeline",
    "extract_all_outlines": "fonthatch.core.pipeline",
}


def __getattr__(name: str):
    if name == "HERSHEY_FONT_NAMES":
        # Hershey font names, '*'-suffixed where accented glyphs (à/è/é/ë/ù/ç,
        # upper and lower case) are available — see
        # fonthatch.core.accents.unmark_font_name.
        value = import_module("fonthatch.core.accents").marked_font_names()
    elif name in _EXPORTS:
        value = getattr(import_module(_EXPORTS[name]), name)
    else:
        raise AttributeError(f"module 'fonthatch' has no attribute {name!r}")
    globals()[name] = value
    return value


__all__ = [*_EXPORTS, "HERSHEY_FONT_NAMES"]

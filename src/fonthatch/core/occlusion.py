"""Hidden-line removal: let the text hide whatever is drawn behind it.

The cutting itself is done by the `occult <https://github.com/LoicGoulefert/occult>`_
vpype plugin (``vpype-occult``), not by anything here — this module only
decides *what* it is handed and in *what order*. occult's rule is simple:
every **closed** path in the document is treated as a filled polygon, and
any line drawn *before* it that falls inside gets trimmed away.

fonthatch's own "text" layer is exactly such a set of closed paths — it
holds each glyph's true outline (``layers.add_text_hatched_layers``) and is
added *after* the source artwork but *before* the "hatched"/"contour"
layers. That ordering is the whole trick: the glyph outlines occult the
artwork behind them, while the hatch fill drawn *into* those same glyphs
comes later and survives untouched.

Which makes layer order load-bearing, and occult reads it off the layer
*ids* (it walks ``sorted(document.ids())``). Those ids are not a draw order:
``vpype.read_multilayer_svg`` takes each one from the first group of digits
in the layer's ``inkscape:label``/``id``, and skips empty layers entirely —
so a file whose layers are labelled "Layer 1"/"Layer 5" is read as ids 1 and
5, and ``Document.free_id()`` then hands fonthatch id **2** for its text
layer, which would sort *before* layer 5 and quietly fail to occult it.
:func:`apply_occlusion` therefore renumbers the document into its real draw
order (``Document.layers``' insertion order, which is source-document order
coming out of vpype's reader) before calling occult, and puts the original
ids back afterwards.

Layer *grouping* matters as much as layer order. occult occults layer by
layer unless told otherwise, which here would remove nothing at all — the
glyph outlines doing the occulting are on a layer of their own, separate
from every bit of artwork they sit on top of. So ``--occult`` on its own
occults *across* layers, where occult's own CLI would leave every flag off;
see :attr:`OccultParams.effective_across_layers`.

Two things to know about the result:

- occult has no notion of holes: every closed path is solid on its own, so a
  glyph's counters (the middle of "o", "e", "a") knock the background out
  along with the rest of the glyph rather than letting it show through.
- Only *line* geometry can be occulted at all. That is why ``--occult``
  makes the standalone CLI write through vpype's own reader/writer instead
  of the untouched-passthrough composer (see ``compose.py``): there is no
  way to cut a stroke out of an original ``<path>`` while also leaving that
  ``<path>`` exactly as its author wrote it.
"""

from __future__ import annotations

import inspect
from collections.abc import Iterable
from dataclasses import dataclass

import vpype
from shapely.geometry import LineString
from shapely.strtree import STRtree

__all__ = [
    "OccultParams",
    "OccultUnavailable",
    "OCCULTED_LAYER_NAME",
    "DEFAULT_TOLERANCE",
    "apply_occlusion",
    "occult_available",
]

OCCULTED_LAYER_NAME = "occulted"
"""Name given to the extra layer ``keep_occulted`` produces. occult itself
adds it via ``Document.free_id()`` and leaves it nameless; naming it here is
what lets the rest of fonthatch (the SVG writers, the GUI's layer list) tell
it apart from a source layer."""

DEFAULT_TOLERANCE = vpype.convert_length("0.01mm")
"""occult's own default: how far a path's end may sit from its start and
still count as closed (i.e. as an occluder). Glyph outlines come out of
shapely with their first and last point exactly equal, so this only ever
matters for the source artwork's own paths."""

_INSTALL_HINT = (
    "hidden-line removal needs the `occult` vpype plugin — install it with `pip install vpype-occult`."
)


class OccultUnavailable(RuntimeError):
    """Raised by :func:`apply_occlusion` when ``vpype-occult`` isn't installed."""


@dataclass
class OccultParams:
    """The ``--occult`` switch plus the three occult flags fonthatch passes
    through (``-i``/``-a``/``-k``). occult's remaining options are left at
    their defaults: ``-l/--layer`` because the whole point is to occult the
    document as a whole, and ``-r/--reverse`` because fonthatch already
    controls the draw order the reversal would be applied to."""

    enabled: bool = False
    ignore_layers: bool = False
    across_layers: bool = False
    keep_occulted: bool = False
    tolerance: float = DEFAULT_TOLERANCE

    @property
    def effective_across_layers(self) -> bool:
        """occult defaults to occulting layer by layer, which here would
        remove nothing at all: the glyph outlines doing the occulting are on
        a layer of their own, separate from every bit of artwork they sit on
        top of. Cross-layer occlusion is therefore the *default* for
        fonthatch (unlike in occult's own CLI, where every flag is off) —
        ``-a`` states it explicitly, and ``-i``/``--ignore-layers`` is how to
        widen it, dropping layer boundaries entirely so that shapes also
        occult whatever they overlap on their *own* layer.

        Cross-layer is the narrower of the two, and the right default here:
        it gets the text hiding the artwork behind it — which is the whole
        point — while leaving the source layers' own internal overlaps
        exactly as their author drew them. Passing both flags is occult's own
        documented "across wins" case."""
        return self.across_layers or not self.ignore_layers


def _occult_function():
    """occult's ``occult()`` implementation, unwrapped.

    ``occult.occult.occult`` is a ``click.Command``, and its ``.callback`` is
    not the function either: ``@vpype_cli.global_processor`` replaces it with
    a wrapper that returns a *deferred* pipeline step bound to a
    ``vpype_cli.State``, which is machinery only a running ``vpype``
    invocation has. The wrapper is built with ``functools.update_wrapper``
    though, so the real ``occult(document, tolerance, layer, ...) ->
    Document`` is reachable through the standard ``__wrapped__`` chain."""
    from occult.occult import occult as occult_command

    return inspect.unwrap(occult_command.callback)


def occult_available() -> bool:
    """Whether ``vpype-occult`` can be imported — for callers that want to
    grey out or warn about the option ahead of time rather than let
    :func:`apply_occlusion` raise."""
    try:
        _occult_function()
    except ImportError:
        return False
    return True


def _renumber(document: vpype.Document, mapping: dict[int, int]) -> vpype.Document:
    """A copy of `document` with every layer id remapped through `mapping`
    (which must be injective). Layer content and metadata — name, color, pen
    width — ride along; so does the document's own metadata and page size."""
    out = vpype.Document(metadata=document.metadata, page_size=document.page_size)
    for layer_id, lc in document.layers.items():
        out.add(lc, layer_id=mapping[layer_id], with_metadata=True)
    return out


def _mask_debris(lines: list[LineString], mask_lines: list[LineString], eps: float) -> list[bool]:
    """For each of `lines`, whether it runs along one of `mask_lines` (within
    `eps`) rather than being a genuine piece of removed artwork.

    Buffers only the one or two mask lines the R-tree says are anywhere near
    a given segment, never the whole mask at once: a page of text is
    thousands of glyph rings, and unioning that into a single buffered zone
    costs far more than the handful of containment tests it would save."""
    if not lines or not mask_lines:
        return [False] * len(lines)
    tree = STRtree(mask_lines)
    out = []
    for line in lines:
        candidates = tree.query(line, predicate="dwithin", distance=eps)
        out.append(any(line.covered_by(mask_lines[i].buffer(eps)) for i in candidates))
    return out


def apply_occlusion(
    document: vpype.Document, params: OccultParams, *, mask_layer_ids: Iterable[int] = ()
) -> vpype.Document:
    """`document` with everything hidden behind a closed path removed, per
    `params` — or `document` itself, untouched, when ``params.enabled`` is
    false (so callers can pass this through unconditionally).

    The returned Document keeps every layer's original id, name, color and
    pen width. With ``keep_occulted``, the removed segments come back on one
    extra layer named :data:`OCCULTED_LAYER_NAME`, id'd above every layer the
    input had.

    ``mask_layer_ids`` names layers that occult but are themselves put back
    exactly as they came in — fonthatch's "text" layer, in practice. It is
    the glyph outlines standing in for the document's own ``<text>``, and it
    is never plotted (the writers give it ``display:none``); it is only in
    the document at all so there is something closed for occult to occlude
    *with*. Left unprotected it gets chewed up like any other geometry — the
    contour ring fonthatch draws just inside each glyph is itself a closed
    path, drawn later, so it eats every counter ("o", "e", "a") off the
    mask — which would show as mangled outlines wherever that layer *is*
    displayed (the GUI's "show original") and would fill ``keep_occulted``'s
    layer with ghost counters that were never really hidden by anything.

    Raises :class:`OccultUnavailable` if ``vpype-occult`` isn't installed.
    """
    if not params.enabled:
        return document

    try:
        occult = _occult_function()
    except ImportError as exc:
        raise OccultUnavailable(_INSTALL_HINT) from exc

    masks = {layer_id: document.layers[layer_id] for layer_id in mask_layer_ids if document.exists(layer_id)}

    # occult reads draw order off the layer ids; fonthatch's real draw order
    # is insertion order. Line the two up, then put the ids back. See the
    # module docstring for why the two disagree in the first place.
    draw_order = {layer_id: index for index, layer_id in enumerate(document.layers, start=1)}
    renumbered = any(old != new for old, new in draw_order.items())
    work = _renumber(document, draw_order) if renumbered else document

    before = set(work.ids())
    result = occult(
        work,
        tolerance=params.tolerance,
        # occult's `-l all`, already resolved: `multiple_to_layer_ids` reads
        # None as "every layer", and the literal string "all" its CLI option
        # defaults to only becomes that after a deferred evaluator no caller
        # outside a real vpype pipeline can run.
        layer=None,
        keep_occulted=params.keep_occulted,
        ignore_layers=params.ignore_layers,
        across_layers=params.effective_across_layers,
        reverse=False,
    )
    added = sorted(set(result.ids()) - before)

    if renumbered:
        back = {new: old for old, new in draw_order.items()}
        # `keep_occulted`'s layer is new, so it has no original id to go back
        # to — park it above every id the input used, out of the way.
        next_id = max(document.ids(), default=0)
        for layer_id in added:
            next_id += 1
            back[layer_id] = next_id
        result = _renumber(result, back)
        added = [back[layer_id] for layer_id in added]

    for layer_id in added:
        result.layers[layer_id].set_property(vpype.METADATA_FIELD_NAME, OCCULTED_LAYER_NAME)

    if masks:
        mask_lines = [line for lc in masks.values() for line in lc.as_mls().geoms]
        for layer_id in added:
            removed = list(result.layers[layer_id].as_mls().geoms)
            debris = _mask_debris(removed, mask_lines, params.tolerance)
            result.replace(
                vpype.LineCollection([line for line, is_debris in zip(removed, debris) if not is_debris]), layer_id
            )
        for layer_id, lc in masks.items():
            result.replace(lc, layer_id)

    return result

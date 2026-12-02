"""Dispatch a glyph to either the hatch engine or the Hershey substitution mode."""

from __future__ import annotations

import re

from dataclasses import dataclass, field
from enum import Enum

import numpy as np

from .hatch import ContourMode, HatchParams, hatch_polygon
from .outlines import GlyphOutline
from .singleline import hershey_lines_for_glyph

__all__ = ["RenderMode", "RenderParams", "ContourMode", "render_glyph_lines"]


class RenderMode(str, Enum):
    HATCH = "hatch"
    SINGLELINE = "singleline"


@dataclass
class RenderParams:
    mode: RenderMode = RenderMode.HATCH
    hatch: HatchParams = field(default_factory=HatchParams)
    singleline_font: str = "futural"
    singleline_round_corners: bool = False
    """Smooth the substitute glyph's strokes (Chaikin corner-cutting) for a
    slightly rounded look, rather than the Hershey font's raw straight-line
    segments."""
    draw_contour: bool = True
    """Whether to trace the glyph's true outline at all (HATCH mode only)."""
    draw_hatch: bool = True
    """Whether to fill the glyph with the hatch pattern at all (HATCH mode
    only) — paired with draw_contour so a glyph can be rendered as just its
    outline, just its fill, or both."""
    contour_separate_layer: bool = False
    """Put the contour on its own "contour" layer instead of merging it into "hatched"."""
    contour_mode: ContourMode = ContourMode.OUTER
    color: str | None = None
    """Stroke colour of the "hatched" layer (and of the contour when it's
    merged into it), as ``#rrggbb``. ``None`` leaves vpype's automatic
    per-layer colour. Layer metadata only: never part of the render cache
    key, so recolouring re-hatches nothing."""
    contour_color: str | None = None
    """Stroke colour of the separate "contour" layer; ``None`` follows ``color``."""
    optimize_travel: bool = True
    """Reorder (and where useful reverse) each output layer's strokes so the
    pen travels as little as possible between them — a greedy
    nearest-endpoint sort, as ``vpype linesort`` does. Changes the drawing
    order only, never what is drawn; each layer is sorted on its own, so a
    pen's strokes stay on that pen's layer. Measured at 35-57% less pen-up
    travel on a page of text."""


_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def normalize_color(value: str | None) -> str | None:
    """A ``#rrggbb`` pen colour, lower-cased, or ``None`` for empty (the
    automatic colour). Raises ``ValueError`` for anything else."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _HEX_COLOR_RE.match(value):
        raise ValueError(f"expected a #rrggbb colour, got {value!r}")
    return value.lower()


def render_glyph_lines(glyph: GlyphOutline, params: RenderParams) -> list[np.ndarray]:
    """Content strokes for the "hatched" layer for one glyph (not the outline
    itself — callers add that separately for HATCH mode; SINGLELINE mode has
    no outline of its own, the substitute glyph *is* the content)."""
    if params.mode == RenderMode.SINGLELINE:
        if glyph.shaped_run is None:
            # A shape outline (see shapes.py) has no font glyph to
            # substitute a Hershey stroke for — SINGLELINE only replaces
            # <text> glyphs, so a shape simply contributes nothing here
            # (same as any other glyph SINGLELINE draws no contour for).
            return []
        return hershey_lines_for_glyph(
            glyph.shaped_run, glyph.shaped_glyph, params.singleline_font, params.singleline_round_corners
        )
    if params.mode == RenderMode.HATCH:
        if not params.draw_hatch:
            return []
        strokes = hatch_polygon(glyph.polygon, params.hatch)
        return [np.array([complex(x, y) for x, y in s.coords]) for s in strokes]
    raise ValueError(f"Unknown render mode: {params.mode}")

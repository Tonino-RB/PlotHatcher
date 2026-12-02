"""Small preview images for the browser UI, drawn by the real engines.

The fill-type tiles are `hatch.hatch_polygon` run on a fixed letter-like
shape (a lowercase "b": a stem plus a ring with a counter), and the
single-line font samples are vpype's own Hershey glyphs — so what the
picker shows is what the pen will draw, not an illustration of it. Both
are computed once, on first request, and cached for the process.
"""

from __future__ import annotations

import threading

from shapely.geometry import Point, box

from ..core.accents import mark_font_name
from ..core.hatch import ContourMode, FillType, HatchParams, contour_geometry, hatch_polygon, iter_polygons

_PREVIEW_PEN = 3.2
_PREVIEW_SPACING = 7.5

_lock = threading.Lock()
_fill_cache: list[dict] | None = None
_font_cache: list[dict] | None = None

FILL_LABELS = {
    FillType.SPIRALING: "Spiral",
    FillType.CONCENTRIC: "Concentric",
    FillType.LINES: "Lines",
    FillType.CROSSHATCH: "Crosshatch",
    FillType.ZIGZAG: "Zigzag",
    FillType.GLYPH_FILL: "Glyph fill",
}

FILL_GROUPS = {
    FillType.SPIRALING: "coverage",
    FillType.ZIGZAG: "coverage",
    FillType.GLYPH_FILL: "coverage",
    FillType.CONCENTRIC: "pattern",
    FillType.LINES: "pattern",
    FillType.CROSSHATCH: "pattern",
}
"""'coverage' fills aim for solid ink and are paced by the pen width
(``fill_spacing``); 'pattern' fills are paced by ``spacing`` and leave their
gaps on purpose — see `HatchParams`."""


def _letter():
    bowl = Point(8, 18).buffer(30, quad_segs=24).difference(Point(8, 18).buffer(14, quad_segs=24))
    stem = box(-22, -52, -8, 48)
    return bowl.union(stem)


def _path_data(lines) -> str:
    parts = []
    for line in lines:
        coords = list(line.coords)
        if len(coords) < 2:
            continue
        head = f"M{coords[0][0]:.2f} {coords[0][1]:.2f}"
        tail = " ".join(f"{x:.2f} {y:.2f}" for x, y in coords[1:])
        parts.append(f"{head}L{tail}")
    return "".join(parts)


def _outline_path(geometry) -> str:
    from shapely.geometry import LineString

    rings = []
    for poly in iter_polygons(geometry):
        rings.append(LineString(poly.exterior.coords))
        rings.extend(LineString(r.coords) for r in poly.interiors)
    return _path_data(rings)


def fill_previews() -> list[dict]:
    global _fill_cache
    with _lock:
        if _fill_cache is None:
            letter = _letter()
            minx, miny, maxx, maxy = letter.bounds
            pad = 6
            viewbox = [minx - pad, miny - pad, maxx - minx + 2 * pad, maxy - miny + 2 * pad]
            contour = contour_geometry(letter, ContourMode.OUTER, _PREVIEW_PEN)
            outline = _outline_path(contour)
            tiles = []
            for fill in FillType:
                params = HatchParams(fill_type=fill, pen_width=_PREVIEW_PEN, spacing=_PREVIEW_SPACING, angle=45)
                strokes = hatch_polygon(letter, params)
                tiles.append(
                    {
                        "id": fill.value,
                        "label": FILL_LABELS[fill],
                        "group": FILL_GROUPS[fill],
                        "viewbox": viewbox,
                        "pen": _PREVIEW_PEN,
                        "fill": _path_data(strokes),
                        "outline": outline,
                        "strokes": len(strokes),
                    }
                )
            _fill_cache = tiles
        return _fill_cache


def font_previews() -> list[dict]:
    """One sample line per Hershey font. Accented fonts (see
    `core.accents`) get accents in their sample; the rest stick to ASCII,
    which is all their glyph tables cover."""
    global _font_cache
    with _lock:
        if _font_cache is None:
            import vpype

            out = []
            for name in vpype.FONT_NAMES:
                accented = mark_font_name(name) != name
                sample = "Hatch à é ç 123" if accented else "Hatch 123"
                try:
                    lc = vpype.text_line(sample, font_name=name, size=20)
                except Exception:
                    lc = vpype.text_line("Hatch 123", font_name=name, size=20)
                if len(lc) == 0:
                    continue
                minx, miny, maxx, maxy = lc.bounds()
                d = "".join(
                    "M" + "L".join(f"{p.real:.2f} {p.imag:.2f}" for p in line) for line in lc if len(line) >= 2
                )
                out.append(
                    {
                        "id": name,
                        "accented": accented,
                        "viewbox": [minx - 2, miny - 2, maxx - minx + 4, maxy - miny + 4],
                        "d": d,
                    }
                )
            _font_cache = out
        return _font_cache

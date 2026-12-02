"""Shared polygon-assembly helpers used by both `outlines.py` (glyph contours)
and `shapes.py` (non-text shape contours).
"""

from __future__ import annotations

import numpy as np
import shapely
from shapely.geometry import LineString, Polygon
from shapely.geometry.base import BaseGeometry

NONZERO = "nonzero"
EVENODD = "evenodd"


def _winding_numbers(contours: list[np.ndarray], points: np.ndarray) -> np.ndarray:
    """Winding number of every point in ``points`` (shape ``(n, 2)``) with
    respect to the closed ``contours`` (each ``(m, 2)``, first point not
    repeated) — the standard crossing count, signed by edge direction."""
    winding = np.zeros(len(points), dtype=int)
    px, py = points[:, 0][:, None], points[:, 1][:, None]
    for contour in contours:
        x0, y0 = contour[:, 0], contour[:, 1]
        x1, y1 = np.roll(x0, -1), np.roll(y0, -1)
        side = (x1 - x0) * (py - y0) - (px - x0) * (y1 - y0)
        upward = (y0 <= py) & (y1 > py) & (side > 0)
        downward = (y0 > py) & (y1 <= py) & (side < 0)
        winding += upward.sum(axis=1) - downward.sum(axis=1)
    return winding


def combine_contours(contours: list[list[tuple[float, float]]], fill_rule: str = NONZERO) -> BaseGeometry | None:
    """Combine document-space contours into the one geometry they fill under
    ``fill_rule`` — ``"nonzero"`` (fonts, and SVG's own default) or
    ``"evenodd"``.

    The plane is cut into faces along every contour, including where
    contours cross each other or themselves, and each face is kept or
    dropped by its winding number. That is the rule font rasterisers and
    SVG renderers apply, and it matters: variable fonts (and the macOS
    system font) keep *overlapping* contours on purpose, and treating those
    as even-odd — as this used to — punched a hole wherever two strokes of a
    letter overlap (measured at 6% of an SF Pro 'A', 12% of a '#'). Winding
    *direction* conventions (TrueType vs CFF, or an SVG path drawn either
    way round) don't matter: only whether the count is zero, or odd."""
    rings = []
    for contour in contours:
        pts = np.asarray(contour, dtype=float)
        if len(pts) >= 2 and np.allclose(pts[0], pts[-1]):
            pts = pts[:-1]
        if len(pts) >= 3 and np.isfinite(pts).all():
            rings.append(pts)
    if not rings:
        return None

    if len(rings) == 1:
        simple = Polygon(rings[0])
        if simple.is_valid:
            return None if simple.is_empty else simple

    lines = [LineString(np.vstack([r, r[:1]])) for r in rings]
    faces = list(shapely.get_parts(shapely.polygonize(shapely.get_parts(shapely.union_all(lines)))))
    faces = [f for f in faces if f.area > 0]
    if not faces:
        return None
    probes = np.array([[p.x, p.y] for p in (f.point_on_surface() for f in faces)])
    winding = _winding_numbers(rings, probes)
    keep = winding % 2 == 1 if fill_rule == EVENODD else winding != 0
    kept = [f for f, k in zip(faces, keep) if k]
    if not kept:
        return None
    result = shapely.union_all(kept)
    return None if result.is_empty else result


def combine_contours_even_odd(contours: list[list[tuple[float, float]]]) -> BaseGeometry | None:
    return combine_contours(contours, EVENODD)

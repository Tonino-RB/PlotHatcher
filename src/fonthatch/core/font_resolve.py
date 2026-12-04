"""Resolve an SVG font-family/weight/style triple to an on-disk font file.

Cross-platform via ``matplotlib.font_manager``, which scans system font
directories on macOS/Windows and uses fontconfig where available on Linux —
the most battle-tested option available without adding a native fontconfig
dependency.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import lru_cache

import matplotlib.font_manager as fm
import uharfbuzz as hb
from fontTools.ttLib import TTFont

_VALID_STYLES = {"normal", "italic", "oblique"}

_FALLBACK_FAMILIES = (
    # Broad-coverage families tried, in order, for any character the
    # requested font's own cmap doesn't map — e.g. a CJK <text> run whose
    # SVG-specified family (e.g. "PingFang SC") isn't a plain font *file*
    # matplotlib's directory-scanning font_manager can discover, even
    # though the CoreText-based apps that authored the SVG rendered it fine
    # via OS-level per-character font substitution. Ordered roughly
    # CJK-first (the common case for a font_manager miss on macOS) down to
    # bundled-with-matplotlib DejaVu Sans as the last resort.
    "Arial Unicode MS",
    "Noto Sans CJK SC",
    "Noto Sans",
    "PingFang SC",
    "Heiti SC",
    "STHeiti",
    "Songti SC",
    "Hiragino Sans GB",
    "Hiragino Sans",
    "Apple SD Gothic Neo",
    "Segoe UI",
    "Segoe UI Symbol",
    "DejaVu Sans",
)


@dataclass(frozen=True)
class ResolvedFont:
    requested_family: str
    matched_family: str
    path: str
    face_index: int = 0
    """Face index within a TrueType/OpenType collection (.ttc/.otc), else 0."""
    variations: tuple = ()
    """Variable-font axis values, ``(("wght", 700.0), …)``: a variable font
    file holds every weight, so the weight asked for must be set on it (as
    browsers do) or the default instance — usually Regular — is drawn."""


def _split_family_list(font_family: str) -> list[str]:
    parts = [p.strip().strip('"').strip("'") for p in font_family.split(",")]
    return [p for p in parts if p]


def _normalize_weight(weight: str) -> str:
    weight = (weight or "normal").strip().lower()
    if weight in ("normal", "bold", "bolder", "lighter") or weight.isdigit():
        return weight
    return "normal"


def _normalize_style(style: str) -> str:
    style = (style or "normal").strip().lower()
    return style if style in _VALID_STYLES else "normal"


_WEIGHT_NUMBERS = {"normal": 400.0, "bold": 700.0, "bolder": 700.0, "lighter": 300.0}


def _weight_number(weight: str) -> float:
    return float(weight) if weight.isdigit() else _WEIGHT_NUMBERS.get(weight, 400.0)


@lru_cache(maxsize=None)
def _axes(path: str, face_index: int) -> dict[str, tuple[float, float, float]]:
    """``tag -> (min, default, max)`` of a variable font's axes; ``{}`` for a static font."""
    try:
        font = TTFont(path, fontNumber=face_index, lazy=True)
        if "fvar" not in font:
            return {}
        return {a.axisTag: (a.minValue, a.defaultValue, a.maxValue) for a in font["fvar"].axes}
    except Exception:  # noqa: BLE001 - an unreadable font just isn't variable
        return {}


def _variations(path: str, face_index: int, weight: str, style: str) -> tuple:
    axes = _axes(path, face_index)
    out = []
    # Only an axis on the CSS 1–1000 scale: a few old Apple fonts (Skia:
    # 0.48–3.2) have a weight axis on a scale of their own, which a CSS
    # weight can't be set on.
    if "wght" in axes and axes["wght"][0] >= 1 and 100 <= axes["wght"][2] <= 1000:
        lo, _default, hi = axes["wght"]
        out.append(("wght", min(max(_weight_number(weight), lo), hi)))
    if style in ("italic", "oblique") and "ital" in axes:
        out.append(("ital", min(1.0, axes["ital"][2])))
    return tuple(out)


@lru_cache(maxsize=1)
def _face_names() -> dict[str, tuple[str, int, str]]:
    """Every installed face by its PostScript name and its full name, both
    lower-cased: ``name -> (path, face index, family)``. Illustrator writes
    ``font-family:'ArialMT'`` / ``'Arial-BoldMT'`` and Affinity puts the
    PostScript name first (``'Montserrat-Bold', 'Montserrat'``): the name of
    one exact face, which a browser on the same machine finds, but which no
    family is called. Built once, the first time a family isn't found."""
    names: dict[str, tuple[str, int, str]] = {}
    for entry in fm.fontManager.ttflist:
        index = getattr(entry, "index", 0) or 0
        try:
            table = TTFont(entry.fname, fontNumber=index, lazy=True)["name"]
        except Exception:  # noqa: BLE001 - skip fonts fontTools can't read
            continue
        for name_id in (6, 4):
            name = table.getDebugName(name_id)
            if name:
                names.setdefault(name.strip().lower(), (entry.fname, index, entry.name))
    return names


def _find_face(family: str, weight: str, style: str) -> tuple[str, int, str] | None:
    """``(path, face index, family)`` for ``family`` at ``weight``/``style``,
    by family name, else as the PostScript or full name of one face."""
    try:
        props = fm.FontProperties(family=family, weight=weight, style=style)
        path = fm.findfont(props, fallback_to_default=False)
        return str(path), getattr(path, "face_index", 0), family
    except ValueError:
        pass
    if family.lower() in _GENERIC_FAMILIES:
        return None
    return _face_names().get(family.strip().lower())


_GENERIC_FAMILIES = {"serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui"}


@lru_cache(maxsize=None)
def resolve_font(font_family: str, font_weight: str = "normal", font_style: str = "normal") -> ResolvedFont:
    """Resolve a (possibly comma-separated, CSS-style) font-family list."""
    families = _split_family_list(font_family) or ["sans-serif"]
    weight = _normalize_weight(font_weight)
    style = _normalize_style(font_style)

    for family in families:
        found = _find_face(family, weight, style)
        if found is not None:
            path, index, _matched = found
            return ResolvedFont(
                requested_family=font_family,
                matched_family=family,
                path=path,
                face_index=index,
                variations=_variations(path, index, weight, style),
            )

    fallback_family = families[-1]
    props = fm.FontProperties(family=fallback_family, weight=weight, style=style)
    path = fm.findfont(props, fallback_to_default=True)
    index = getattr(path, "face_index", 0)
    return ResolvedFont(
        requested_family=font_family,
        matched_family=fallback_family,
        path=str(path),
        face_index=index,
        variations=_variations(str(path), index, weight, style),
    )


@lru_cache(maxsize=None)
def _has_glyph(path: str, face_index: int, codepoint: int) -> bool:
    blob = hb.Blob.from_file_path(path)
    font = hb.Font(hb.Face(blob, face_index))
    return font.get_nominal_glyph(codepoint) is not None


@lru_cache(maxsize=None)
def _fallback_candidates(weight: str, style: str) -> tuple[ResolvedFont, ...]:
    """``_FALLBACK_FAMILIES`` resolved once per weight/style, deduplicated by
    the file they actually land on (several family names above commonly
    resolve to the same font, e.g. every CJK family collapsing to whatever
    matplotlib's own default already is when none of them are found).

    Most of these families won't exist on any given system — that's the
    point of trying several — so matplotlib's "family not found" warning is
    expected noise here, not a real problem; suppressed for the duration."""
    font_manager_log = logging.getLogger("matplotlib.font_manager")
    previous_level = font_manager_log.level
    font_manager_log.setLevel(logging.ERROR)
    try:
        seen_paths: set[tuple[str, int]] = set()
        candidates = []
        for family in _FALLBACK_FAMILIES:
            resolved = resolve_font(family, weight, style)
            key = (resolved.path, resolved.face_index)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            candidates.append(resolved)
        return tuple(candidates)
    finally:
        font_manager_log.setLevel(previous_level)


def resolve_fallback_font(
    codepoint: int, font_weight: str = "normal", font_style: str = "normal"
) -> ResolvedFont | None:
    """First font among ``_FALLBACK_FAMILIES`` (available on this system)
    whose cmap actually maps ``codepoint`` — used when a run's own resolved
    font doesn't cover a character (HarfBuzz shapes it to ``.notdef``,
    normally a visible tofu box). ``None`` if nothing in the cascade covers
    it either."""
    weight = _normalize_weight(font_weight)
    style = _normalize_style(font_style)
    for candidate in _fallback_candidates(weight, style):
        if _has_glyph(candidate.path, candidate.face_index, codepoint):
            return candidate
    return None

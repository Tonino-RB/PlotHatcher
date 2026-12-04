"""Shape TextBlocks with HarfBuzz to get exact per-glyph pen positions.

Positions are computed by walking each block's runs left-to-right, resetting
the cursor on an explicit x/y (SVG "text chunk" semantics) and always adding
dx/dy, then shaping the characters with HarfBuzz to get real advances
(including kerning/ligatures where the font provides them) rather than naive
per-character widths. ``text-anchor`` is applied per text chunk.

Neighbouring runs that use the same font, size and features, and that
aren't positioned by hand, are shaped *together*, as browsers do: kerning
and ligatures then work across a ``<tspan>`` border ("AV" stays kerned when
only the "V" is coloured), which shaping each run alone loses.

All positions/advances here are in **font units** (unscaled by font-size) in
the text block's local, pre-transform coordinate space. ``outlines.py``
applies the font-size scale, the font's internal y-up-to-SVG-y-down flip,
and the block's document transform in one composed matrix per glyph.
"""

from __future__ import annotations

import dataclasses
from bisect import bisect_right
from dataclasses import dataclass, field
from functools import lru_cache

import svgelements as se
import uharfbuzz as hb
from fontTools.ttLib import TTFont

from .font_resolve import ResolvedFont, resolve_font, resolve_fallback_font
from .svg_text import TextBlock, TextRun


@dataclass
class ShapedGlyph:
    glyph_id: int
    """Glyph index — in the resolved (original) font, unless ``font`` below
    overrides it, in which case it's a glyph index in *that* font instead."""
    cluster: int
    """Index into the source run's text for the character(s) that produced
    this glyph — used by singleline.py to look up the Hershey substitute."""
    pen_x: float
    """Pen position, in font units of whichever font this glyph actually
    uses (``font or shaped_run.font``) — pre-scale by that font's own upem.
    Includes the run's ``baseline-shift`` (in ``pen_y``)."""
    pen_y: float
    x_offset: float
    y_offset: float
    """HarfBuzz's offsets, font units, y pointing *up* (font convention) —
    subtract it from ``pen_y``, which points down like SVG."""
    font: ResolvedFont | None = None
    """Overrides the containing ``ShapedRun.font`` for this one glyph, when
    the run's own font has no glyph for this character (shaped to
    ``.notdef``, normally a visible tofu box) and a fallback font covering
    it was found — see ``_shape_runs``. ``None`` for the overwhelmingly
    common case of a glyph the run's own font covers natively."""
    upem: int | None = None
    """The fallback font's upem, alongside ``font`` above — ``pen_x``/
    ``pen_y`` are in *this* font's units when set, not the run's own."""
    rotate: float = 0.0
    """Degrees clockwise about the glyph's origin (SVG ``rotate``)."""


@dataclass
class ShapedRun:
    run: TextRun
    font: ResolvedFont
    upem: int
    glyphs: list[ShapedGlyph] = field(default_factory=list)
    end_x: float = 0.0
    """Cursor position (user units) after this run, for flowing the next run."""
    end_y: float = 0.0


@dataclass
class ShapedBlock:
    runs: list[ShapedRun]

    @property
    def transform(self):
        return self.runs[0].run.transform if self.runs else None


_SPACES = frozenset("  　")
# CSS: a non-zero letter-spacing turns off optional ligatures, so "fi" stays
# two letters with the spacing between them (as browsers draw it).
_NO_LIGATURES = {"liga": False, "clig": False, "dlig": False, "hlig": False}
# Browsers draw synthesized small capitals at this fraction of the font size.
_SMALL_CAPS_SCALE = 0.7


def _cluster_ends(clusters, end: int) -> dict[int, int]:
    """Maps each cluster start to where the next cluster starts (or ``end``)."""
    starts = sorted(set(clusters))
    return {c: (starts[k + 1] if k + 1 < len(starts) else end) for k, c in enumerate(starts)}


def _spacing_after(run: TextRun, chars: str) -> float:
    """Extra advance (user units) after the cluster made of ``chars``."""
    return run.letter_spacing * len(chars) + run.word_spacing * sum(ch in _SPACES for ch in chars)


@lru_cache(maxsize=None)
def _load_face(path: str, face_index: int) -> tuple[hb.Face, int]:
    blob = hb.Blob.from_file_path(path)
    face = hb.Face(blob, face_index)
    return face, face.upem


def _hb_font(font_info: ResolvedFont) -> tuple[hb.Font, int]:
    face, upem = _load_face(font_info.path, font_info.face_index)
    font = hb.Font(face)
    if font_info.variations:
        font.set_variations(dict(font_info.variations))
    return font, upem


@lru_cache(maxsize=None)
def _gsub_features(path: str, face_index: int) -> frozenset[str]:
    try:
        font = TTFont(path, fontNumber=face_index, lazy=True)
        if "GSUB" not in font or font["GSUB"].table.FeatureList is None:
            return frozenset()
        return frozenset(rec.FeatureTag for rec in font["GSUB"].table.FeatureList.FeatureRecord)
    except Exception:  # noqa: BLE001 - an unreadable table means no features
        return frozenset()


@lru_cache(maxsize=None)
def _half_height(font_info: ResolvedFont) -> float:
    """Half the font's ascent + descent, in em — how far browsers move
    ``baseline-shift: super``/``sub`` text."""
    font, upem = _hb_font(font_info)
    extents = font.get_font_extents("ltr")
    return (extents.ascender - extents.descender) / 2 / upem


def baseline_shift_px(entries: tuple) -> float:
    """``TextRun.baseline_shift`` in user units, positive up."""
    total = 0.0
    for entry in entries:
        if entry[0] == "length":
            total += entry[1]
            continue
        kind, family, weight, style, size = entry
        shift = _half_height(resolve_font(family, weight, style)) * size
        total += shift if kind == "super" else -shift
    return total


def _features(run: TextRun) -> dict | None:
    features: dict = dict(_NO_LIGATURES) if run.letter_spacing else {}
    features.update({tag: value for tag, value in run.features})
    return features or None


def _script(text: str) -> tuple:
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    return buf.script, buf.direction


def _matrix(m) -> tuple:
    return (m.a, m.b, m.c, m.d, m.e, m.f)


def _mergeable(a: TextRun, b: TextRun) -> bool:
    """Whether ``b`` continues ``a`` in one shaping pass: nothing moves it
    by hand, and it is set exactly like ``a``."""
    return (
        b.x is None
        and b.y is None
        and not b.dx
        and not b.dy
        and bool(a.text)
        and bool(b.text)
        and a.font_size == b.font_size
        and a.letter_spacing == b.letter_spacing
        and a.word_spacing == b.word_spacing
        and a.rotate == b.rotate
        and a.features == b.features
        and baseline_shift_px(a.baseline_shift) == baseline_shift_px(b.baseline_shift)
        and _matrix(a.transform) == _matrix(b.transform)
        and resolve_font(a.font_family, a.font_weight, a.font_style)
        == resolve_font(b.font_family, b.font_weight, b.font_style)
        and _script(a.text) == _script(b.text)
    )


def _small_caps(run: TextRun) -> list[TextRun]:
    """``run`` as browsers draw ``font-variant: small-caps`` with a font
    that has no small capitals of its own: lower-case letters become
    capitals at 70% of the size (with ``all-small-caps``, capitals too)."""
    wanted = dict(run.features)
    if not wanted.get("smcp") and not wanted.get("c2sc"):
        return [run]
    font_info = resolve_font(run.font_family, run.font_weight, run.font_style)
    available = _gsub_features(font_info.path, font_info.face_index)
    if "smcp" in available and (not wanted.get("c2sc") or "c2sc" in available):
        return [run]
    features = tuple((t, v) for t, v in run.features if t not in ("smcp", "c2sc"))
    all_small = bool(wanted.get("c2sc"))

    def small(ch: str) -> bool:
        return ch != ch.upper() or (all_small and ch != ch.lower())

    pieces: list[tuple[bool, str]] = []
    for ch in run.text:
        kind = small(ch)
        if pieces and pieces[-1][0] == kind:
            pieces[-1] = (kind, pieces[-1][1] + ch)
        else:
            pieces.append((kind, ch))
    out = []
    for k, (is_small, text) in enumerate(pieces):
        first = k == 0
        out.append(
            dataclasses.replace(
                run,
                text=text.upper() if is_small else text,
                font_size=run.font_size * _SMALL_CAPS_SCALE if is_small else run.font_size,
                features=features,
                x=run.x if first else None,
                y=run.y if first else None,
                dx=run.dx if first else 0.0,
                dy=run.dy if first else 0.0,
                line_start=run.line_start and first,
            )
        )
    return out


def _shape_run(run: TextRun, cursor_x: float, cursor_y: float) -> ShapedRun:
    """One run on its own (the Text studio measures words with this)."""
    return _shape_runs([run], cursor_x, cursor_y)[0]


def _shape_runs(runs: list[TextRun], cursor_x: float, cursor_y: float) -> list[ShapedRun]:
    """Shape ``runs`` — all set alike (see ``_mergeable``) — as one text,
    and hand each glyph back to the run its character came from."""
    first = runs[0]
    font_info = resolve_font(first.font_family, first.font_weight, first.font_style)
    font, upem = _hb_font(font_info)
    shaped = [ShapedRun(run=r, font=font_info, upem=upem, glyphs=[], end_x=cursor_x, end_y=cursor_y) for r in runs]

    text = "".join(r.text for r in runs)
    # An empty run (e.g. a block whose characters all collapsed away): no
    # glyphs. uharfbuzz's shaping of an empty buffer leaves glyph_positions
    # as None (not []), unlike glyph_infos, so skip HarfBuzz entirely.
    if not text:
        return shaped

    offsets: list[int] = []
    total = 0
    for r in runs:
        offsets.append(total)
        total += len(r.text)

    def owner(cluster: int) -> int:
        return max(0, bisect_right(offsets, cluster) - 1)

    features = _features(first)
    shift = baseline_shift_px(first.baseline_shift)
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    hb.shape(font, buf, features)

    # Cursor tracked in *user* units (not font units) throughout, since a
    # notdef span rescued by a fallback font (see below) has its own upem —
    # a single font-unit cursor could only ever be consistent with one font.
    cursor = [cursor_x, cursor_y]
    touched: set[int] = set()

    def place(cluster: int, glyph_id: int, pos, glyph_scale: float, ends: dict, last: bool, gfont=None, gupem=None):
        k = owner(cluster)
        ux, uy = cursor
        shaped[k].glyphs.append(
            ShapedGlyph(
                glyph_id=glyph_id,
                cluster=cluster - offsets[k],
                pen_x=ux * glyph_scale,
                pen_y=(uy - shift) * glyph_scale,
                x_offset=pos.x_offset,
                y_offset=pos.y_offset,
                font=gfont,
                upem=gupem,
                rotate=first.rotate,
            )
        )
        ux += pos.x_advance / glyph_scale
        uy -= pos.y_advance / glyph_scale
        if last:
            ux += _spacing_after(runs[k], text[cluster : ends[cluster]])
        cursor[0], cursor[1] = ux, uy
        shaped[k].end_x, shaped[k].end_y = ux, uy
        touched.add(k)

    scale = upem / first.font_size
    infos, positions = buf.glyph_infos, buf.glyph_positions
    n = len(infos)
    ends = _cluster_ends((info.cluster for info in infos), len(text))

    def last_of_cluster(k: int) -> bool:
        return k + 1 >= n or infos[k + 1].cluster != infos[k].cluster

    i = 0
    while i < n:
        info = infos[i]
        if info.codepoint != 0:
            place(info.cluster, info.codepoint, positions[i], scale, ends, last_of_cluster(i))
            i += 1
            continue

        # A run of one or more consecutive .notdef glyphs (glyph 0 — the
        # resolved font has no mapping for these characters at all). Try to
        # rescue them by re-shaping just this substring with a fallback
        # font that does cover it, rather than emitting the font's (usually
        # visible, box-shaped) .notdef glyph.
        j = i
        while j < n and infos[j].codepoint == 0:
            j += 1
        start_c = min(infos[k].cluster for k in range(i, j))
        end_c = max(infos[k].cluster for k in range(i, j)) + 1
        substring = text[start_c:end_c]
        fallback = resolve_fallback_font(ord(substring[0]), first.font_weight, first.font_style) if substring else None

        if fallback is None:
            for k in range(i, j):
                place(infos[k].cluster, infos[k].codepoint, positions[k], scale, ends, last_of_cluster(k))
            i = j
            continue

        fb_font, fb_upem = _hb_font(fallback)
        fb_buf = hb.Buffer()
        fb_buf.add_str(substring)
        fb_buf.guess_segment_properties()
        hb.shape(fb_font, fb_buf, features)
        fb_scale = fb_upem / first.font_size
        fb_infos = fb_buf.glyph_infos
        fb_ends = {
            start_c + c: start_c + e for c, e in _cluster_ends((g.cluster for g in fb_infos), len(substring)).items()
        }
        for m, (fb_info, fb_pos) in enumerate(zip(fb_infos, fb_buf.glyph_positions)):
            last = m + 1 >= len(fb_infos) or fb_infos[m + 1].cluster != fb_info.cluster
            place(start_c + fb_info.cluster, fb_info.codepoint, fb_pos, fb_scale, fb_ends, last, fallback, fb_upem)
        i = j

    # A run all of whose characters went into a glyph of the run before it
    # (a ligature across the border) ends where that one does.
    previous = (cursor_x, cursor_y)
    for k, sr in enumerate(shaped):
        if k in touched:
            previous = (sr.end_x, sr.end_y)
        else:
            sr.end_x, sr.end_y = previous
    return shaped


def glyph_origin_matrix(shaped_glyph: ShapedGlyph, x: float, y: float) -> se.Matrix:
    """Moves glyph-local geometry (origin at the pen position) to ``(x, y)``,
    rotated by the glyph's ``rotate`` about that point."""
    if shaped_glyph.rotate:
        return se.Matrix(f"rotate({shaped_glyph.rotate})") * se.Matrix(1, 0, 0, 1, x, y)
    return se.Matrix(1, 0, 0, 1, x, y)

def _anchor_shift(anchor: str, width: float) -> float:
    if anchor == "middle":
        return -width / 2
    if anchor == "end":
        return -width
    return 0.0


def shape_block(block: TextBlock) -> ShapedBlock:
    """Shape every run of ``block`` and apply ``text-anchor``.

    Anchoring is per *text chunk*, as SVG defines it: every run carrying an
    absolute ``x`` or ``y`` starts a new chunk, and each chunk is aligned on
    its own width using the anchor of its first run. This matters for
    multi-line text — Inkscape writes each line as its own ``<tspan x=..
    y=..>`` — where aligning the whole block as one unit shifted every
    centred or right-aligned line by the width of the *last* line."""
    runs = [piece for run in block.runs for piece in _small_caps(run)]
    cursor_x = 0.0
    cursor_y = 0.0
    shaped_runs: list[ShapedRun] = []
    chunks: list[tuple[str, float, list[ShapedRun]]] = []

    i = 0
    while i < len(runs):
        run = runs[i]
        if run.x is not None:
            cursor_x = run.x
        if run.y is not None:
            cursor_y = run.y
        cursor_x += run.dx
        cursor_y += run.dy
        if not chunks or run.x is not None or run.y is not None:
            chunks.append((run.text_anchor, cursor_x, []))

        j = i + 1
        while j < len(runs) and _mergeable(runs[j - 1], runs[j]):
            j += 1
        group = _shape_runs(runs[i:j], cursor_x, cursor_y)
        shaped_runs.extend(group)
        chunks[-1][2].extend(group)
        cursor_x = group[-1].end_x
        cursor_y = group[-1].end_y
        i = j

    for anchor, start_x, chunk_runs in chunks:
        end_x = chunk_runs[-1].end_x
        shift = _anchor_shift(anchor, end_x - start_x)
        if not shift:
            continue
        for shaped in chunk_runs:
            for glyph in shaped.glyphs:
                # pen_x is in the units of whichever font the glyph uses — a
                # fallback font (see _shape_runs) can have a different upem.
                upem = glyph.upem or shaped.upem
                glyph.pen_x += shift * upem / shaped.run.font_size

    return ShapedBlock(runs=shaped_runs)

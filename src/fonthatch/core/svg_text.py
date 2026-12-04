"""Extract <text>/<tspan> runs from an SVG, fully resolved to document space.

Walks the raw lxml tree directly for structure, ordering, transform
accumulation, and CSS-style/attribute font-property inheritance, rather than
relying on ``svgelements``' flat element iterator for any of that.

That switch is load-bearing, not a style choice: ``svgelements`` (verified
against the installed version) yields a *nested* tspan's ``Text`` object
*before* its containing ``<text>``/``<tspan>``'s own direct text — e.g. for
``<text>Ab<tspan>C</tspan></text>`` it yields "C" first, then "Ab" — the
reverse of document order. The original implementation grouped runs by
trusting that iteration order, which silently produced wrong layouts (a
run's inherited/explicit x/y got attributed to the wrong element) for any
SVG with nested tspans — common in real Inkscape/Illustrator exports, e.g.
Inkscape's own text-flow-into-shape feature wraps the actual text in two
levels of tspan. ``svgelements`` is still used as a small utility (parsing
individual ``transform`` attribute strings into matrices via ``se.Matrix``),
just no longer for structure or ordering.

Layout follows what a browser (and the design app that wrote the file) does,
since that is what the author saw:

- white space is collapsed across the whole ``<text>``, not per text node:
  ``Hello <tspan> world</tspan>`` has one space, not two; ``xml:space=
  "preserve"`` keeps every space and turns tabs and newlines into spaces;
- ``x``/``y``/``dx``/``dy``/``rotate`` are lists, one value per character
  (Illustrator and Affinity write manual kerning this way), with units
  (``px``, ``pt``, ``mm``, ``em``…); a descendant's own value wins, and a
  position on an element with no characters positions nothing;
- ``font-size`` in ``em``/``%``/keywords is relative to the parent;
  ``letter-spacing``/``word-spacing`` in ``em`` to the element declaring it;
- ``baseline-shift``, ``text-transform``, the ``font`` shorthand,
  ``font-kerning``, ``font-variant*`` and ``font-feature-settings``.

Not supported: ``textPath``, ``textLength``, bidi and vertical text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import svgelements as se
import vpype
from lxml import etree

from .css import stylesheet_props

_NUM_RE = re.compile(r"^\s*(-?[0-9.eE+-]+)")
_LENGTH_RE = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Z%]*)$")
_LIST_RE = re.compile(r"[\s,]+")
_LID_RE = re.compile(r"\d+")
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_SVG_NS = "http://www.w3.org/2000/svg"
_INKSCAPE_LABEL = "{http://www.inkscape.org/namespaces/inkscape}label"

_INHERITED_PROPS = (
    "font-family",
    "font-size",
    "font-weight",
    "font-style",
    "text-anchor",
    "fill",
    "letter-spacing",
    "word-spacing",
    "text-transform",
    "font-kerning",
    "font-variant",
    "font-variant-caps",
    "font-variant-ligatures",
    "font-variant-numeric",
    "font-feature-settings",
)
_OWN_PROPS = _INHERITED_PROPS + ("baseline-shift", "font")
_DEFAULT_PROPS = {
    "font-family": "sans-serif",
    "font-size": "16",
    "font-weight": "normal",
    "font-style": "normal",
    "text-anchor": "start",
    "fill": None,
    "letter-spacing": "normal",
    "word-spacing": "normal",
}
DEFAULT_FONT_SIZE = 16.0

# CSS absolute units, in px (96 dpi).
_UNITS = {"": 1.0, "px": 1.0, "pt": 96 / 72, "pc": 16.0, "in": 96.0, "cm": 96 / 2.54, "mm": 96 / 25.4, "q": 96 / 101.6}
_FONT_SIZE_KEYWORDS = {
    "xx-small": 9.0,
    "x-small": 10.0,
    "small": 13.0,
    "medium": 16.0,
    "large": 18.0,
    "x-large": 24.0,
    "xx-large": 32.0,
    "xxx-large": 48.0,
}
_FONT_STYLES = {"italic", "oblique"}
_FONT_WEIGHTS = {"bold", "bolder", "lighter", *(str(w) for w in range(100, 1000, 100))}
_FONT_STRETCHES = {
    "ultra-condensed",
    "extra-condensed",
    "condensed",
    "semi-condensed",
    "semi-expanded",
    "expanded",
    "extra-expanded",
    "ultra-expanded",
}
_SPACE_CHARS = " \t\n\r\f"


@dataclass
class TextRun:
    text: str
    x: float | None
    y: float | None
    dx: float
    dy: float
    font_family: str
    font_size: float
    font_weight: str
    font_style: str
    text_anchor: str
    fill: str | None
    transform: se.Matrix
    """Maps this run's local (pre-layout) coordinate space to document px space."""
    block_index: int
    """1-based index of this run's containing top-level <text> element, in
    document order — lets downstream consumers group glyphs back by which
    original <text> element they came from, without re-parsing the SVG."""
    layer_index: int
    """Which of the SVG's own top-level layers this run's <text> lives in,
    numbered exactly the way ``vpype.io.read_multilayer_svg`` numbers them
    (see ``_toplevel_layer_ids``) — so it matches the same layer the vpype
    viewer's native "Layer" toggle already shows for the rest of the
    document, letting the GUI's per-layer override feature group text back
    by *that* instead of by individual <text> element."""
    letter_spacing: float = 0.0
    """Extra space after every character, in user units (CSS
    ``letter-spacing``; ``normal`` is 0)."""
    word_spacing: float = 0.0
    """Extra space after every space character, in user units, on top of
    ``letter_spacing`` (CSS ``word-spacing``)."""
    rotate: float = 0.0
    """Rotation of every glyph of the run about its own origin, in degrees
    clockwise (SVG ``rotate``). A run never mixes two rotations."""
    baseline_shift: tuple = ()
    """``baseline-shift`` of the run and its ancestors, as entries
    ``("length", px)`` (positive is up) or ``("super"|"sub", family,
    weight, style, font_size)`` — those depend on the font's own metrics,
    so the shaper resolves them (see ``shaping.baseline_shift_px``)."""
    features: tuple = ()
    """OpenType features asked for by ``font-kerning``, ``font-variant*``
    and ``font-feature-settings``, as sorted ``(tag, value)`` pairs."""
    line_start: bool = False
    """True for the first run of each line: the first run of the block, and
    any run that moves to another baseline with an absolute ``x`` or ``y``
    (a run positioned by hand on the same baseline — manual kerning — or
    a ``dy`` superscript doesn't start a line)."""


@dataclass
class TextBlock:
    """All runs belonging to a single top-level ``<text>`` element, in order."""

    runs: list[TextRun]

    @property
    def transform(self) -> se.Matrix:
        return self.runs[0].transform


def _local_name(tag) -> str:
    return tag.split("}", 1)[-1] if isinstance(tag, str) else ""


def _parse_num(value: str | None) -> float | None:
    if value is None:
        return None
    m = _NUM_RE.match(value)
    return float(m.group(1)) if m else None


def _length_px(value: str | None, default: float) -> float:
    if not value:
        return default
    value = value.strip()
    if value.endswith("%"):
        # A percentage isn't an absolute length here (no containing block to
        # resolve it against) — treat it the same as absent, i.e. fall back
        # to the caller's default. Without this, the regex fallback below
        # would parse e.g. "100%" as the raw number 100, silently treating
        # a standalone-SVG-standard "intrinsic size == viewBox size" marker
        # as a tiny 100 user-unit width and shrinking the whole document
        # (text included) by whatever factor viewBox / 100 works out to.
        return default
    try:
        return vpype.convert_length(value)
    except ValueError:
        return _parse_num(value) or default


def _length(token: str, em: float, percent_base: float | None) -> float | None:
    """One CSS length in user units, or ``None`` if it isn't one. ``em`` is
    what ``1em`` is worth; a percentage is of ``percent_base`` (``None``:
    percentages aren't allowed here)."""
    m = _LENGTH_RE.match(token.strip())
    if not m:
        return None
    number, unit = float(m.group(1)), m.group(2).lower()
    if unit in _UNITS:
        return number * _UNITS[unit]
    if unit == "em":
        return number * em
    if unit == "ex":
        return number * em / 2
    if unit == "rem":
        return number * DEFAULT_FONT_SIZE
    if unit == "%" and percent_base is not None:
        return number * percent_base / 100
    return None


def _length_list(value: str | None, em: float, percent_base: float | None) -> list[float] | None:
    """An ``x``/``y``/``dx``/``dy``/``rotate`` attribute: one length per
    character. ``None`` when absent or unreadable (then it's ignored, as
    browsers do)."""
    if value is None:
        return None
    values = []
    for token in _LIST_RE.split(value.strip()):
        if not token:
            continue
        length = _length(token, em, percent_base)
        if length is None:
            return None
        values.append(length)
    return values or None


def _font_size_px(value: str | None, parent: float) -> float:
    """A ``font-size`` in user units: ``em``, ``%``, ``larger`` and
    ``smaller`` are relative to the parent's size."""
    if not value:
        return parent
    v = value.strip().lower()
    if v in ("inherit", "unset"):
        return parent
    if v == "initial":
        return DEFAULT_FONT_SIZE
    if v in _FONT_SIZE_KEYWORDS:
        return _FONT_SIZE_KEYWORDS[v]
    if v == "larger":
        return parent * 1.2
    if v == "smaller":
        return parent / 1.2
    size = _length(v, parent, parent)
    return size if size is not None and size > 0 else parent


def _spacing_px(value: str | None, font_size: float) -> float:
    """A ``letter-spacing``/``word-spacing`` value in user units. ``em`` is
    relative to the font size of the element that declares it; ``normal``
    and anything unreadable mean no extra space."""
    if not value:
        return 0.0
    value = value.strip().lower()
    if value in ("normal", "inherit", "initial", "unset"):
        return 0.0
    length = _length(value, font_size, None)
    return length if length is not None else 0.0


def _baseline_shift(value: str | None, props: dict, font_size: float) -> tuple:
    if not value:
        return ()
    v = value.strip().lower()
    if v in ("super", "sub"):
        return ((v, props.get("font-family") or "sans-serif", props.get("font-weight") or "normal",
                 props.get("font-style") or "normal", font_size),)
    shift = _length(v, font_size, font_size)
    return (("length", shift),) if shift else ()


def _font_features(props: dict) -> tuple:
    """OpenType features (``(tag, value)``, sorted) asked for by the run's
    font properties."""
    features: dict[str, int] = {}
    if (props.get("font-kerning") or "").strip().lower() == "none":
        features["kern"] = 0
    variant = (props.get("font-variant") or "").strip().lower()
    caps = (props.get("font-variant-caps") or "").strip().lower()
    ligatures = (props.get("font-variant-ligatures") or "").strip().lower()
    numeric = (props.get("font-variant-numeric") or "").strip().lower()
    words = set(variant.split()) | set(caps.split()) | set(ligatures.split()) | set(numeric.split())
    if "small-caps" in words or "all-small-caps" in words:
        features["smcp"] = 1
    if "all-small-caps" in words:
        features["c2sc"] = 1
    if "none" in set(ligatures.split()) or variant == "none" or "no-common-ligatures" in words:
        features.update(liga=0, clig=0)
    if "discretionary-ligatures" in words:
        features["dlig"] = 1
    for word, tag in (("oldstyle-nums", "onum"), ("lining-nums", "lnum"), ("tabular-nums", "tnum"),
                      ("proportional-nums", "pnum"), ("slashed-zero", "zero"), ("ordinal", "ordn")):
        if word in words:
            features[tag] = 1
    settings = props.get("font-feature-settings") or ""
    for part in settings.split(","):
        m = re.match(r"""^\s*["']([A-Za-z0-9 ]{4})["']\s*(on|off|\d+)?\s*$""", part)
        if m:
            value = m.group(2)
            features[m.group(1)] = 1 if value in (None, "on") else 0 if value == "off" else int(value)
    return tuple(sorted(features.items()))


def _expand_font_shorthand(value: str) -> dict[str, str]:
    """The ``font`` shorthand (``italic bold 24px/1.2 Georgia, serif``) as
    the longhand properties it sets; ``{}`` if it can't be read."""
    out = {"font-style": "normal", "font-variant": "normal", "font-weight": "normal"}
    for m in re.finditer(r"\S+", value):
        token = m.group().lower()
        if token in _FONT_STYLES:
            out["font-style"] = token
        elif token == "small-caps":
            out["font-variant"] = token
        elif token in _FONT_WEIGHTS:
            out["font-weight"] = token
        elif token == "normal" or token in _FONT_STRETCHES:
            continue
        else:
            size = m.group().split("/", 1)[0]
            rest = value[m.end():].strip()
            if rest.startswith("/"):  # "24px / 1.2 Arial"
                rest = rest[1:].strip().split(None, 1)[1] if len(rest[1:].split(None, 1)) > 1 else ""
            if not size or not rest:
                return {}
            out["font-size"] = size
            out["font-family"] = rest
            return out
    return {}


def _parse_style(style: str) -> dict[str, str]:
    props = {}
    for decl in style.split(";"):
        if ":" not in decl:
            continue
        k, v = decl.split(":", 1)
        props[k.strip().lower()] = v.strip()
    return props


def _own_props(el) -> dict[str, str]:
    """Only this element's own attributes/style — never inherited — so the
    caller can tell what's genuinely set here vs. cascaded from an ancestor.
    Cascade order: presentation attribute < ``<style>`` stylesheet rule
    (see css.py) < inline ``style``."""
    props: dict[str, str] = {}

    def add(source: dict[str, str]) -> None:
        # The shorthand first, so longhands from the same source win.
        if "font" in source:
            props.update(_expand_font_shorthand(source["font"]))
        props.update({name: v for name, v in source.items() if name in _OWN_PROPS and name != "font"})

    add({name: el.get(name) for name in _OWN_PROPS if el.get(name) is not None})
    add(stylesheet_props(el))
    style = el.get("style")
    if style:
        add(_parse_style(style))
    return props


def _parse_transform(transform_str: str | None) -> se.Matrix:
    if not transform_str:
        return se.Matrix()
    try:
        return se.Matrix(transform_str)
    except ValueError:
        return se.Matrix()


def root_viewport_matrix(root) -> tuple[se.Matrix, float, float]:
    """Maps viewBox-space coordinates to document px space (96dpi CSS px,
    matching vpype's own internal convention), folding in any physical
    width/height <-> viewBox scale mismatch. Also returns that document-px
    (width, height) — the same page size vpype's own reader/writer would use
    for this file — since callers that need to place fresh geometry back
    into viewBox space (see compose.py) need both the matrix and the size it
    was derived from."""
    viewbox = root.get("viewBox")
    if not viewbox:
        return se.Matrix(), 0.0, 0.0
    parts = re.split(r"[ ,]+", viewbox.strip())
    if len(parts) != 4:
        return se.Matrix(), 0.0, 0.0
    try:
        minx, miny, vb_w, vb_h = (float(p) for p in parts)
    except ValueError:
        return se.Matrix(), 0.0, 0.0
    if vb_w == 0 or vb_h == 0:
        return se.Matrix(), 0.0, 0.0

    width = _length_px(root.get("width"), vb_w)
    height = _length_px(root.get("height"), vb_h)
    scale_x = width / vb_w
    scale_y = height / vb_h
    matrix = se.Matrix(scale_x, 0, 0, scale_y, -scale_x * minx, -scale_y * miny)
    return matrix, width, height


def _root_viewport_matrix(root) -> se.Matrix:
    return root_viewport_matrix(root)[0]


def _extract_digit_group(label: str | None) -> str | None:
    if not label:
        return None
    m = _LID_RE.search(label)
    return m.group() if m else None


def _toplevel_layer_ids(root) -> list[int]:
    """Index i (matching ``enumerate(root)``, i.e. position among the SVG
    root's direct children) -> vpype-style layer id. Keyed by position
    rather than ``id(element)``: lxml doesn't guarantee a stable Python
    object identity for the same underlying node across separate
    iterations, so ``id()`` of a child fetched in one pass over ``root``
    can't be relied on to match ``id()`` of "the same" child fetched in a
    later pass.

    Mirrors ``vpype.io.read_multilayer_svg``'s own grouping exactly (a
    private implementation detail there, so reimplemented rather than
    imported): each top-level ``<g>`` is a layer, matched to an id via the
    first digit group in its ``inkscape:label``, else its ``id`` attribute,
    else its appearing order among sibling groups (1-based); every
    non-group top-level element (bare ``<text>``, ``<rect>``, ...) falls
    into layer 1, same as vpype's "non-group elements go to layer 1" rule."""
    ids: list[int] = []
    group_index = 0
    for child in root:
        if _local_name(child.tag) != "g":
            ids.append(1)
            continue
        lid_str = _extract_digit_group(child.get(_INKSCAPE_LABEL)) or _extract_digit_group(child.get("id"))
        if lid_str:
            lid = int(lid_str)
            if lid == 0:
                lid = 1
        else:
            lid = group_index + 1
        group_index += 1
        ids.append(lid)
    return ids


toplevel_layer_ids = _toplevel_layer_ids
"""Public alias — used outside this module (see compose.py) to graft new
content onto the same top-level layer a given TextRun.layer_index came
from."""


def toplevel_layer_labels(root) -> dict[int, str]:
    """layer id -> the human-readable label ``compose.py`` should derive its
    new "<label> hatched"/"<label> contour" layer names from: an Inkscape
    ``inkscape:label``, else a plain ``id``, for whichever top-level ``<g>``
    first introduced that layer id (see ``_toplevel_layer_ids``). A layer id
    with no labelled group backing it (e.g. the "bare elements go to layer
    1" catch-all) is simply absent — callers fall back to a generic name."""
    labels: dict[int, str] = {}
    for child, lid in zip(root, _toplevel_layer_ids(root)):
        if lid in labels or _local_name(child.tag) != "g":
            continue
        label = child.get(_INKSCAPE_LABEL) or child.get("id")
        if label:
            labels[lid] = label
    return labels


@dataclass
class _Positions:
    """An element's ``x``/``y``/``dx``/``dy``/``rotate`` lists, and the index
    of its first character among the whole ``<text>``'s characters."""

    x: list[float] | None
    y: list[float] | None
    dx: list[float] | None
    dy: list[float] | None
    rotate: list[float] | None
    start: int | None = None


@dataclass
class _Segment:
    """One text node (an element's text or a child's tail) with everything
    that styles and positions it."""

    text: str
    preserve: bool
    props: dict
    font_size: float
    letter_spacing: float
    word_spacing: float
    transform: se.Matrix
    chain: tuple
    """The ``_Positions`` of every enclosing element that has any, outermost first."""
    shift: tuple


@dataclass
class _Context:
    block_index: int
    layer_index: int
    width: float | None
    height: float | None
    segments: list
    running_letter: float | None = None
    """Affinity mode only (see ``_affinity_spacing``): the letter-spacing
    in force at this point of the text."""


def _collect_segments(el, parent: dict, transform: se.Matrix, preserve: bool, chain: tuple, shift: tuple, ctx: _Context) -> None:
    own = _own_props(el)
    # letter-/word-spacing in em are computed where they're declared, then
    # inherited as lengths (see _inherit).
    resolved = _inherit(el, parent)
    font_size = resolved["_font_size"]
    node_transform = _parse_transform(el.get("transform")) * transform

    space = el.get(_XML_SPACE)
    node_preserve = preserve if space is None else (space == "preserve")

    lists = {
        "x": _length_list(el.get("x"), font_size, ctx.width),
        "y": _length_list(el.get("y"), font_size, ctx.height),
        "dx": _length_list(el.get("dx"), font_size, ctx.width),
        "dy": _length_list(el.get("dy"), font_size, ctx.height),
        "rotate": _length_list(el.get("rotate"), 1.0, None),
    }
    if any(v is not None for v in lists.values()):
        chain = chain + (_Positions(**lists),)
    shift = shift + _baseline_shift(own.get("baseline-shift"), resolved, font_size)
    if ctx.running_letter is not None and _local_name(el.tag) != "text" and "letter-spacing" in own:
        ctx.running_letter += _spacing_px(own["letter-spacing"], font_size)

    def add(text: str) -> None:
        ctx.segments.append(
            _Segment(
                text=text,
                preserve=node_preserve,
                props=resolved,
                font_size=font_size,
                letter_spacing=resolved.get("_letter", 0.0) if ctx.running_letter is None else ctx.running_letter,
                word_spacing=resolved.get("_word", 0.0),
                transform=node_transform,
                chain=chain,
                shift=shift,
            )
        )

    if el.text:
        add(el.text)
    for child in el:
        if _local_name(child.tag) in ("tspan", "a"):
            _collect_segments(child, resolved, node_transform, node_preserve, chain, shift, ctx)
        if child.tail:
            # Text after a child's closing tag belongs to *this* element.
            add(child.tail)


def _characters(segments: list[_Segment]) -> list[tuple[str, int]]:
    """Every rendered character of the ``<text>``, as ``(char, segment
    index)``, after white space processing across all its text nodes and
    ``text-transform``."""
    chars: list[tuple[str, int, bool]] = []  # (char, segment, collapsible space)
    after_space = True  # leading spaces of the whole text go
    word_start = True
    for si, seg in enumerate(segments):
        transform = (seg.props.get("text-transform") or "none").strip().lower()
        for ch in seg.text:
            if ch in _SPACE_CHARS:
                if seg.preserve:
                    chars.append((" ", si, False))
                    after_space = False
                elif not after_space:
                    chars.append((" ", si, True))
                    after_space = True
                word_start = True
                continue
            if transform == "uppercase":
                ch = ch.upper()
            elif transform == "lowercase":
                ch = ch.lower()
            elif transform == "capitalize" and word_start:
                ch = ch.upper()
            for c in ch:  # upper() can lengthen ("ß" → "SS")
                chars.append((c, si, False))
            after_space = False
            word_start = False
    while chars and chars[-1][2]:
        chars.pop()  # and so do trailing collapsible ones
    return [(c, si) for c, si, _ in chars]


def _value(chain: tuple, index: int, name: str) -> float | None:
    """The innermost value an element of ``chain`` gives character
    ``index`` for ``name``; ``rotate`` keeps its last value for the rest of
    the element."""
    for positions in reversed(chain):
        values = getattr(positions, name)
        if values is None:
            continue
        k = index - positions.start
        if k < len(values):
            return values[k]
        if name == "rotate":
            return values[-1]
    return None


def _runs_of(segments: list[_Segment], ctx: _Context) -> list[TextRun]:
    chars = _characters(segments)
    for index, (_ch, si) in enumerate(chars):
        for positions in segments[si].chain:
            if positions.start is None:
                positions.start = index

    runs: list[TextRun] = []
    current_segment = None
    for index, (ch, si) in enumerate(chars):
        seg = segments[si]
        x = _value(seg.chain, index, "x")
        y = _value(seg.chain, index, "y")
        dx = _value(seg.chain, index, "dx") or 0.0
        dy = _value(seg.chain, index, "dy") or 0.0
        rotate = _value(seg.chain, index, "rotate") or 0.0
        if (
            runs
            and si == current_segment
            and x is None
            and y is None
            and not dx
            and not dy
            and rotate == runs[-1].rotate
        ):
            runs[-1].text += ch
            continue
        current_segment = si
        props = seg.props
        runs.append(
            TextRun(
                text=ch,
                x=x,
                y=y,
                dx=dx,
                dy=dy,
                font_family=props.get("font-family") or "sans-serif",
                font_size=seg.font_size,
                font_weight=props.get("font-weight") or "normal",
                font_style=props.get("font-style") or "normal",
                text_anchor=props.get("text-anchor") or "start",
                fill=props.get("fill"),
                transform=seg.transform,
                block_index=ctx.block_index,
                layer_index=ctx.layer_index,
                letter_spacing=seg.letter_spacing,
                word_spacing=seg.word_spacing,
                rotate=rotate,
                baseline_shift=seg.shift,
                features=_font_features(props),
            )
        )
    for run, (_y, line_start) in zip(runs, _baselines(runs)):
        run.line_start = line_start
    return runs


def _baselines(runs: list[TextRun]) -> list[tuple[float, bool]]:
    """For each run, the y its first character sits on (before any
    baseline-shift) and whether it starts a new line (see
    ``TextRun.line_start``)."""
    out = []
    y = line_y = 0.0
    for i, run in enumerate(runs):
        y = (run.y if run.y is not None else y) + run.dy
        new_line = i == 0 or ((run.x is not None or run.y is not None) and abs(y - line_y) > 1e-6 * max(1.0, abs(y)))
        if new_line:
            line_y = y
        out.append((y, new_line))
    return out


def run_baselines(runs: list[TextRun]) -> list[float]:
    """The y each run's first character sits on, in the block's local units."""
    return [y for y, _new in _baselines(runs)]


def _inherit(el, parent: dict) -> dict:
    """``parent``'s inherited text properties, updated by what ``el`` (a
    ``<g>`` or ``<svg>`` around the text) sets: a layer group often carries
    the font of everything in it."""
    own = _own_props(el)
    resolved = {**parent, **{k: v for k, v in own.items() if k in _INHERITED_PROPS}}
    font_size = _font_size_px(own.get("font-size"), parent["_font_size"]) if "font-size" in own else parent["_font_size"]
    resolved["_font_size"] = font_size
    if "letter-spacing" in own:
        resolved["_letter"] = _spacing_px(own["letter-spacing"], font_size)
    if "word-spacing" in own:
        resolved["_word"] = _spacing_px(own["word-spacing"], font_size)
    space = el.get(_XML_SPACE)
    if space is not None:  # inherited, like CSS white-space (Affinity sets it on <svg>)
        resolved["_preserve"] = space == "preserve"
    return resolved


_AFFINITY_NAMESPACES = ("https://www.affinity.studio/", "http://www.serif.com/")


def is_affinity(root) -> bool:
    """Whether ``root`` was written by Affinity (it declares its namespace)."""
    return any(ns in _AFFINITY_NAMESPACES for ns in (root.nsmap or {}).values())


def _affinity_spacing(text_el, parent: dict) -> bool:
    """Whether ``text_el``'s ``<tspan>`` letter-spacings are Affinity's
    *running* values.

    Affinity writes letter-spacing like PDF character spacing: each
    ``<tspan>`` *changes* the spacing in force, and the change carries on
    past it. Kerning "To" by -111/1000 em at 50px comes out as
    ``<tspan style="letter-spacing:-5.54px">T</tspan><tspan
    style="letter-spacing:5.54px">o</tspan>ninosaurus``: -5.54 after the
    T, then back to 0. Read as CSS (each value on its own, as browsers do),
    the "o" gets 5.54px after it and the word opens a gap Affinity doesn't
    draw. A text the Text studio rewrote (it marks the ``<text>`` itself
    ``xml:space="preserve"``) holds plain CSS values and is read as CSS."""
    return bool(parent.get("_affinity")) and text_el.get(_XML_SPACE) is None


def resolve_affinity_letter_spacing(root) -> None:
    """Rewrites, in place, every Affinity running letter-spacing in
    ``root`` (see ``_affinity_spacing``) as the plain CSS value it stands
    for, so a browser draws the text as Affinity does. Only for showing
    the file: an export keeps the file's own markup."""
    if not is_affinity(root):
        return
    inherited = _inherit(root, {**_DEFAULT_PROPS, "_font_size": DEFAULT_FONT_SIZE, "_affinity": True})

    def walk(el, parent: dict) -> None:
        if _local_name(el.tag) == "text":
            if _affinity_spacing(el, parent):
                resolved = _inherit(el, parent)
                _rewrite_spacing(el, resolved, [resolved.get("_letter", 0.0)], resolved.get("_letter", 0.0))
            return
        resolved = _inherit(el, parent)
        for child in el:
            if isinstance(child.tag, str):
                walk(child, resolved)

    for child in root:
        if isinstance(child.tag, str):
            walk(child, inherited)


def _set_letter_spacing(el, value: float) -> None:
    kept = [d for d in (el.get("style") or "").split(";") if d.strip() and d.split(":", 1)[0].strip().lower() != "letter-spacing"]
    kept.append(f"letter-spacing:{value:.6g}px")
    el.set("style", ";".join(kept))
    if "letter-spacing" in el.attrib:
        del el.attrib["letter-spacing"]


def _rewrite_spacing(el, resolved: dict, running: list, base: float) -> None:
    """``running[0]`` is the spacing in force; ``base`` what ``el``'s own
    text gets under CSS (its inherited value)."""
    for child in list(el):
        if not isinstance(child.tag, str) or _local_name(child.tag) not in ("tspan", "a"):
            continue
        own = _own_props(child)
        child_resolved = _inherit(child, resolved)
        if "letter-spacing" in own:
            running[0] += _spacing_px(own["letter-spacing"], child_resolved["_font_size"])
        if "letter-spacing" in own or abs(running[0] - base) > 1e-9:
            _set_letter_spacing(child, running[0])
        _rewrite_spacing(child, child_resolved, running, running[0])
        if child.tail and abs(running[0] - base) > 1e-9:
            # Text after the tspan continues at the running value, which
            # CSS would reset to the parent's: wrap it to keep it.
            wrapper = etree.Element(f"{{{_SVG_NS}}}tspan")
            wrapper.text = child.tail
            child.tail = None
            _set_letter_spacing(wrapper, running[0])
            child.addnext(wrapper)


def _walk(
    el, transform: se.Matrix, blocks: list[TextBlock], layer_index: int, elements: list | None, size, parent: dict
) -> None:
    if _local_name(el.tag) == "text":
        ctx = _Context(block_index=len(blocks) + 1, layer_index=layer_index, width=size[0], height=size[1], segments=[])
        if _affinity_spacing(el, parent):
            ctx.running_letter = _inherit(el, parent).get("_letter", 0.0)
        _collect_segments(el, parent, transform, parent.get("_preserve", False), (), (), ctx)
        runs = _runs_of(ctx.segments, ctx)
        # 1-based, and only counting blocks actually kept (a <text> with no
        # real text is discarded, not numbered).
        if any(r.text for r in runs):
            blocks.append(TextBlock(runs=runs))
            if elements is not None:
                elements.append(el)
        return  # a <text> can't validly contain a nested <text>

    node_transform = _parse_transform(el.get("transform")) * transform
    inherited = _inherit(el, parent)
    for child in el:
        _walk(child, node_transform, blocks, layer_index, elements, size, inherited)


def _blocks_from_root(root, elements: list | None = None) -> list[TextBlock]:
    viewport_matrix, _width, _height = root_viewport_matrix(root)
    layer_ids = _toplevel_layer_ids(root)
    blocks: list[TextBlock] = []
    size = _viewbox_size(root)
    inherited = _inherit(root, {**_DEFAULT_PROPS, "_font_size": DEFAULT_FONT_SIZE, "_affinity": is_affinity(root)})
    for i, child in enumerate(root):
        _walk(child, viewport_matrix, blocks, layer_ids[i], elements, size, inherited)
    return blocks


def _viewbox_size(root) -> tuple[float | None, float | None]:
    """What a percentage ``x``/``y`` is relative to: the viewBox size, else
    the document's own width/height."""
    parts = re.split(r"[ ,]+", (root.get("viewBox") or "").strip())
    if len(parts) == 4:
        try:
            return float(parts[2]), float(parts[3])
        except ValueError:
            pass
    return _length(root.get("width") or "", DEFAULT_FONT_SIZE, None), _length(root.get("height") or "", DEFAULT_FONT_SIZE, None)


def extract_text_blocks(svg_path: str) -> list[TextBlock]:
    """Parse ``svg_path`` and return all text blocks in document order."""
    return _blocks_from_root(etree.parse(svg_path).getroot())


def text_elements(root) -> list[tuple]:
    """``(<text> element, TextBlock)`` for every kept block of ``root``, in
    the same order (and so with the same ``block_index``) as
    ``extract_text_blocks`` — what the Text studio edits in place."""
    elements: list = []
    blocks = _blocks_from_root(root, elements)
    return list(zip(elements, blocks))

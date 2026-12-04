"""The Text studio's editable text model, its line layout, and the writer
that puts edited text back into an SVG.

A **block** is one ``<text>`` element, as plain JSON-ready data::

    {
      "id": "s3",                      # "s<n>" for the n-th source block, "n…" for new ones
      "source": {"index": 3, "hash": "…"} | None,
      "layer": 1,                      # top-level layer id, as svg_text numbers them
      "x": 10.0, "y": 50.0,            # anchor point of the first baseline (local units)
      "align": "start" | "middle" | "end",
      "line_height": 1.25,             # × the largest font size on each line
      "width": None | 300.0,           # wrap width (local units); None = no wrapping
      "paragraphs": [[span, …], …],    # hard line breaks between paragraphs
      "deleted": False,
    }

and a **span** is a run of text sharing one style::

    {"text": "Hello", "font_family": "Arial", "font_size": 24.0,
     "font_weight": "bold", "font_style": "normal",
     "letter_spacing": 0.0, "word_spacing": 0.0, "fill": "#000"}

The source SVG is never modified: ``apply_edits`` takes the original bytes
plus the edited/new blocks and returns a working copy in which only those
``<text>`` elements are rewritten — every other byte of structure is left as
it was. Edited text is written as plain SVG 1.1 (one ``<tspan x y>`` per
line, one styled ``<tspan>`` per span), so it stays editable in Illustrator
or Inkscape, and the rest of FontHatch reads it like any other text.

Line breaking and line positions are computed here with the same HarfBuzz
shaping the hatching uses, so the studio shows exactly where the pen draws.
"""

from __future__ import annotations

import hashlib
import math
import re
import uuid
from dataclasses import dataclass
from functools import lru_cache

from lxml import etree

from .shaping import _shape_run
from .svg_text import (
    TextBlock,
    TextRun,
    _local_name,
    _parse_transform,
    root_viewport_matrix,
    run_baselines,
    text_elements,
    toplevel_layer_ids,
)

SVG_NS = "http://www.w3.org/2000/svg"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_INKSCAPE_LABEL = "{http://www.inkscape.org/namespaces/inkscape}label"

DEFAULT_LINE_HEIGHT = 1.25
ALIGNS = ("start", "middle", "end")
SPAN_DEFAULTS = {
    "text": "",
    "font_family": "sans-serif",
    "font_size": 16.0,
    "font_weight": "normal",
    "font_style": "normal",
    "letter_spacing": 0.0,
    "word_spacing": 0.0,
    "fill": None,
}
_STYLE_KEYS = tuple(k for k in SPAN_DEFAULTS if k != "text")

# Attributes and style properties of an edited <text> that the rewrite
# replaces: positions and everything a span or line now sets itself.
_LAYOUT_ATTRS = ("x", "y", "dx", "dy", "rotate", "textLength", "lengthAdjust")
_TEXT_PROPS = (
    "font",
    "font-family",
    "font-size",
    "font-weight",
    "font-style",
    "font-variant",
    "font-stretch",
    "letter-spacing",
    "word-spacing",
    "text-anchor",
    "line-height",
    "white-space",
)
_MULTI_RE = re.compile(r"[\s,]+")
_WORD_RE = re.compile(r"\S+\s*|\s+")
_ALLOWED_WEIGHTS = {"normal", "bold", "bolder", "lighter", *(str(w) for w in range(100, 1000, 100))}


class EditError(ValueError):
    """An edit that can't be applied as sent (bad data from the UI or a project)."""


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


def block_hash(block: TextBlock) -> str:
    """Fingerprint of a source block's text, to notice that the SVG changed
    under a saved edit. The characters only, not how the reader splits them
    into runs (which follows positions and styles), so a change in that
    splitting doesn't orphan edits saved in projects."""
    return hashlib.sha1("".join(r.text for r in block.runs).encode()).hexdigest()[:16]


def _span_from_run(run: TextRun, text: str | None = None) -> dict:
    return {
        "text": run.text if text is None else text,
        "font_family": run.font_family,
        "font_size": run.font_size,
        "font_weight": run.font_weight,
        "font_style": run.font_style,
        "letter_spacing": run.letter_spacing,
        "word_spacing": run.word_spacing,
        "fill": run.fill,
    }


def _merge_spans(spans: list[dict]) -> list[dict]:
    """Joins neighbouring spans that share a style; drops empty ones (but
    always keeps one, so an empty line still has a font size)."""
    merged: list[dict] = []
    for span in spans:
        if merged and all(merged[-1][k] == span[k] for k in _STYLE_KEYS):
            merged[-1] = {**merged[-1], "text": merged[-1]["text"] + span["text"]}
        elif span["text"] or not merged:
            merged.append(dict(span))
    if len(merged) > 1 and not merged[0]["text"]:
        merged.pop(0)
    return merged


def _matrix_list(matrix) -> list[float]:
    return [matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f]


def _has_per_character_positions(el) -> bool:
    for node in el.iter():
        for name in ("x", "y", "dx", "dy", "rotate"):
            value = node.get(name)
            if value and len(_MULTI_RE.split(value.strip())) > 1:
                return True
        if node is not el and _local_name(node.tag) == "textPath":
            return True
    return False


def _source_block(index: int, el, block: TextBlock) -> dict:
    lines: list[list[TextRun]] = []
    starts: list[float] = []  # each line's baseline
    for run, baseline in zip(block.runs, run_baselines(block.runs)):
        if not lines or run.line_start:
            lines.append([])
            starts.append(baseline)
        lines[-1].append(run)

    first = block.runs[0]
    x = (first.x or 0.0) + first.dx
    y = starts[0]
    paragraphs = [_merge_spans([_span_from_run(r) for r in line]) for line in lines]

    line_height = DEFAULT_LINE_HEIGHT
    if len(lines) > 1:
        size = max(s["font_size"] for s in paragraphs[1]) or 16.0
        gap = starts[1] - y
        if gap > 0:
            line_height = gap / size

    data = {
        "id": f"s{index}",
        "source": {"index": index, "hash": block_hash(block)},
        "layer": first.layer_index,
        "x": x,
        "y": y,
        "align": first.text_anchor if first.text_anchor in ALIGNS else "start",
        "line_height": round(line_height, 4),
        "width": None,
        "paragraphs": paragraphs,
        "deleted": False,
    }
    data["exact"] = _reproduces_source(data, lines, starts) and not _has_per_character_positions(el)
    data["matrix"] = _matrix_list(first.transform)
    return data


def _reproduces_source(data: dict, lines: list[list[TextRun]], starts: list[float]) -> bool:
    """True when re-laying-out ``data`` puts every line where the source
    had it, so editing this block won't visibly move anything."""
    for k, line in enumerate(lines):
        for j, run in enumerate(line):
            if j and (run.x is not None or run.y is not None or run.dx or run.dy):
                return False  # a position change mid-line (manual kerning…)
            if run.text_anchor != data["align"]:
                return False
        if k and (line[0].x is None or abs(line[0].x + line[0].dx - data["x"]) > 0.01):
            return False
    laid_out = layout_block(data)
    if len(laid_out) != len(starts):
        return False
    return all(abs(line["y"] - y) <= 0.01 * max(1.0, abs(y)) for line, y in zip(laid_out, starts))


def source_blocks(root) -> list[dict]:
    """Every text block of ``root`` (the *original* SVG), as editable blocks."""
    return [_source_block(i, el, block) for i, (el, block) in enumerate(text_elements(root), start=1)]


def read_model(svg_bytes: bytes, edits: list[dict] | None = None) -> dict:
    """The studio's view of a document: the source blocks with ``edits``
    laid over them, then the new blocks. Edits whose source block can no
    longer be found (the SVG changed) are listed under ``conflicts``."""
    root = _parse(svg_bytes)
    blocks = source_blocks(root)
    by_source = {b["source"]["index"]: k for k, b in enumerate(blocks)}
    conflicts: list[dict] = []
    new_blocks: list[dict] = []
    for edit in edits or []:
        source = edit.get("source")
        if source is None:
            new_blocks.append({**edit, "exact": True, "matrix": _matrix_list(_layer_matrix(root, edit["layer"]))})
            continue
        k = by_source.get(source["index"])
        if k is None or blocks[k]["source"]["hash"] != source["hash"]:
            conflicts.append(edit)
            continue
        blocks[k] = {**edit, "exact": True, "matrix": blocks[k]["matrix"]}
    return {"blocks": blocks + new_blocks, "conflicts": conflicts}


def _parse(svg_bytes: bytes):
    parser = etree.XMLParser(resolve_entities=False, huge_tree=True, no_network=True)
    return etree.fromstring(svg_bytes, parser)


# --------------------------------------------------------------------------
# Validation (data from the UI or a project file)
# --------------------------------------------------------------------------


def _num(value, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise EditError(f"{name} must be a number.")
    if not lo <= value <= hi:
        raise EditError(f"{name} must be between {lo:g} and {hi:g}.")
    return float(value)


def _str(value, name: str, limit: int = 200) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise EditError(f"{name} must be text.")
    return value


def normalize_span(data) -> dict:
    if not isinstance(data, dict):
        raise EditError("A span must be an object.")
    span = {**SPAN_DEFAULTS, **{k: v for k, v in data.items() if k in SPAN_DEFAULTS}}
    text = _str(span["text"], "Span text", 100_000).replace("\r", "").replace("\n", " ").replace("\t", " ")
    family = _str(span["font_family"], "Font family").strip() or "sans-serif"
    if any(ch in family for ch in ";{}<>\\"):
        raise EditError("That font family name isn't valid.")
    weight = str(span["font_weight"]).strip().lower()
    if weight not in _ALLOWED_WEIGHTS:
        raise EditError("Font weight must be normal, bold or 100–900.")
    style = _str(span["font_style"], "Font style").strip().lower()
    if style not in ("normal", "italic", "oblique"):
        raise EditError("Font style must be normal or italic.")
    fill = span["fill"]
    if fill is not None:
        fill = _str(fill, "Colour", 64).strip()
        if any(ch in fill for ch in ";{}<>\\\"'"):
            raise EditError("That colour isn't valid.")
    return {
        "text": text,
        "font_family": family,
        "font_size": _num(span["font_size"], "Font size", 0.1, 10_000),
        "font_weight": weight,
        "font_style": style,
        "letter_spacing": _num(span["letter_spacing"], "Letter spacing", -1_000, 10_000),
        "word_spacing": _num(span["word_spacing"], "Word spacing", -1_000, 10_000),
        "fill": fill or None,
    }


def normalize_block(data) -> dict:
    """A block as the UI or a project sent it, checked and cleaned. Derived
    fields (``exact``, ``matrix``) are dropped."""
    if not isinstance(data, dict):
        raise EditError("A text block must be an object.")
    source = data.get("source")
    if source is not None:
        if (
            not isinstance(source, dict)
            or not isinstance(source.get("index"), int)
            or isinstance(source.get("index"), bool)
            or source["index"] < 1
            or not isinstance(source.get("hash"), str)
        ):
            raise EditError("A text block's source reference isn't valid.")
        source = {"index": source["index"], "hash": source["hash"][:64]}
        block_id = f"s{source['index']}"
    else:
        block_id = data.get("id")
        if not isinstance(block_id, str) or not re.fullmatch(r"n[0-9a-f]{6,32}", block_id):
            block_id = new_block_id()
    layer = data.get("layer", 1)
    if isinstance(layer, bool) or not isinstance(layer, int) or not 1 <= layer <= 100_000:
        raise EditError("A text block's layer isn't valid.")
    paragraphs = data.get("paragraphs")
    if not isinstance(paragraphs, list) or not paragraphs or len(paragraphs) > 10_000:
        raise EditError("A text block needs at least one paragraph.")
    clean_paragraphs = []
    for paragraph in paragraphs:
        if not isinstance(paragraph, list) or not paragraph:
            raise EditError("Every paragraph needs at least one span.")
        clean_paragraphs.append(_merge_spans([normalize_span(s) for s in paragraph]))
    align = data.get("align", "start")
    if align not in ALIGNS:
        raise EditError("Alignment must be start, middle or end.")
    width = data.get("width")
    return {
        "id": block_id,
        "source": source,
        "layer": layer,
        "x": _num(data.get("x", 0.0), "x", -1e7, 1e7),
        "y": _num(data.get("y", 0.0), "y", -1e7, 1e7),
        "align": align,
        "line_height": _num(data.get("line_height", DEFAULT_LINE_HEIGHT), "Line spacing", 0.1, 20),
        "width": None if width is None else _num(width, "Wrap width", 1e-3, 1e7),
        "paragraphs": clean_paragraphs,
        "deleted": bool(data.get("deleted", False)),
    }


def new_block_id() -> str:
    return "n" + uuid.uuid4().hex[:12]


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------


@lru_cache(maxsize=8192)
def _measure(style: tuple, text: str) -> float:
    if not text:
        return 0.0
    span = dict(zip(_STYLE_KEYS, style))
    run = TextRun(
        text=text,
        x=0.0,
        y=0.0,
        dx=0.0,
        dy=0.0,
        font_family=span["font_family"],
        font_size=span["font_size"],
        font_weight=span["font_weight"],
        font_style=span["font_style"],
        text_anchor="start",
        fill=None,
        transform=None,
        block_index=0,
        layer_index=1,
        letter_spacing=span["letter_spacing"],
        word_spacing=span["word_spacing"],
    )
    return _shape_run(run, 0.0, 0.0).end_x


def measure(span: dict, text: str) -> float:
    """Advance width of ``text`` set in ``span``'s style, in user units."""
    return _measure(tuple(span[k] for k in _STYLE_KEYS), text)


def clear_measure_cache() -> None:
    """Call when the installed fonts change."""
    _measure.cache_clear()


def _words(spans: list[dict]) -> list[list[tuple[int, str]]]:
    """Splits a paragraph into words, each with its trailing spaces. A word
    can cross spans ("bo" + bold "ld" is one word, never broken)."""
    words: list[list[tuple[int, str]]] = []
    for si, span in enumerate(spans):
        for m in _WORD_RE.finditer(span["text"]):
            piece = m.group()
            if words and (piece[0].isspace() or not words[-1][-1][1][-1].isspace()):
                words[-1].append((si, piece))
            else:
                words.append([(si, piece)])
    return words


def _pieces_width(spans: list[dict], pieces: list[tuple[int, str]]) -> float:
    return sum(measure(spans[si], text) for si, text in pieces)


def _strip_end(pieces: list[tuple[int, str]]) -> list[tuple[int, str]]:
    pieces = list(pieces)
    while pieces:
        si, text = pieces[-1]
        stripped = text.rstrip(" ")
        if stripped:
            pieces[-1] = (si, stripped)
            break
        pieces.pop()
    return pieces


def _wrap(spans: list[dict], width: float | None) -> list[list[tuple[int, str]]]:
    if width is None:
        return [[(si, s["text"]) for si, s in enumerate(spans) if s["text"]]]
    lines: list[list[tuple[int, str]]] = []
    line: list[tuple[int, str]] = []
    used = 0.0
    for word in _words(spans):
        full = _pieces_width(spans, word)
        trimmed = _pieces_width(spans, _strip_end(word))
        if line and used + trimmed > width + 1e-9:
            lines.append(_strip_end(line))
            line, used = [], 0.0
        line.extend(word)
        used += full
    lines.append(_strip_end(line) if lines else line)
    return lines


def layout_block(block: dict) -> list[dict]:
    """Lines of ``block``, each ``{"paragraph", "x", "y", "width", "pieces":
    [(span index, text), …]}``, in the block's local units. ``x`` is the
    anchor point (``block["align"]`` says which end, or the middle);
    blank lines are included, with no pieces."""
    lines: list[dict] = []
    y = block["y"]
    for pi, spans in enumerate(block["paragraphs"]):
        for pieces in _wrap(spans, block.get("width")):
            sizes = [spans[si]["font_size"] for si, _ in pieces] or [spans[0]["font_size"]]
            if lines:
                y += block["line_height"] * max(sizes)
            lines.append(
                {
                    "paragraph": pi,
                    "x": block["x"],
                    "y": y,
                    "width": _pieces_width(spans, pieces),
                    "pieces": pieces,
                }
            )
    return lines


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------


def _fmt(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _strip_text_props(style: str | None) -> str | None:
    if not style:
        return style
    kept = []
    for decl in style.split(";"):
        if ":" not in decl:
            continue
        name = decl.split(":", 1)[0].strip().lower()
        if name not in _TEXT_PROPS:
            kept.append(decl.strip())
    return ";".join(kept) or None


def _span_style(span: dict) -> str:
    parts = [
        f"font-family:{span['font_family']}",
        f"font-size:{_fmt(span['font_size'])}px",
        f"font-weight:{span['font_weight']}",
        f"font-style:{span['font_style']}",
    ]
    if span["letter_spacing"]:
        parts.append(f"letter-spacing:{_fmt(span['letter_spacing'])}px")
    if span["word_spacing"]:
        parts.append(f"word-spacing:{_fmt(span['word_spacing'])}px")
    if span["fill"]:
        parts.append(f"fill:{span['fill']}")
    return ";".join(parts)


def _fill_text_element(el, block: dict) -> None:
    for name in _LAYOUT_ATTRS + _TEXT_PROPS:
        if name in el.attrib:
            del el.attrib[name]
    style = _strip_text_props(el.get("style"))
    if style:
        el.set("style", style)
    elif "style" in el.attrib:
        del el.attrib["style"]
    el.text = None
    for child in list(el):
        el.remove(child)
    el.set(_XML_SPACE, "preserve")

    tspan = f"{{{SVG_NS}}}tspan"
    for line in layout_block(block):
        if not line["pieces"]:
            continue  # a blank line only moves the next one down
        spans = block["paragraphs"][line["paragraph"]]
        line_el = etree.SubElement(el, tspan)
        line_el.set("x", _fmt(line["x"]))
        line_el.set("y", _fmt(line["y"]))
        line_el.set("style", f"text-anchor:{block['align']}")
        for si, text in line["pieces"]:
            piece = etree.SubElement(line_el, tspan)
            piece.set("style", _span_style(spans[si]))
            piece.text = text


def _is_empty(block: dict) -> bool:
    return not any(span["text"].strip() for spans in block["paragraphs"] for span in spans)


def _layer_container(root, layer: int, create: bool = False):
    """Where a new block of ``layer`` goes: the last top-level ``<g>`` of
    that layer, else the root itself for layer 1 (bare top-level elements
    are layer 1), else a new layer group when ``create`` is set."""
    groups = [
        child
        for child, lid in zip(root, toplevel_layer_ids(root))
        if lid == layer and _local_name(child.tag) == "g"
    ]
    if groups:
        return groups[-1]
    if layer == 1 or not create:
        return root
    group = etree.SubElement(root, f"{{{SVG_NS}}}g")
    group.set("id", f"layer{layer}")
    group.set(_INKSCAPE_LABEL, str(layer))
    return group


def _layer_matrix(root, layer: int):
    viewport, _w, _h = root_viewport_matrix(root)
    container = _layer_container(root, layer)
    if container is root:
        return viewport
    return _parse_transform(container.get("transform")) * viewport


@dataclass
class Applied:
    svg: bytes
    """The working SVG."""
    conflicts: list[dict]
    """Edits that couldn't be applied because their source block changed."""
    order: list[str]
    """Block id of every text block of ``svg``, in document order — so
    ``order[run.block_index - 1]`` names the block a parsed run belongs to."""


def apply_edits(svg_bytes: bytes, edits: list[dict]) -> Applied:
    """The working SVG: ``svg_bytes`` (the original) with every edited block
    rewritten, deleted ones removed and new ones added."""
    root = _parse(svg_bytes)
    pairs = text_elements(root)
    # Holding the elements keeps lxml's proxies (and so their hashes) stable.
    ids = {el: f"s{i}" for i, (el, _block) in enumerate(pairs, start=1)}
    conflicts: list[dict] = []
    for edit in edits:
        source = edit.get("source")
        if source is None:
            if edit.get("deleted") or _is_empty(edit):
                continue
            el = etree.SubElement(_layer_container(root, edit["layer"], create=True), f"{{{SVG_NS}}}text")
            _fill_text_element(el, edit)
            ids[el] = edit["id"]
            continue
        index = source["index"]
        if not 1 <= index <= len(pairs) or block_hash(pairs[index - 1][1]) != source["hash"]:
            conflicts.append(edit)
            continue
        el = pairs[index - 1][0]
        if edit.get("deleted") or _is_empty(edit):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)
            continue
        _fill_text_element(el, edit)
    order = [ids.get(el, "") for el, _block in text_elements(root)]
    if not edits:
        return Applied(svg=svg_bytes, conflicts=[], order=order)
    out = etree.tostring(root.getroottree(), xml_declaration=True, encoding="UTF-8")
    return Applied(svg=out, conflicts=conflicts, order=order)

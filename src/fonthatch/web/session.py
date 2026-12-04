"""Per-upload state and rendering for the browser UI.

A `DocumentSession` owns one uploaded SVG: its extracted glyph/shape
outlines (the expensive shaping step, done once per upload), and the
`render_cache` that `layers.add_text_hatched_layers` fills in — so a
redraw after moving one slider only re-hatches the layers whose own
effective settings changed, exactly the way the vsketch GUI's cache works.

Everything the browser sends is in millimetres; `core` works in CSS px
(96 dpi), the same unit the CLI converts every length option into via
``vpype.convert_length``. `render_params_from_json` is the one place that
conversion happens.

Rendering goes through the same two routes `pipeline.process_svg` uses —
`compose.compose_svg` for the untouched-passthrough output, or
`layers.build_document_per_layer` + `occlusion.apply_occlusion` when hidden
line removal is on — so Export writes byte-for-byte what the CLI would.
The *preview* variant additionally tags elements with ``data-fh-*``
attributes (which layers were generated, which originals were hidden) so
the browser can toggle them without having to guess.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import matplotlib.font_manager as fm
import vpype
from lxml import etree

from ..core import font_resolve
from ..core.accents import mark_font_name, unmark_font_name
from ..core.compose import compose_svg, replaced_originals
from ..core.hatch import ContourMode, FillType, HatchParams
from ..core.layers import DEFAULT_QUANTIZATION, _render_cache_key, build_document_per_layer
from ..core.occlusion import OccultParams, apply_occlusion
from ..core.pipeline import extract_all_outlines
from ..core.render import RenderMode, RenderParams, normalize_color
from ..core.shapes import ShapeRun
from ..core.svg_output import render_svg, set_display_none
from ..core.svg_text import (
    _length_px,
    resolve_affinity_letter_spacing,
    root_viewport_matrix,
    toplevel_layer_ids,
    toplevel_layer_labels,
)
from ..core.text_edit import (
    EditError,
    _layer_matrix,
    apply_edits,
    clear_measure_cache,
    layout_block,
    normalize_block,
    read_model,
)

PX_PER_MM = 96 / 25.4

MAX_SVG_BYTES = 25 * 1024 * 1024
MAX_FONT_BYTES = 40 * 1024 * 1024
MAX_SESSIONS = 8
MAX_TEXT_BLOCKS = 5000
RECENT_SETTINGS_KEPT = 12
"""How many distinct hatch-setting combinations each document keeps
rendered glyphs for. Every value a slider lands on used to stay cached for
the life of the document (measured: +90 MB over 20 pen widths on one page);
this keeps undo and flipping between recent values instant while letting
the rest go."""
FRAGMENT_CACHE_SIZE = 48
"""Serialized per-layer groups kept per document (see compose.compose_svg)."""

DEFAULTS_MM: dict = {
    "mode": RenderMode.HATCH.value,
    "fill_type": FillType.SPIRALING.value,
    "spacing": 1.0,
    "fill_spacing": None,
    "inset": 0.0,
    "angle": 45.0,
    "pen_width": 0.3,
    "merge_ends": True,
    "zigzag_passes": 1,
    "merge_tolerance": 0.0,
    "guarantee_coverage": True,
    "singleline_font": "futural",
    "singleline_round_corners": False,
    "draw_contour": True,
    "draw_hatch": True,
    "contour_separate_layer": False,
    "contour_mode": ContourMode.OUTER.value,
    "color": None,
    "contour_color": None,
    "optimize_travel": True,
}
"""The CLI's own defaults (``fonthatch --help``), in millimetres. Not
`RenderParams()`'s: those are raw px values (``pen_width=0.3`` there is
0.3px, about 0.08mm), which is not what anyone typing "0.3" into a
millimetre field means."""

_RANGES_MM = {
    "pen_width": (0.05, 10.0),
    "spacing": (0.05, 50.0),
    "fill_spacing": (0.05, 50.0),
    "inset": (0.0, 50.0),
    "merge_tolerance": (0.0, 20.0),
    "angle": (-360.0, 360.0),
}
"""Clamps on everything numeric. The lower bounds are not cosmetic: a ring
or row spacing of 0 makes the offset loops in hatch.py run to their
2000-ring safety cap on every glyph, which reads as a hung server."""

_EXTERNAL_ENTITY_RE = re.compile(rb"<!ENTITY\s+%?\s*[^\s>]+\s+(SYSTEM|PUBLIC)\b", re.IGNORECASE)
_GENERATED_ID_RE = re.compile(r"^fonthatch-(hatched|contour)-(\d+)(?:-\d+)?$")
_VPYPE_LAYER_ID_RE = re.compile(r"^layer(\d+)$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_GENERIC_FAMILIES = {"serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui"}


class BadRequest(ValueError):
    """Invalid input from the browser — reported back as a 400 with this message."""


class Superseded(RuntimeError):
    """A newer render request for the same document arrived while this one
    was waiting its turn; the browser has already moved on from it."""


# --- parameters -------------------------------------------------------------


def _number(data: dict, key: str) -> float:
    value = data.get(key, DEFAULTS_MM[key])
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise BadRequest(f"{key} must be a number, got {value!r}") from None
    if not math.isfinite(value):
        raise BadRequest(f"{key} must be a finite number")
    lo, hi = _RANGES_MM.get(key, (-math.inf, math.inf))
    return min(max(value, lo), hi)


def _choice(data: dict, key: str, enum):
    value = data.get(key, DEFAULTS_MM[key])
    try:
        return enum(value)
    except ValueError:
        options = ", ".join(m.value for m in enum)
        raise BadRequest(f"{key} must be one of {options}, got {value!r}") from None


def _flag(data: dict, key: str) -> bool:
    return bool(data.get(key, DEFAULTS_MM[key]))


def _color(data: dict, key: str) -> str | None:
    """``#rrggbb`` or nothing (empty/None = the automatic colour)."""
    value = data.get(key)
    try:
        return normalize_color(value)
    except ValueError:
        raise BadRequest(f"{key} must be a #rrggbb colour, got {value!r}") from None


def render_params_from_json(data: dict | None) -> RenderParams:
    """Browser settings (millimetres) -> a px-based `RenderParams`."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise BadRequest("settings must be an object")

    fill_spacing = data.get("fill_spacing")
    fill_spacing_px = None if not fill_spacing else _number(data, "fill_spacing") * PX_PER_MM

    font = unmark_font_name(str(data.get("singleline_font", DEFAULTS_MM["singleline_font"])))
    if font not in vpype.FONT_NAMES:
        raise BadRequest(f"unknown single-line font {font!r}")

    try:
        passes = int(data.get("zigzag_passes", 1))
    except (TypeError, ValueError):
        raise BadRequest("zigzag_passes must be 1, 2 or 3") from None

    return RenderParams(
        mode=_choice(data, "mode", RenderMode),
        hatch=HatchParams(
            fill_type=_choice(data, "fill_type", FillType),
            spacing=_number(data, "spacing") * PX_PER_MM,
            fill_spacing=fill_spacing_px,
            inset=_number(data, "inset") * PX_PER_MM,
            angle=_number(data, "angle"),
            pen_width=_number(data, "pen_width") * PX_PER_MM,
            merge_ends=_flag(data, "merge_ends"),
            zigzag_passes=min(max(passes, 1), 3),
            merge_tolerance=_number(data, "merge_tolerance") * PX_PER_MM,
            guarantee_coverage=_flag(data, "guarantee_coverage"),
        ),
        singleline_font=font,
        singleline_round_corners=_flag(data, "singleline_round_corners"),
        draw_contour=_flag(data, "draw_contour"),
        draw_hatch=_flag(data, "draw_hatch"),
        contour_separate_layer=_flag(data, "contour_separate_layer"),
        contour_mode=_choice(data, "contour_mode", ContourMode),
        color=_color(data, "color"),
        contour_color=_color(data, "contour_color"),
        optimize_travel=_flag(data, "optimize_travel"),
    )


def layer_params_from_json(data: dict | None, defaults: dict | None) -> dict[int, RenderParams]:
    """``{"2": {...}}`` -> ``{2: RenderParams}``. Each override is laid over
    the shared defaults first, so a partial override object is fine."""
    if not data:
        return {}
    if not isinstance(data, dict):
        raise BadRequest("layers must be an object keyed by layer number")
    out: dict[int, RenderParams] = {}
    for key, value in data.items():
        try:
            layer = int(key)
        except (TypeError, ValueError):
            raise BadRequest(f"layer key {key!r} is not a number") from None
        if not isinstance(value, dict):
            raise BadRequest(f"settings for layer {layer} must be an object")
        out[layer] = render_params_from_json({**(defaults or {}), **value})
    return out


def occult_params_from_json(data: dict | None) -> OccultParams:
    data = data or {}
    if not isinstance(data, dict):
        raise BadRequest("occult must be an object")
    return OccultParams(
        enabled=bool(data.get("enabled", False)),
        ignore_layers=bool(data.get("ignore_layers", False)),
        across_layers=bool(data.get("across_layers", False)),
        keep_occulted=bool(data.get("keep_occulted", False)),
    )


# --- uploads ------------------------------------------------------------------


def safe_filename(name: str | None, suffix: str) -> str:
    base = Path(name or "").name
    base = _SAFE_NAME_RE.sub("_", base).strip(" .") or "document"
    if not base.lower().endswith(suffix):
        base += suffix
    return base[:120]


def validate_svg_bytes(data: bytes) -> None:
    """Refuses anything that isn't an SVG document, and any document
    declaring an *external* entity — the one construct that would let a
    crafted file make lxml (whose default parser resolves entities) read
    some other file on this machine into the output. Internal entities, as
    old Illustrator exports declare, are fine and still accepted."""
    if not data.strip():
        raise BadRequest("The file is empty.")
    if len(data) > MAX_SVG_BYTES:
        raise BadRequest(f"The file is larger than {MAX_SVG_BYTES // (1024 * 1024)} MB.")
    if _EXTERNAL_ENTITY_RE.search(data):
        raise BadRequest("This SVG declares an external entity, which FontHatch refuses to load.")
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
        root = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise BadRequest(f"This isn't a valid SVG file: {exc}") from None
    if etree.QName(root).localname != "svg":
        raise BadRequest("This file is XML, but its root element isn't <svg>.")


def read_svg_file(path: str | Path) -> bytes:
    """The bytes of an SVG on disk. Only ``.svg`` files are read: a path
    comes from a dialog or a project file, never straight from a page."""
    path = Path(path)
    if path.suffix.lower() != ".svg":
        raise BadRequest(f"{path.name} isn't an SVG file.")
    try:
        if path.stat().st_size > MAX_SVG_BYTES:
            raise BadRequest(f"{path.name} is larger than {MAX_SVG_BYTES // (1024 * 1024)} MB.")
        return path.read_bytes()
    except OSError as exc:
        raise BadRequest(f"Couldn't read {path.name}: {exc.strerror or exc}") from None


# --- fonts ----------------------------------------------------------------------


def _clear_font_caches() -> None:
    font_resolve.resolve_font.cache_clear()
    font_resolve._fallback_candidates.cache_clear()
    font_resolve._face_names.cache_clear()
    cached = getattr(fm.FontManager, "_findfont_cached", None)
    if cached is not None and hasattr(cached, "cache_clear"):
        cached.cache_clear()


def register_font_file(path: Path) -> list[str]:
    """Makes a user-supplied font file resolvable by family name for the
    rest of this process, and returns the family name(s) it provides."""
    before = {id(entry) for entry in fm.fontManager.ttflist}
    try:
        fm.fontManager.addfont(str(path))
    except Exception as exc:  # matplotlib raises a mix of RuntimeError/OSError/ValueError
        raise BadRequest(f"Couldn't read that font file: {exc}") from None
    added = [entry.name for entry in fm.fontManager.ttflist if id(entry) not in before]
    _clear_font_caches()
    return sorted(set(added))


def font_status(family: str, weight: str, style: str) -> dict:
    """How a requested CSS font-family list resolves on this machine:
    ``ok`` (its first family is installed), ``substituted`` (a later entry in
    the list was used instead) or ``missing`` (nothing in the list is
    installed, so matplotlib's default font is drawn instead)."""
    families = font_resolve._split_family_list(family) or ["sans-serif"]
    weight_n = font_resolve._normalize_weight(weight)
    style_n = font_resolve._normalize_style(style)
    log = logging.getLogger("matplotlib.font_manager")
    previous = log.level
    log.setLevel(logging.ERROR)
    try:
        matched_index = None
        for index, name in enumerate(families):
            # By family name, or as one face's PostScript/full name ("ArialMT").
            if font_resolve._find_face(name, weight_n, style_n) is None:
                continue
            matched_index = index
            break
        resolved = font_resolve.resolve_font(family, weight, style)
    finally:
        log.setLevel(previous)

    if matched_index == 0:
        status = "ok"
    elif matched_index is not None:
        status = "substituted"
    else:
        status = "missing"
    requested = families[0]
    if status == "substituted" and requested.lower() in _GENERIC_FAMILIES:
        status = "ok"
    return {
        "family": family,
        "requested": requested,
        "weight": weight,
        "style": style,
        "status": status,
        "file": Path(resolved.path).name,
    }


# --- sessions -------------------------------------------------------------------


@dataclass
class RenderResult:
    svg: str
    elapsed_ms: int


class _LruCache(OrderedDict):
    """A dict that forgets its least recently used entries past ``limit``."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    def get(self, key, default=None):
        if key not in self:
            return default
        self.move_to_end(key)
        return self[key]

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.limit:
            self.popitem(last=False)


class DocumentSession:
    def __init__(
        self, session_id: str, directory: Path, filename: str, data: bytes, source_path: Path | None = None
    ) -> None:
        self.id = session_id
        self.directory = directory
        self.name = filename
        self.path = directory / filename
        # Where the file lives on disk, when it was opened from a path rather
        # than uploaded — what a saved project links to.
        self.source_path = source_path
        # The file as opened, never modified: the Text studio's edits are
        # applied to it afresh each time, into ``path`` (the working copy
        # that rendering and export read).
        self.original = data
        self.text_edits: list[dict] = []
        self.text_conflicts: list[dict] = []
        self.text_order: list[str] = apply_edits(data, []).order
        self.path.write_bytes(data)
        self.lock = threading.Lock()
        self.generation = 0
        self.last_used = time.monotonic()
        self.render_cache: dict[tuple, tuple] = {}
        self.fragment_cache = _LruCache(FRAGMENT_CACHE_SIZE)
        self._recent_settings: OrderedDict[tuple, None] = OrderedDict()
        self._base_document: vpype.Document | None = None
        self.outlines = []
        self.reload()

    # Shaping/outline extraction depends only on the file (and on which
    # fonts are installed), never on the hatch settings — so it's done once
    # per upload, and again only when a font is added.
    def reload(self) -> None:
        with self.lock:
            try:
                self.outlines = extract_all_outlines(str(self.path))
            except Exception as exc:
                raise BadRequest(f"FontHatch couldn't read the text in this SVG: {exc}") from exc
            self.render_cache.clear()
            self.fragment_cache.clear()
            self._recent_settings.clear()
            self._base_document = None

    # --- Text studio ------------------------------------------------------------

    def set_text_edits(self, edits) -> None:
        """Replaces the Text studio's edits (one entry per edited or new
        block) and rebuilds the working copy from the original. If the
        result can't be read, the previous edits are kept."""
        if not isinstance(edits, list) or len(edits) > MAX_TEXT_BLOCKS:
            raise BadRequest("The text edits must be a list of blocks.")
        try:
            clean = {}
            for edit in edits:
                block = normalize_block(edit)
                clean[block["id"]] = block
        except EditError as exc:
            raise BadRequest(str(exc)) from None
        previous = (self.text_edits, self.text_conflicts, self.text_order)
        self._write_working(list(clean.values()))
        try:
            self.reload()
        except BadRequest:
            self._write_working(previous[0])
            self.reload()
            raise

    def refresh_text(self) -> None:
        """Re-lays-out the edited text (after the installed fonts changed)."""
        if self.text_edits:
            self._write_working(self.text_edits)

    def _write_working(self, edits: list[dict]) -> None:
        applied = apply_edits(self.original, edits)
        with self.lock:
            temp = self.path.with_name(f".{self.path.name}.next")
            temp.write_bytes(applied.svg)
            os.replace(temp, self.path)
            self.text_edits = edits
            self.text_conflicts = applied.conflicts
            self.text_order = applied.order

    def working_svg(self) -> bytes:
        with self.lock:
            return self.path.read_bytes()

    def text_model(self) -> dict:
        """Everything the Text studio draws and edits: the blocks (source
        blocks with the edits over them, then new ones), each with its laid
        out lines, its local → viewBox matrix and its box in viewBox units;
        the glyph outlines of each block as SVG path data in viewBox units;
        the layers a new block can go into."""
        with self.lock:
            edits, order, outlines = list(self.text_edits), list(self.text_order), list(self.outlines)
        model = read_model(self.original, edits)
        root = etree.fromstring(self.original, etree.XMLParser(resolve_entities=False, huge_tree=True))
        viewport, _w, _h = root_viewport_matrix(root)
        inverse = ~viewport

        paths: dict[str, list[str]] = {}
        bounds: dict[str, tuple] = {}
        for glyph in outlines:
            if isinstance(glyph.run, ShapeRun) or glyph.polygon is None or glyph.polygon.is_empty:
                continue
            index = glyph.run.block_index - 1
            block_id = order[index] if 0 <= index < len(order) else ""
            if not block_id:
                continue
            paths.setdefault(block_id, []).append(_polygon_path(glyph.polygon, inverse))
            bounds[block_id] = _union_bounds(bounds.get(block_id), glyph.polygon.bounds)

        import svgelements as se

        blocks = []
        for block in model["blocks"]:
            view = se.Matrix(*block["matrix"]) * inverse
            lines = layout_block(block)
            box = None
            if block["id"] in bounds:
                box = _to_viewbox(bounds[block["id"]], inverse)
            elif not block.get("deleted"):
                box = _approx_box(block, lines, view)
            blocks.append(
                {
                    **block,
                    "view_matrix": [view.a, view.b, view.c, view.d, view.e, view.f],
                    "lines": [{**line, "pieces": [list(p) for p in line["pieces"]]} for line in lines],
                    "bbox": box,
                }
            )

        labels = toplevel_layer_labels(root)
        layer_ids = list(dict.fromkeys(toplevel_layer_ids(root))) or [1]
        layers = []
        for lid in layer_ids:
            m = _layer_matrix(root, lid) * inverse
            layers.append(
                {"id": lid, "label": labels.get(lid, f"Layer {lid}"), "view_matrix": [m.a, m.b, m.c, m.d, m.e, m.f]}
            )
        return {
            "blocks": blocks,
            "edits": edits,
            "conflicts": model["conflicts"],
            "glyphs": {block_id: " ".join(parts) for block_id, parts in paths.items()},
            "layers": layers,
        }

    def _base(self) -> vpype.Document:
        if self._base_document is None:
            self._base_document = vpype.read_multilayer_svg(str(self.path), quantization=DEFAULT_QUANTIZATION)
        return self._base_document

    def describe(self) -> dict:
        root = etree.parse(str(self.path), etree.XMLParser(resolve_entities=False, huge_tree=True)).getroot()
        matrix, doc_w, doc_h = root_viewport_matrix(root)
        viewbox = _viewbox(root)
        if viewbox is None:
            w = _length_px(root.get("width"), 0.0)
            h = _length_px(root.get("height"), 0.0)
            viewbox = [0.0, 0.0, w, h]
            size_px = [w, h]
        else:
            size_px = [doc_w, doc_h]
        if not size_px[0] or not size_px[1]:
            bounds = _outline_bounds(self.outlines)
            if bounds is not None:
                size_px = [max(bounds[2], 1.0) + 10, max(bounds[3], 1.0) + 10]
            else:
                size_px = [800.0, 600.0]
            viewbox = [0.0, 0.0, *size_px]
        inverse = ~matrix

        labels = toplevel_layer_labels(root)
        order = list(dict.fromkeys(toplevel_layer_ids(root)))

        groups: dict[int, dict] = {}
        seen_runs: set[int] = set()
        fonts: dict[tuple[str, str, str], dict] = {}
        for glyph in self.outlines:
            layer = glyph.run.layer_index
            entry = groups.setdefault(layer, {"texts": [], "glyphs": 0, "shapes": 0, "bounds": None, "block": None})
            is_shape = isinstance(glyph.run, ShapeRun)
            if is_shape:
                entry["shapes"] += 1
            elif glyph.polygon is not None and not glyph.polygon.is_empty:
                entry["glyphs"] += 1
            if glyph.polygon is not None and not glyph.polygon.is_empty:
                entry["bounds"] = _union_bounds(entry["bounds"], glyph.polygon.bounds)
            if not is_shape and id(glyph.run) not in seen_runs:
                seen_runs.add(id(glyph.run))
                run = glyph.run
                if entry["block"] is not None and entry["block"] != run.block_index:
                    entry["texts"].append("\n")
                elif entry["block"] == run.block_index and run.line_start:
                    entry["texts"].append("\n")  # a new line of the same text
                entry["block"] = run.block_index
                entry["texts"].append(run.text)
                key = (run.font_family, run.font_weight, run.font_style)
                if key not in fonts:
                    fonts[key] = {**font_status(*key), "layers": set()}
                fonts[key]["layers"].add(layer)

        layers = []
        for layer in order + sorted(set(groups) - set(order)):
            entry = groups.get(layer)
            if entry is None:
                continue
            text = re.sub(r"[ \t]+", " ", "".join(entry["texts"])).strip()
            layers.append(
                {
                    "id": layer,
                    "label": labels.get(layer, f"Layer {layer}"),
                    "text": text,
                    "glyphs": entry["glyphs"],
                    "shapes": entry["shapes"],
                    "bbox": _to_viewbox(entry["bounds"], inverse) if entry["bounds"] else None,
                }
            )

        warnings = []
        if not layers:
            warnings.append("No text found — there's nothing in this file to hatch.")

        return {
            "id": self.id,
            "name": self.name,
            "source_path": str(self.source_path) if self.source_path else None,
            "text_edited": bool(self.text_edits),
            "text_conflicts": len(self.text_conflicts),
            "viewbox": viewbox,
            "size_px": size_px,
            "size_mm": [round(size_px[0] / PX_PER_MM, 1), round(size_px[1] / PX_PER_MM, 1)],
            "layers": layers,
            "fonts": [{**f, "layers": sorted(f["layers"])} for f in fonts.values()],
            "warnings": warnings,
        }

    def begin(self) -> int:
        """Claims the next render generation for a request that just arrived."""
        with _generation_lock:
            self.generation += 1
            return self.generation

    def render(
        self,
        generation: int | None,
        params: RenderParams,
        layer_params: dict[int, RenderParams],
        occult: OccultParams,
        *,
        preview: bool,
    ) -> RenderResult:
        with self.lock:
            if generation is not None and generation != self.generation:
                raise Superseded()
            self.last_used = time.monotonic()
            started = time.perf_counter()
            if occult.enabled:
                svg = self._render_occulted(params, layer_params, occult, preview)
            else:
                svg = self._render_composed(params, layer_params, preview)
            self._forget_old_settings(params, layer_params)
            return RenderResult(svg=svg, elapsed_ms=round((time.perf_counter() - started) * 1000))

    def _forget_old_settings(self, params: RenderParams, layer_params: dict[int, RenderParams]) -> None:
        """Drops cached glyph renders for all but the most recently used
        :data:`RECENT_SETTINGS_KEPT` setting combinations."""
        for p in (params, *layer_params.values()):
            key = _render_cache_key(p)
            self._recent_settings.pop(key, None)
            self._recent_settings[key] = None
        while len(self._recent_settings) > RECENT_SETTINGS_KEPT:
            self._recent_settings.popitem(last=False)
        stale = [key for key in self.render_cache if key[1] not in self._recent_settings]
        for key in stale:
            del self.render_cache[key]

    def _render_composed(self, params: RenderParams, layer_params: dict[int, RenderParams], preview: bool) -> str:
        # Only layers with settings of their own are hatched and replaced;
        # every other layer is exported exactly as it is in the file.
        edited = set(layer_params)
        root = compose_svg(
            str(self.path),
            self.outlines,
            params,
            layer_render_params=layer_params,
            render_cache=self.render_cache,
            remove_originals=not preview,
            fragment_cache=self.fragment_cache,
            layers=edited,
        )
        if preview:
            # Affinity's letter-spacing means something else than the
            # browser reads (see svg_text._affinity_spacing): show the text
            # as the file's author saw it, as the hatching places it.
            resolve_affinity_letter_spacing(root)
            for el in root.iter():
                match = _GENERATED_ID_RE.match(el.get("id") or "") if isinstance(el.tag, str) else None
                if match:
                    el.set("data-fh-kind", match.group(1))
                    el.set("data-fh-layer", match.group(2))
                    parent = el.getparent()
                    if parent is not None and parent is not root:
                        parent.set("data-fh-host", "1")
            # The export removes these; the preview hides them instead and
            # marks them, so the browser can bring them back on demand.
            for el in replaced_originals(root, params, layer_params, edited):
                set_display_none(el)
                el.set("data-fh-original", "1")
        return etree.tostring(root, xml_declaration=True, encoding="utf-8", standalone=False).decode("utf-8")

    def _render_occulted(
        self, params: RenderParams, layer_params: dict[int, RenderParams], occult: OccultParams, preview: bool
    ) -> str:
        document, text_id, layer_ids = build_document_per_layer(
            str(self.path),
            self.outlines,
            params,
            layer_render_params=layer_params,
            render_cache=self.render_cache,
            base_document=self._base(),
            label_layers=True,
        )
        before = set(document.ids())
        document = apply_occlusion(document, occult, mask_layer_ids=(text_id,))
        added = set(document.ids()) - before
        svg = render_svg(document, hidden_layer_ids=[text_id])
        if not preview:
            return svg

        kinds: dict[int, tuple[str, int]] = {}
        for source_layer, (hatched_id, contour_id) in layer_ids.items():
            kinds[hatched_id] = ("hatched", source_layer)
            if contour_id is not None:
                kinds[contour_id] = ("contour", source_layer)
        for layer_id in added:
            kinds[layer_id] = ("occulted", 0)

        root = etree.fromstring(svg.encode("utf-8"))
        for el in root:
            match = _VPYPE_LAYER_ID_RE.match(el.get("id") or "")
            if not match:
                continue
            layer_id = int(match.group(1))
            if layer_id == text_id:
                el.set("data-fh-original", "1")
            elif layer_id in kinds:
                kind, source_layer = kinds[layer_id]
                el.set("data-fh-kind", kind)
                el.set("data-fh-layer", str(source_layer))
        return etree.tostring(root, xml_declaration=True, encoding="utf-8", standalone=False).decode("utf-8")

    def close(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)


_generation_lock = threading.Lock()


def _viewbox(root) -> list[float] | None:
    raw = root.get("viewBox")
    if not raw:
        return None
    parts = re.split(r"[ ,]+", raw.strip())
    if len(parts) != 4:
        return None
    try:
        values = [float(p) for p in parts]
    except ValueError:
        return None
    return values if values[2] > 0 and values[3] > 0 else None


def _union_bounds(a, b):
    if a is None:
        return tuple(b)
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _outline_bounds(outlines):
    bounds = None
    for glyph in outlines:
        if glyph.polygon is not None and not glyph.polygon.is_empty:
            bounds = _union_bounds(bounds, glyph.polygon.bounds)
    return bounds


def _polygon_path(geometry, inverse) -> str:
    """A shapely (multi)polygon in document px as SVG path data in viewBox units."""
    a, b, c, d, e, f = inverse.a, inverse.b, inverse.c, inverse.d, inverse.e, inverse.f
    parts = []
    polygons = getattr(geometry, "geoms", [geometry])
    for polygon in polygons:
        if polygon.geom_type != "Polygon":
            continue
        for ring in (polygon.exterior, *polygon.interiors):
            coords = list(ring.coords)
            if len(coords) < 3:
                continue
            points = [f"{a * x + c * y + e:.3f} {b * x + d * y + f:.3f}" for x, y in coords[:-1]]
            parts.append("M" + "L".join(points) + "Z")
    return "".join(parts)


def _approx_box(block: dict, lines: list[dict], view) -> list[float] | None:
    """A box for a block with no glyphs to measure (nothing typed yet, or no
    font): from its lines, one font size tall each, in viewBox units."""
    import svgelements as se

    size = max((s["font_size"] for spans in block["paragraphs"] for s in spans), default=16.0)
    corners = []
    for line in lines or [{"x": block["x"], "y": block["y"], "width": 0.0}]:
        width = max(line["width"], size * 0.6)
        left = line["x"] - {"start": 0.0, "middle": width / 2, "end": width}[block["align"]]
        for x in (left, left + width):
            for y in (line["y"] - size * 0.8, line["y"] + size * 0.2):
                corners.append(se.Point(x, y) * view)
    xs = [p.x for p in corners]
    ys = [p.y for p in corners]
    return [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]


def _to_viewbox(bounds, inverse) -> list[float]:
    """Document-px bounds -> viewBox-unit ``[x, y, w, h]``."""
    import svgelements as se

    corners = [se.Point(x, y) * inverse for x in (bounds[0], bounds[2]) for y in (bounds[1], bounds[3])]
    xs = [p.x for p in corners]
    ys = [p.y for p in corners]
    return [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]


class SessionStore:
    """In-memory map of open documents, each backed by its own temp dir.
    Bounded: opening a ninth document drops the one used longest ago."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path(tempfile.mkdtemp(prefix="fonthatch-web-"))
        self.fonts_dir = self.root / "fonts"
        self.fonts_dir.mkdir(parents=True, exist_ok=True)
        self._sessions: dict[str, DocumentSession] = {}
        self._lock = threading.Lock()

    def open(self, filename: str | None, data: bytes, source_path: Path | None = None) -> DocumentSession:
        validate_svg_bytes(data)
        session_id = uuid.uuid4().hex[:12]
        directory = self.root / session_id
        directory.mkdir(parents=True)
        try:
            session = DocumentSession(session_id, directory, safe_filename(filename, ".svg"), data, source_path)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        with self._lock:
            self._sessions[session_id] = session
            while len(self._sessions) > MAX_SESSIONS:
                oldest = min(self._sessions.values(), key=lambda s: s.last_used)
                self._sessions.pop(oldest.id).close()
        return session

    def open_path(self, path: str | Path) -> DocumentSession:
        """Opens an SVG from disk, remembering where it came from."""
        return self.open(Path(path).name, read_svg_file(path), Path(path).resolve())

    def get(self, session_id: str) -> DocumentSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def close(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            session.close()

    def add_font(self, filename: str | None, data: bytes) -> list[str]:
        if not data:
            raise BadRequest("The font file is empty.")
        if len(data) > MAX_FONT_BYTES:
            raise BadRequest("That font file is too large.")
        name = safe_filename(filename, Path(filename or "").suffix.lower() or ".ttf")
        if Path(name).suffix.lower() not in {".ttf", ".otf", ".ttc", ".otc"}:
            raise BadRequest("Use a .ttf, .otf or .ttc font file.")
        path = self.fonts_dir / f"{uuid.uuid4().hex[:8]}-{name}"
        path.write_bytes(data)
        families = register_font_file(path)
        clear_measure_cache()
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.refresh_text()
            session.reload()
        return families

    def shutdown(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()
        shutil.rmtree(self.root, ignore_errors=True)


def font_families() -> list[str]:
    """Every installed font family (and any added from the page), sorted."""
    names = {entry.name for entry in fm.fontManager.ttflist if entry.name and not entry.name.startswith(".")}
    return sorted(names, key=str.casefold)


def hershey_font_list() -> list[dict]:
    return [{"id": name, "accented": mark_font_name(name) != name} for name in vpype.FONT_NAMES]

"""The font-to-plotter step for the Affinity script (``affinity/FontHatch.js``).

Affinity's scripting runtime can't run Python and can't POST a request body,
and its scripts may only touch files on the Desktop. So the script exports
its selection as an SVG into ``~/Desktop/FontHatch/``, then asks a running
FontHatch with a plain GET naming that file, the settings (as JSON in the
query string) and the document's DPI. It gets back the pen strokes as plain
coordinates and draws them itself as Affinity curves — scripts have no way
to import an SVG either.

Coordinates are in the exported SVG's own user units (its viewBox space).
Affinity writes those as its spread units, shifted so the selection's base
box starts at the viewBox origin, so the script only has to add that box's
origin back. Its viewBox is rounded to whole units, which is why this isn't
done as fractions of the page: stretched over the unrounded box, they would
drift by up to a unit.

``chars`` limits the strokes to some of the characters, for a selection
made inside a text box with the Text tool: Affinity's export of it is the
whole box, so the glyphs outside the selection are dropped here. The ranges
count *non-space* characters only, in reading order — the export splits
lines into separate ``<text>`` elements and may drop the spaces at their
ends, but every visible character is still there, in the same order.

``dpi`` says how many of those units make an inch, so millimetre settings
(spacing, pen width) come out at their real size: Affinity writes
``width="100%"``, which says nothing about it.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import numpy as np
import vpype
from lxml import etree

from ..core.layers import add_text_hatched_layers
from ..core.pipeline import extract_glyph_outlines
from ..core.render import RenderParams
from ..core.svg_text import root_viewport_matrix
from .session import BadRequest, read_svg_file, render_params_from_json, validate_svg_bytes

EXPORT_FOLDER_NAME = "FontHatch"
"""The Desktop subfolder the Affinity script exports into. The only folder
``/api/affinity/hatch`` reads from."""

_MAX_DPI = 100_000.0
_DECIMALS = 4


EXPORT_PREFIX = "affinity-"
"""Exports the script names this way are its own scratch files, deleted once
read. Anything else a person drops in the folder is left alone."""


def export_folder(desktop: str | None = None) -> Path:
    """``<Desktop>/FontHatch``. ``desktop`` is the Desktop as Affinity sees it
    (``Application.userDesktopPath``), which isn't always ``~/Desktop`` —
    Windows often moves it into OneDrive. Only a folder called Desktop inside
    the home folder is accepted, so a request can't point FontHatch anywhere
    else."""
    home = Path.home().resolve()
    if desktop:
        candidate = Path(desktop).expanduser()
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = None
        if (
            resolved is not None
            and candidate.is_absolute()
            and resolved.name.lower() == "desktop"
            and home in resolved.parents
            and resolved.is_dir()
        ):
            return resolved / EXPORT_FOLDER_NAME
        raise BadRequest(f"{desktop} isn't a Desktop folder in your home folder.")
    return home / "Desktop" / EXPORT_FOLDER_NAME


def ensure_export_folder(folder: Path | None = None) -> Path:
    folder = folder or export_folder()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BadRequest(f"Couldn't create {folder}: {exc.strerror or exc}") from None
    return folder


def resolve_export(name: str | None, folder: Path | None = None) -> Path:
    """The exported SVG called ``name`` in the export folder. A bare file
    name only: anything that would reach outside that folder is refused."""
    folder = (folder or export_folder()).resolve()
    if not name or Path(name).name != name or name in (".", ".."):
        raise BadRequest("file must be the name of an SVG in Desktop/FontHatch.")
    path = (folder / name).resolve()
    if path.parent != folder:
        raise BadRequest("file must be the name of an SVG in Desktop/FontHatch.")
    if not path.is_file():
        raise BadRequest(f"{name} isn't in {folder}. Was the export allowed to write to the Desktop?")
    return path


def _dpi(value: str | None) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except ValueError:
        raise BadRequest("dpi must be a number") from None
    if not (0 < number <= _MAX_DPI):
        raise BadRequest(f"dpi must be between 0 and {_MAX_DPI:g}")
    return number


def _char_ranges(value: str | None) -> list[tuple[int, int]] | None:
    """``"3-8,12-15"`` -> ``[(3, 8), (12, 15)]`` (end exclusive)."""
    if value in (None, ""):
        return None
    ranges = []
    for part in value.split(","):
        try:
            begin, end = (int(v) for v in part.split("-"))
        except ValueError:
            raise BadRequest("chars must look like 3-8,12-15") from None
        if begin < 0 or end < begin:
            raise BadRequest("chars must look like 3-8,12-15")
        ranges.append((begin, end))
    return ranges


def select_characters(outlines: list, ranges: list[tuple[int, int]]) -> list:
    """The glyphs of ``outlines`` whose character is in ``ranges``, counting
    non-space characters across all text runs in document order (see module
    docstring). A ligature counts as its first character."""
    offsets: dict[int, int] = {}
    total = 0
    kept = []
    for glyph in outlines:
        run = glyph.run
        if id(run) not in offsets:
            offsets[id(run)] = total
            total += sum(1 for c in run.text if not c.isspace())
        cluster = glyph.shaped_glyph.cluster if glyph.shaped_glyph is not None else 0
        if cluster < len(run.text) and run.text[cluster].isspace():
            continue  # a space: no ink, and not one of the counted characters
        index = offsets[id(run)] + sum(1 for c in run.text[:cluster] if not c.isspace())
        if any(begin <= index < end for begin, end in ranges):
            kept.append(glyph)
    return kept


def _parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)


def _viewbox(root) -> list[float]:
    try:
        vb = [float(v) for v in (root.get("viewBox") or "").replace(",", " ").split()]
    except ValueError:
        vb = []
    if len(vb) != 4 or vb[2] <= 0 or vb[3] <= 0:
        raise BadRequest("The exported SVG has no usable viewBox, so its strokes can't be placed.")
    return vb


def _at_dpi(data: bytes, dpi: float | None) -> bytes:
    """``data`` with its root ``width``/``height`` set so that ``dpi`` user
    units make an inch. The viewBox (and so the drawing) is left alone."""
    if dpi is None:
        return data
    root = etree.fromstring(data, _parser())
    vb = _viewbox(root)
    root.set("width", f"{vb[2] / dpi:.8g}in")
    root.set("height", f"{vb[3] / dpi:.8g}in")
    return etree.tostring(root, xml_declaration=True, encoding="utf-8")


def _strokes(lc: vpype.LineCollection | None, matrix) -> list[list[list[float]]]:
    """vpype's document px -> viewBox user units (``matrix`` maps the other way)."""
    if lc is None:
        return []
    sx, sy, ex, ey = matrix.a, matrix.d, matrix.e, matrix.f
    out = []
    for line in lc:
        if len(line) < 2:
            continue
        pts = np.column_stack([(line.real - ex) / sx, (line.imag - ey) / sy]).round(_DECIMALS)
        out.append(pts.tolist())
    return out


def hatch_export(
    path: Path,
    settings: dict | None,
    *,
    dpi: float | None = None,
    chars: list[tuple[int, int]] | None = None,
) -> dict:
    """Hatches every text run in the exported SVG at ``path`` and returns the
    strokes, in its user units (see module docstring)::

        {"hatched": [[[x, y], ...], ...], "contour": [...],
         "viewbox": [x, y, w, h], "pen_width": <user units>,
         "color": "#rrggbb" | None, "contour_color": ...,
         "page_mm": [w, h], "glyphs": <glyphs with ink>}
    """
    params: RenderParams = render_params_from_json(settings)
    data = _at_dpi(read_svg_file(path), dpi)
    validate_svg_bytes(data)

    fd, tmp = tempfile.mkstemp(suffix=".svg", prefix="fonthatch-affinity-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        root = etree.parse(tmp, _parser()).getroot()
        viewbox = _viewbox(root)
        matrix, width, height = root_viewport_matrix(root)
        outlines = extract_glyph_outlines(tmp)
        if chars is not None:
            outlines = select_characters(outlines, chars)
    finally:
        os.unlink(tmp)

    doc = vpype.Document()
    hatched_lc = contour_lc = None
    if outlines:
        _text_id, hatched_id, contour_id = add_text_hatched_layers(doc, outlines, params, include_text_layer=False)
        hatched_lc = doc.layers[hatched_id]
        contour_lc = doc.layers[contour_id] if contour_id is not None else None

    px_per_mm = vpype.convert_length("1mm")
    return {
        "hatched": _strokes(hatched_lc, matrix),
        "contour": _strokes(contour_lc, matrix),
        "viewbox": viewbox,
        "pen_width": round(params.hatch.pen_width / matrix.a, _DECIMALS + 2),
        "color": params.color,
        "contour_color": params.contour_color or params.color,
        "page_mm": [round(width / px_per_mm, 3), round(height / px_per_mm, 3)],
        "glyphs": sum(1 for g in outlines if g.polygon is not None and not g.polygon.is_empty),
    }


def hatch_request(query: dict, folder: Path | None = None) -> dict:
    """``GET /api/affinity/hatch``'s query string -> its JSON answer."""
    path = resolve_export(query.get("file"), folder)
    raw = query.get("settings") or "{}"
    try:
        settings = json.loads(raw)
    except json.JSONDecodeError:
        raise BadRequest("settings must be a JSON object") from None
    if not isinstance(settings, dict):
        raise BadRequest("settings must be a JSON object")
    dpi = _dpi(query.get("dpi"))
    chars = _char_ranges(query.get("chars"))
    try:
        return hatch_export(path, settings, dpi=dpi, chars=chars)
    finally:
        if path.name.startswith(EXPORT_PREFIX):
            path.unlink(missing_ok=True)

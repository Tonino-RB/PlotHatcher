"""The font-to-plotter step for the Affinity script (``affinity/FontHatch.js``).

Affinity's scripting runtime can't run Python and can't POST a request body,
and its scripts may only touch files on the Desktop. So the script exports
its selection as an SVG into ``~/Desktop/FontHatch/``, then asks a running
FontHatch with a plain GET naming that file, the settings (as JSON in the
query string) and, optionally, the selection's physical size. It gets back
the pen strokes as plain coordinates and draws them itself as Affinity
curves — scripts have no way to import an SVG either.

Coordinates are returned as fractions of the exported SVG's page (0..1 on
each axis, y down), with the pen width as a fraction of the page width. The
script lays them over the selection's own bounding box, so nothing here
needs to know which units Affinity works in.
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
from ..core.pipeline import extract_all_outlines
from ..core.render import RenderParams
from ..core.svg_text import root_viewport_matrix
from .session import BadRequest, read_svg_file, render_params_from_json, validate_svg_bytes

EXPORT_FOLDER_NAME = "FontHatch"
"""The Desktop subfolder the Affinity script exports into. The only folder
``/api/affinity/hatch`` reads from."""

_MAX_SIZE_MM = 10_000.0
_DECIMALS = 6


EXPORT_PREFIX = "affinity-"
"""Exports the script names this way are its own scratch files, deleted once
read. Anything else a person drops in the folder is left alone."""


def export_folder() -> Path:
    return Path.home() / "Desktop" / EXPORT_FOLDER_NAME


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


def _size_mm(value: str | None, key: str) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except ValueError:
        raise BadRequest(f"{key} must be a number of millimetres") from None
    if not (0 < number <= _MAX_SIZE_MM):
        raise BadRequest(f"{key} must be between 0 and {_MAX_SIZE_MM:g} mm")
    return number


def _with_physical_size(data: bytes, width_mm: float | None, height_mm: float | None) -> bytes:
    """``data`` with its root ``width``/``height`` set to the selection's real
    size, so spacing and pen width in millimetres come out right whatever
    resolution Affinity wrote the SVG at. The viewBox (and so the drawing)
    is left alone."""
    if width_mm is None and height_mm is None:
        return data
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    root = etree.fromstring(data, parser)
    if not root.get("viewBox"):
        raise BadRequest("The exported SVG has no viewBox, so it can't be resized to the selection.")
    vb = [float(v) for v in root.get("viewBox").replace(",", " ").split()]
    if width_mm is None:
        width_mm = height_mm * vb[2] / vb[3]
    if height_mm is None:
        height_mm = width_mm * vb[3] / vb[2]
    root.set("width", f"{width_mm:.6g}mm")
    root.set("height", f"{height_mm:.6g}mm")
    return etree.tostring(root, xml_declaration=True, encoding="utf-8")


def _page_size_px(path: str) -> tuple[float, float]:
    root = etree.parse(path, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)).getroot()
    _matrix, width, height = root_viewport_matrix(root)
    if width <= 0 or height <= 0:
        raise BadRequest("The exported SVG has no usable viewBox, so its strokes can't be placed.")
    return width, height


def _strokes(lc: vpype.LineCollection | None, width: float, height: float) -> list[list[list[float]]]:
    if lc is None:
        return []
    out = []
    for line in lc:
        if len(line) < 2:
            continue
        pts = np.column_stack([line.real / width, line.imag / height]).round(_DECIMALS)
        out.append(pts.tolist())
    return out


def hatch_export(
    path: Path,
    settings: dict | None,
    *,
    width_mm: float | None = None,
    height_mm: float | None = None,
) -> dict:
    """Hatches every text run and filled shape in the exported SVG at
    ``path`` and returns the strokes (see module docstring)::

        {"hatched": [[[x, y], ...], ...], "contour": [...],
         "pen_width": <fraction of page width>, "color": "#rrggbb" | None,
         "contour_color": ..., "page_mm": [w, h], "glyphs": <count>}
    """
    params: RenderParams = render_params_from_json(settings)
    data = _with_physical_size(read_svg_file(path), width_mm, height_mm)
    validate_svg_bytes(data)

    fd, tmp = tempfile.mkstemp(suffix=".svg", prefix="fonthatch-affinity-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        width, height = _page_size_px(tmp)
        outlines = extract_all_outlines(tmp)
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
        "hatched": _strokes(hatched_lc, width, height),
        "contour": _strokes(contour_lc, width, height),
        "pen_width": round(params.hatch.pen_width / width, _DECIMALS + 2),
        "color": params.color,
        "contour_color": params.contour_color or params.color,
        "page_mm": [round(width / px_per_mm, 3), round(height / px_per_mm, 3)],
        "glyphs": len(outlines),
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
    width_mm = _size_mm(query.get("width_mm"), "width_mm")
    height_mm = _size_mm(query.get("height_mm"), "height_mm")
    try:
        return hatch_export(path, settings, width_mm=width_mm, height_mm=height_mm)
    finally:
        if path.name.startswith(EXPORT_PREFIX):
            path.unlink(missing_ok=True)

"""FontHatch project files (``.fonthatch``): the UI's settings plus a link
to the SVG they apply to.

The SVG itself is never copied in. A project records where it was, both as
an absolute path and relative to the project file, so moving the project
and its artwork together (to another folder, disk or machine) keeps the
link working; if neither path leads anywhere, the UI asks the user to
locate the file and saving the project again records the new place.

The file is plain JSON. Besides the reserved keys below it holds whatever
the UI saved (``defaults``, ``layers``, ``occult``, ``view``…): the server
doesn't interpret settings, it only manages the link — and ``text_edits``,
which it writes from the document itself and applies when it opens one. ``defaults``,
``layers`` and ``occult`` sit at the top level, as in a settings preset, so
"Load settings…" accepts a project file too.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .session import BadRequest

PROJECT_SUFFIX = ".fonthatch"
PROJECT_VERSION = 2
"""2: may hold ``text_edits`` (the Text studio's edited and new text blocks).
A project without them is still written as version 1, so an older FontHatch
keeps opening it; one with them is refused there rather than opened with the
edits silently dropped."""
MAX_PROJECT_BYTES = 4 * 1024 * 1024
_RESERVED = {"fonthatch_project", "saved", "source"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def project_path_for(path: str | Path) -> Path:
    """Where a project is written: always an absolute ``.fonthatch`` path,
    so a save can never overwrite some other kind of file."""
    target = Path(path).expanduser()
    if not target.is_absolute():
        raise BadRequest("A project path must be absolute.")
    if target.suffix.lower() != PROJECT_SUFFIX:
        target = target.with_name(target.name + PROJECT_SUFFIX)
    if not target.parent.is_dir():
        raise BadRequest(f"The folder {target.parent} doesn't exist.")
    return target


def build_project(settings: dict, source: Path, project_path: Path) -> dict:
    if not isinstance(settings, dict):
        raise BadRequest("The project settings must be an object.")
    source = source.resolve()
    try:
        relative = os.path.relpath(source, project_path.parent.resolve())
    except ValueError:  # another drive on Windows: no relative path exists
        relative = None
    return {
        "fonthatch_project": PROJECT_VERSION if settings.get("text_edits") else 1,
        "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "name": source.name,
            "path": str(source),
            "relative": Path(relative).as_posix() if relative else None,
            "sha256": sha256_file(source),
        },
        **{k: v for k, v in settings.items() if k not in _RESERVED},
    }


def write_project(project_path: Path, project: dict) -> None:
    # Written next to the target and renamed over it, so a failed save
    # never leaves a half-written project behind.
    temp = project_path.with_name(f".{project_path.name}.saving")
    temp.write_text(json.dumps(project, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temp, project_path)


def parse_project(data: bytes) -> dict:
    if len(data) > MAX_PROJECT_BYTES:
        raise BadRequest("That project file is too large.")
    try:
        project = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BadRequest("This isn't a FontHatch project file.") from None
    if not isinstance(project, dict) or not isinstance(project.get("source"), dict):
        raise BadRequest("This isn't a FontHatch project file.")
    version = project.get("fonthatch_project")
    if not isinstance(version, int) or version > PROJECT_VERSION:
        raise BadRequest("This project was saved by a newer FontHatch. Update FontHatch to open it.")
    return project


def read_project(path: Path) -> dict:
    try:
        return parse_project(path.read_bytes())
    except OSError as exc:
        raise BadRequest(f"Couldn't read {path.name}: {exc.strerror or exc}") from None


def source_candidates(project: dict, project_path: Path | None) -> list[Path]:
    """Where the linked SVG may be, most likely first: relative to the
    project file (the two moved together), at its absolute path (only the
    project moved), then beside the project under its own name."""
    source = project.get("source") or {}
    name = Path(str(source.get("name") or "")).name
    candidates: list[Path] = []
    if project_path is not None and source.get("relative"):
        candidates.append(project_path.parent / str(source["relative"]))
    if source.get("path"):
        candidates.append(Path(str(source["path"])))
    if project_path is not None and name:
        candidates.append(project_path.parent / name)
    return candidates


def find_source(project: dict, project_path: Path | None) -> Path | None:
    for candidate in source_candidates(project, project_path):
        try:
            if candidate.suffix.lower() == ".svg" and candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None

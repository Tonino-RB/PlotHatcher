"""``fonthatch-web``: a local HTTP server for the browser UI.

Standard library only (``http.server``), so the web UI adds no
dependencies to install and works offline. Uploads arrive as the raw
request body (the file name travels in the query string) rather than as
multipart form data — Python 3.13 no longer ships the ``cgi`` module that
parsed it, and one file per request needs none of it anyway.

Binds to 127.0.0.1 by default. Requests whose ``Host`` isn't a loopback
name are refused, which is what stops a web page elsewhere from reaching
this server through DNS rebinding; cross-origin API calls are refused too.

API (all JSON unless noted):

- ``GET  /api/meta`` — fill types (with engine-drawn previews), single-line
  fonts, default settings, and whether hidden-line removal is available.
- ``POST /api/documents?name=<file>`` — body: the SVG. Returns the document
  description (layers, fonts, page size).
- ``POST /api/documents/<id>/render`` — body: ``{"defaults": {...},
  "layers": {"2": {...}}, "occult": {...}}``. Returns ``{"svg", "elapsed_ms"}``,
  a preview-tagged SVG. 409 if a newer render for the same document arrived.
- ``POST /api/documents/<id>/export`` — same body; returns the output SVG
  itself, exactly what the ``fonthatch`` CLI would write.
- ``DELETE /api/documents/<id>``
- ``GET  /api/font-families`` — installed font families, for the Text studio.
- ``POST /api/fonts?name=<file>`` — body: a .ttf/.otf/.ttc. Makes it
  available to every open document (which are re-read to pick it up).
- ``POST /api/save?name=<file>`` — body: the file's text. Only when the
  server was given a ``save_file`` hook (the desktop app, whose WebKit view
  can't download files): asks where to save through a native Save dialog.
  Returns ``{"path": <saved path or null if cancelled>}``. ``/api/meta``'s
  ``native_save`` says whether it's available.

Projects (see `project`) link to their SVG by path, which only the server
can learn, so they need native dialogs (`dialogs`); ``/api/meta``'s
``dialogs`` says whether there are any. All of these answer
``{"cancelled": true}`` (or ``{"path": null}``) when the user cancels.

- ``POST /api/open[?kind=svg][&near=<path>]`` — an Open dialog for an SVG or
  a project (``kind=svg``: SVGs only; ``near``: start in that file's
  folder). An SVG answers ``{"document"}``, remembering its path; a project
  answers as below.
- ``POST /api/projects`` — body: a project file dropped on the page. With
  no path of its own, its SVG is looked for at the absolute path it records.
  Opening a project answers ``{"project", "path", "document", "missing",
  "changed"}``: ``document`` is the linked SVG, opened; if it can't be
  found, ``missing`` says where it was and the page asks the user to locate
  it. ``changed``: the SVG differs from when the project was saved.
- ``POST /api/documents/<id>/link`` — for a document that was uploaded:
  an Open dialog to find that same file on disk, so a project can link it.
- ``GET  /api/affinity/ping`` and ``GET /api/affinity/hatch?file=<name>&settings=<json>
  [&dpi=][&chars=][&desktop=]`` — for the Affinity script (see `affinity`): hatches
  an SVG it exported into ``<Desktop>/FontHatch`` and answers the pen strokes in
  the export's own units. GET only, since Affinity scripts can't send a body.
- ``POST /api/documents/<id>/project`` — body: ``{"project": {...settings},
  "path": <project path, or absent to ask with a Save dialog>}``. Writes
  the project file, with the document's text edits; answers ``{"path",
  "project"}``.

The Text studio (see `core.text_edit`; the SVG on disk is never changed):

- ``GET  /api/documents/<id>/text`` — the text model: blocks, their glyph
  outlines and boxes, and the layers a new block can go into.
- ``POST /api/documents/<id>/text`` — body: ``{"edits": [block, …]}``, every
  edited or new block (replacing the previous list). Answers ``{"model",
  "document"}``.
- ``GET  /api/documents/<id>/text/svg`` — the edited SVG, as a download.
- ``POST /api/documents/<id>/text/save`` — a Save dialog for the edited SVG.
  Answers ``{"path"}`` (``null`` when cancelled).
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import socket
import socketserver
import sys
import threading
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, quote, urlsplit

from ..core.occlusion import occult_available
from . import affinity, previews
from .dialogs import AppleScriptDialogs, Dialogs
from .project import (
    MAX_PROJECT_BYTES,
    PROJECT_SUFFIX,
    build_project,
    find_source,
    parse_project,
    project_path_for,
    read_project,
    sha256_file,
    write_project,
)
from .session import (
    DEFAULTS_MM,
    MAX_FONT_BYTES,
    MAX_SVG_BYTES,
    BadRequest,
    DocumentSession,
    SessionStore,
    Superseded,
    font_families,
    layer_params_from_json,
    occult_params_from_json,
    read_svg_file,
    render_params_from_json,
)

STATIC_DIR = Path(__file__).parent / "static"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
_MAX_JSON_BYTES = 2 * 1024 * 1024
_MAX_SAVE_BYTES = 512 * 1024 * 1024  # exports of dense hatching get big
AFFINITY_PORT = 8765
"""Where ``affinity/FontHatch.js`` looks for FontHatch: ``fonthatch-web``'s
default port, which the desktop app also takes when it's free."""


class _HttpError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class FontHatchHandler(BaseHTTPRequestHandler):
    server_version = "FontHatch"
    store: SessionStore  # set on the subclass `make_server` builds
    allow_remote: bool = False
    # (filename, text) -> saved path, or None if the user cancelled.
    save_file: Callable[[str, str], str | None] | None = None
    dialogs: Dialogs | None = None
    affinity_folder: Path | None = None  # tests point this elsewhere than ~/Desktop/FontHatch

    # --- plumbing -------------------------------------------------------------

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        pass

    def _send(self, status: HTTPStatus, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json({"error": message}, status)

    def _body(self, limit: int) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise _HttpError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.") from None
        if length > limit:
            raise _HttpError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "That file is too large.")
        return self.rfile.read(length) if length else b""

    def _json_body(self) -> dict:
        raw = self._body(_MAX_JSON_BYTES)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise _HttpError(HTTPStatus.BAD_REQUEST, "The request body isn't valid JSON.") from None
        if not isinstance(data, dict):
            raise _HttpError(HTTPStatus.BAD_REQUEST, "The request body must be a JSON object.")
        return data

    def _check_origin(self) -> None:
        if self.allow_remote:
            return
        host = (self.headers.get("Host") or "").strip().lower()
        hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        if hostname not in _LOOPBACK_HOSTS:
            raise _HttpError(HTTPStatus.FORBIDDEN, "FontHatch only answers requests addressed to localhost.")
        origin = self.headers.get("Origin")
        if origin and self.command != "GET":
            if urlsplit(origin).netloc.lower() != host:
                raise _HttpError(HTTPStatus.FORBIDDEN, "Cross-origin requests are not allowed.")

    def _dispatch(self) -> None:
        try:
            self._check_origin()
            url = urlsplit(self.path)
            parts = [p for p in url.path.split("/") if p]
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            self._route(self.command, parts, query)
        except _HttpError as exc:
            self._error(exc.status, exc.message)
        except BadRequest as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except Superseded:
            self._error(HTTPStatus.CONFLICT, "A newer render replaced this one.")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # the server must outlive any one bad document
            traceback.print_exc()
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"Something went wrong while processing: {exc}")

    do_GET = do_POST = do_DELETE = do_HEAD = _dispatch

    # --- routes ---------------------------------------------------------------

    def _route(self, method: str, parts: list[str], query: dict) -> None:
        if method in ("GET", "HEAD") and (not parts or parts[0] == "static"):
            return self._static(parts[1:] if parts else ["index.html"])
        if not parts or parts[0] != "api":
            raise _HttpError(HTTPStatus.NOT_FOUND, "Not found.")
        route = parts[1:]

        if method == "GET" and route == ["meta"]:
            return self._json(
                {
                    "defaults": DEFAULTS_MM,
                    "fills": previews.fill_previews(),
                    "fonts": previews.font_previews(),
                    "occult_available": occult_available(),
                    "native_save": self.save_file is not None,
                    "dialogs": self._has_dialogs(),
                    "limits": {"svg_mb": MAX_SVG_BYTES // 2**20, "font_mb": MAX_FONT_BYTES // 2**20},
                }
            )

        if method == "GET" and route[:1] == ["affinity"]:
            if self.allow_remote:
                raise _HttpError(HTTPStatus.FORBIDDEN, "The Affinity script only works on the computer running FontHatch.")
            if route == ["affinity", "ping"]:
                # Made here because the script can't be sure it may create folders.
                folder = affinity.ensure_export_folder(self._affinity_folder(query))
                return self._json({"fonthatch": True, "folder": str(folder)})
            if route == ["affinity", "hatch"]:
                return self._json(affinity.hatch_request(query, self._affinity_folder(query)))

        if method == "POST" and route == ["documents"]:
            session = self.store.open(query.get("name"), self._body(MAX_SVG_BYTES))
            return self._json(session.describe(), HTTPStatus.CREATED)

        if method == "GET" and route == ["font-families"]:
            return self._json({"families": font_families()})

        if method == "POST" and route == ["fonts"]:
            families = self.store.add_font(query.get("name"), self._body(MAX_FONT_BYTES))
            return self._json({"families": families})

        if method == "POST" and route == ["save"] and self.save_file is not None:
            name = Path(query.get("name") or "").name or "untitled.svg"
            try:
                text = self._body(_MAX_SAVE_BYTES).decode("utf-8")
            except UnicodeDecodeError:
                raise _HttpError(HTTPStatus.BAD_REQUEST, "The file to save isn't UTF-8 text.") from None
            return self._json({"path": self.save_file(name, text)})

        if method == "POST" and route == ["open"]:
            suffixes = [".svg"] if query.get("kind") == "svg" else [".svg", PROJECT_SUFFIX]
            chosen = self._require_dialogs().ask_open(suffixes, _folder_of(query.get("near")))
            if not chosen:
                return self._json({"cancelled": True})
            path = Path(chosen)
            if path.suffix.lower() == PROJECT_SUFFIX:
                return self._json(self._open_project(read_project(path), path))
            return self._json({"document": self.store.open_path(path).describe()}, HTTPStatus.CREATED)

        if method == "POST" and route == ["projects"]:
            if self.allow_remote:
                raise _HttpError(HTTPStatus.FORBIDDEN, "Projects can only be opened on the computer running FontHatch.")
            return self._json(self._open_project(parse_project(self._body(MAX_PROJECT_BYTES)), None))

        if len(route) >= 2 and route[0] == "documents":
            session = self.store.get(route[1])
            action = route[2] if len(route) > 2 else None
            closing = (method == "DELETE" and action is None) or (method == "POST" and action == "close")
            if session is None and closing:
                # Closing is idempotent: the page's close-on-unload beacon can
                # name a document a restarted server never had.
                return self._json({"closed": route[1]})
            if session is None:
                raise _HttpError(HTTPStatus.NOT_FOUND, "This document is no longer open. Open the file again.")

            if closing:
                self.store.close(session.id)
                return self._json({"closed": session.id})
            if method == "GET" and action is None:
                return self._json(session.describe())
            if method == "POST" and action == "link":
                return self._link(session, query)
            if method == "POST" and action == "project":
                return self._save_project(session)
            if action == "text":
                return self._text(session, method, route[3:])
            if method == "POST" and action in ("render", "export"):
                body = self._json_body()
                defaults = body.get("defaults") or {}
                params = render_params_from_json(defaults)
                layer_params = layer_params_from_json(body.get("layers"), defaults)
                occult = occult_params_from_json(body.get("occult"))
                if occult.enabled and not occult_available():
                    raise BadRequest("Hidden-line removal needs the occult plugin: pip install vpype-occult")
                if action == "render":
                    generation = session.begin()
                    result = session.render(generation, params, layer_params, occult, preview=True)
                    return self._json({"svg": result.svg, "elapsed_ms": result.elapsed_ms})
                result = session.render(None, params, layer_params, occult, preview=False)
                stem = Path(session.name).stem
                filename = f"{stem}_hatched.svg"
                return self._send(
                    HTTPStatus.OK,
                    result.svg.encode("utf-8"),
                    "image/svg+xml; charset=utf-8",
                    {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
                )

        raise _HttpError(HTTPStatus.NOT_FOUND, "Not found.")

    def _affinity_folder(self, query: dict) -> Path:
        if self.affinity_folder is not None:
            return self.affinity_folder
        return affinity.export_folder(query.get("desktop"))

    # --- projects -------------------------------------------------------------

    def _has_dialogs(self) -> bool:
        return self.dialogs is not None and not self.allow_remote

    def _require_dialogs(self) -> Dialogs:
        if not self._has_dialogs():
            raise _HttpError(HTTPStatus.NOT_FOUND, "File dialogs aren't available in this window.")
        return self.dialogs

    def _open_project(self, project: dict, project_path: Path | None) -> dict:
        source = project["source"]
        result = {
            "project": project,
            "path": str(project_path) if project_path else None,
            "document": None,
            "missing": None,
            "changed": False,
        }
        found = find_source(project, project_path)
        error = None
        if found is not None:
            try:
                session = self.store.open_path(found)
            except BadRequest as exc:  # there, but unreadable: locating another copy is the fix
                error = str(exc)
            else:
                if project.get("text_edits"):
                    try:
                        session.set_text_edits(project["text_edits"])
                    except BadRequest as exc:
                        self.store.close(session.id)
                        raise BadRequest(f"The text edits in this project can't be read: {exc}") from None
                result["document"] = session.describe()
                result["changed"] = bool(source.get("sha256")) and source["sha256"] != sha256_file(found)
                return result
        result["missing"] = {"name": source.get("name"), "path": source.get("path"), "error": error}
        return result

    def _link(self, session: DocumentSession, query: dict) -> None:
        chosen = self._require_dialogs().ask_open([".svg"], _folder_of(query.get("near")))
        if not chosen:
            return self._json({"cancelled": True})
        if read_svg_file(chosen) != session.original:
            raise BadRequest(
                f"{Path(chosen).name} isn't the same file as the one that's open. Pick that file, "
                "or open the one you want to use instead."
            )
        session.source_path = Path(chosen).resolve()
        return self._json(session.describe())

    def _save_project(self, session: DocumentSession) -> None:
        body = self._json_body()
        if session.source_path is not None and not session.source_path.is_file():
            raise BadRequest(f"{session.name} is no longer at {session.source_path}. Relink it, then save again.")
        requested = body.get("path")
        if requested:
            if not isinstance(requested, str) or Path(requested).suffix.lower() != PROJECT_SUFFIX:
                raise BadRequest(f"A project path must end in {PROJECT_SUFFIX}.")
            target = project_path_for(requested)
        else:
            folder = session.source_path.parent if session.source_path else None
            chosen = self._require_dialogs().ask_save(
                f"{Path(session.name).stem}{PROJECT_SUFFIX}", str(folder) if folder else None
            )
            if not chosen:
                return self._json({"path": None})
            target = project_path_for(chosen)
        copied = None
        if session.source_path is None:
            # Dropped, uploaded or the sample: nowhere on disk to link to, so
            # the SVG is written beside the project and the project links that.
            copied = _place_svg_copy(session, target.parent)
        settings = {k: v for k, v in (body.get("project") or {}).items() if k != "text_edits"}
        if session.text_edits:
            settings["text_edits"] = session.text_edits
        project = build_project(settings, session.source_path, target)
        try:
            write_project(target, project)
        except OSError as exc:
            raise BadRequest(f"Couldn't save {target.name}: {exc.strerror or exc}") from None
        return self._json(
            {
                "path": str(target),
                "project": project,
                "document": session.describe(),
                "copied_svg": str(copied) if copied else None,
            }
        )

    # --- Text studio ----------------------------------------------------------

    def _text(self, session: DocumentSession, method: str, rest: list[str]) -> None:
        if method == "GET" and not rest:
            return self._json(session.text_model())
        if method == "POST" and not rest:
            body = self._json_body()
            session.set_text_edits(body.get("edits"))
            return self._json({"model": session.text_model(), "document": session.describe()})
        filename = f"{Path(session.name).stem}-edited.svg"
        if method == "GET" and rest == ["svg"]:
            return self._send(
                HTTPStatus.OK,
                session.working_svg(),
                "image/svg+xml; charset=utf-8",
                {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
            )
        if method == "POST" and rest == ["save"]:
            folder = session.source_path.parent if session.source_path else None
            chosen = self._require_dialogs().ask_save(filename, str(folder) if folder else None)
            if not chosen:
                return self._json({"path": None})
            target = Path(chosen).expanduser()
            if target.suffix.lower() != ".svg":
                target = target.with_name(target.name + ".svg")
            if session.source_path is not None and target.resolve() == session.source_path.resolve():
                raise BadRequest(
                    f"Choose another name: {target.name} is the original SVG, which FontHatch never "
                    "changes (your edits are kept in the project)."
                )
            try:
                target.write_bytes(session.working_svg())
            except OSError as exc:
                raise BadRequest(f"Couldn't save {target.name}: {exc.strerror or exc}") from None
            return self._json({"path": str(target)})
        raise _HttpError(HTTPStatus.NOT_FOUND, "Not found.")

    def _static(self, parts: list[str]) -> None:
        target = (STATIC_DIR / "/".join(parts)).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            raise _HttpError(HTTPStatus.NOT_FOUND, "Not found.")
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "image/svg+xml"):
            content_type += "; charset=utf-8"
        extra = {}
        if target.name == "index.html":
            extra["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline' "
                "https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; script-src 'self'; "
                "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
            )
        self._send(HTTPStatus.OK, target.read_bytes(), content_type, extra)


def _folder_of(path: str | None) -> str | None:
    """The folder a dialog should start in, for a hint naming a file."""
    if not path:
        return None
    folder = Path(path).expanduser().parent
    return str(folder) if folder.is_dir() else None


def _place_svg_copy(session: DocumentSession, folder: Path) -> Path:
    """Writes the open SVG into ``folder`` under its own name and makes it the
    document's source. An identical file already there is reused; a
    different one is never overwritten (``name-2.svg``… instead)."""
    data = session.original
    stem = Path(session.name).stem or "drawing"
    for n in range(1, 1000):
        candidate = folder / (f"{stem}.svg" if n == 1 else f"{stem}-{n}.svg")
        try:
            if candidate.exists():
                if candidate.is_file() and candidate.read_bytes() == data:
                    break
                continue
            candidate.write_bytes(data)
            break
        except OSError as exc:
            raise BadRequest(f"Couldn't save a copy of {session.name}: {exc.strerror or exc}") from None
    else:
        raise BadRequest(f"Couldn't find a free name for a copy of {session.name} in {folder}.")
    session.source_path = candidate.resolve()
    return candidate


class _Server(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer.server_bind() resolves server_name with socket.getfqdn(),
        # a reverse DNS/mDNS lookup that can stall startup for a long time
        # on macOS (indefinitely inside a sandbox). Nothing here uses it.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def make_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    store: SessionStore | None = None,
    save_file: Callable[[str, str], str | None] | None = None,
    dialogs: Dialogs | None = None,
    affinity_folder: Path | None = None,
) -> ThreadingHTTPServer:
    handler = type(
        "BoundFontHatchHandler",
        (FontHatchHandler,),
        {
            "store": store or SessionStore(),
            "allow_remote": host not in ("127.0.0.1", "localhost", "::1"),
            "save_file": staticmethod(save_file) if save_file else None,
            "dialogs": dialogs,
            "affinity_folder": affinity_folder,
        },
    )
    server = _Server((host, port), handler)
    server.daemon_threads = True
    return server


def _free_port(host: str, preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, port))
            except OSError:
                continue
            return probe.getsockname()[1]
    raise OSError("no free port")


def launch(argv: list[str] | None = None) -> None:
    """Entry point for the ``fonthatch-web`` console script."""
    parser = argparse.ArgumentParser(prog="fonthatch-web", description="Open the FontHatch browser UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default: 127.0.0.1, this machine only).")
    parser.add_argument("--port", type=int, default=AFFINITY_PORT, help="Port to listen on (default: 8765, or any free port).")
    parser.add_argument("--no-browser", action="store_true", help="Don't open a browser tab automatically.")
    args = parser.parse_args(argv)

    port = _free_port(args.host, args.port)
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    # Projects need to know where files live, which only a dialog the
    # server shows can tell it (see dialogs.py).
    dialogs = AppleScriptDialogs() if sys.platform == "darwin" and loopback else None
    server = make_server(args.host, port, dialogs=dialogs)
    shown_host = "localhost" if args.host in ("127.0.0.1", "::1") else args.host
    url = f"http://{shown_host}:{port}/"
    print(f"FontHatch is running at {url}  (Ctrl+C to stop)")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: bound to a non-loopback interface — anyone who can reach this port can use it.", file=sys.stderr)
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping FontHatch.")
    finally:
        server.server_close()
        server.RequestHandlerClass.store.shutdown()


if __name__ == "__main__":
    launch()

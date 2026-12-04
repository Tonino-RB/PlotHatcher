"""Native desktop window for the browser UI — the entry point of FontHatch.app.

Runs the same local server as ``fonthatch-web`` (on a free loopback port,
in a background thread) and shows it in a native WebKit window via
pywebview, instead of a browser tab. A WebKit view can't download files, so
the server gets a `save_file` hook that opens a native Save dialog; the page
posts to ``/api/save`` to use it. The same object gives the server the
Open/Save dialogs projects need (see dialogs.py). (Not pywebview's JS bridge: that builds
its functions with ``new Function``, which the page's CSP rightly blocks.)

Built into a standalone app by ``packaging/macos/build_app.sh``.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

APP_NAME = "FontHatch"
SUPPORT_DIR = Path.home() / "Library" / "Application Support" / APP_NAME
LOG_PATH = Path.home() / "Library" / "Logs" / f"{APP_NAME}.log"

# matplotlib (font lookup) keeps a cache of the system's fonts; give it a
# stable home so it's built once, on first launch, rather than every time.
os.environ.setdefault("MPLCONFIGDIR", str(SUPPORT_DIR / "matplotlib"))


def _redirect_output() -> None:
    """A double-clicked app has no terminal: send prints and tracebacks to
    ~/Library/Logs/FontHatch.log (readable in Console.app) instead."""
    if sys.stdout is not None and sys.stdout.isatty():
        return
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG_PATH, "a", buffering=1, encoding="utf-8")  # noqa: SIM115 - lives for the process
    sys.stdout = sys.stderr = log


def _dialog_type(name: str):
    import webview

    return getattr(getattr(webview, "FileDialog", None), name, None) or getattr(webview, f"{name}_DIALOG")


def _first(result) -> str | None:
    if not result:
        return None
    return str(result if isinstance(result, str) else result[0])


class NativeDialogs:
    """The server's ``save_file`` hook (calling it) and its `dialogs.Dialogs`.
    Called on a server thread; pywebview runs each dialog on the main thread
    and blocks until it closes."""

    def __init__(self) -> None:
        self.window = None
        self.last_dir = str(Path.home() / "Desktop")

    def _remember(self, path: str | None) -> str | None:
        if path:
            self.last_dir = str(Path(path).parent)
        return path

    def __call__(self, filename: str, content: str) -> str | None:
        suffix = Path(filename).suffix.lower()
        kinds = {".svg": ("SVG files (*.svg)",), ".json": ("Settings files (*.json)",)}
        chosen = _first(
            self.window.create_file_dialog(
                _dialog_type("SAVE"), directory=self.last_dir, save_filename=filename, file_types=kinds.get(suffix, ())
            )
        )
        if not chosen:
            return None
        path = Path(chosen)
        if suffix and path.suffix.lower() != suffix:
            path = path.with_suffix(suffix)
        path.write_text(content, encoding="utf-8")
        return self._remember(str(path))

    def ask_open(self, suffixes, directory: str | None = None) -> str | None:
        from .dialogs import FILE_KINDS

        label = FILE_KINDS[suffixes[0]] if len(suffixes) == 1 else "SVG files and projects"
        pattern = ";".join(f"*{s}" for s in suffixes)
        chosen = self.window.create_file_dialog(
            _dialog_type("OPEN"), directory=directory or self.last_dir, file_types=(f"{label} ({pattern})",)
        )
        return self._remember(_first(chosen))

    def ask_save(self, filename: str, directory: str | None = None) -> str | None:
        chosen = self.window.create_file_dialog(
            _dialog_type("SAVE"), directory=directory or self.last_dir, save_filename=filename
        )
        return self._remember(_first(chosen))


# Shown while the server starts. On the first launch after installing, that
# waits for matplotlib to scan every installed font (~11 s), so the window
# goes up first instead of the Dock icon bouncing with nothing on screen. The
# message only fades in if the wait is long enough to need explaining.
LOADING_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
:root { color-scheme: light dark; }
html, body { height: 100%; margin: 0; }
body { display: grid; place-items: center; background: #f5f6f4; color: #56645e;
  font: 14px -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif; }
@media (prefers-color-scheme: dark) { body { background: #161b19; color: #9ba9a2; } }
p { margin: 0; text-align: center; line-height: 1.6; opacity: 0; animation: show 0.4s 0.8s forwards; }
b { display: block; font-size: 15px; color: CanvasText; font-weight: 600; }
@keyframes show { to { opacity: 1; } }
</style></head><body><p><b>Preparing fonts…</b>The first launch after installing takes a few seconds.</p></body></html>"""


def main() -> None:
    _redirect_output()
    SUPPORT_DIR.mkdir(parents=True, exist_ok=True)

    import webview

    dialogs = NativeDialogs()
    started: dict = {}
    window = webview.create_window(
        APP_NAME,
        html=LOADING_PAGE,
        width=1440,
        height=900,
        min_size=(960, 620),
        text_select=True,
    )
    dialogs.window = window

    def serve() -> None:
        # Imported here, not at the top: this is what triggers the font scan.
        from .server import AFFINITY_PORT, _free_port, make_server

        # The Affinity script looks for FontHatch on AFFINITY_PORT, so take
        # it when it's free (if it isn't, a `fonthatch-web` is probably on it).
        server = make_server("127.0.0.1", _free_port("127.0.0.1", AFFINITY_PORT), save_file=dialogs, dialogs=dialogs)
        started["server"] = server
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, name="fonthatch-server", daemon=True).start()
        print(f"{APP_NAME}: serving on http://127.0.0.1:{port}/", flush=True)
        window.load_url(f"http://localhost:{port}/")

    try:
        webview.start(serve, private_mode=False, storage_path=str(SUPPORT_DIR / "webview"))
    finally:
        server = started.get("server")
        if server is not None:
            server.shutdown()
            server.server_close()
            server.RequestHandlerClass.store.shutdown()


if __name__ == "__main__":
    main()

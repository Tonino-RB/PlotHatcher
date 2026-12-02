"""Native Open/Save dialogs, shown by the server on the page's behalf.

A web page never learns where a file it opened lives on disk, but a project
has to point at its SVG. So the files a project involves are chosen in a
dialog the *server* shows, and the server reads and writes them itself.
The desktop app implements this with pywebview (`desktop.NativeDialogs`);
``fonthatch-web`` on macOS uses AppleScript's ``choose file`` (below).
Without either, the page keeps its upload/download buttons and the project
commands are hidden.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Protocol, Sequence

FILE_KINDS = {".svg": "SVG files", ".fonthatch": "FontHatch projects"}


class Dialogs(Protocol):
    def ask_open(self, suffixes: Sequence[str], directory: str | None = None) -> str | None:
        """Path of an existing file with one of ``suffixes``, or None if cancelled."""

    def ask_save(self, filename: str, directory: str | None = None) -> str | None:
        """Path to save ``filename`` to, or None if cancelled. Doesn't write anything."""


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


class AppleScriptDialogs:
    """macOS dialogs for ``fonthatch-web``, through ``osascript``. Each call
    blocks its request thread until the dialog closes, the same as the
    desktop app's dialogs."""

    def __init__(self) -> None:
        self.last_dir: str | None = None

    def _run(self, lines: list[str]) -> str | None:
        args = ["osascript"]
        for line in ["activate", *lines]:
            args += ["-e", line]
        result = subprocess.run(args, capture_output=True, text=True)
        if result.returncode != 0:
            if "-128" in result.stderr:  # "User canceled."
                return None
            raise RuntimeError(f"The file dialog failed: {result.stderr.strip()}")
        path = result.stdout.strip()
        if path:
            self.last_dir = str(Path(path).parent)
        return path or None

    def _location(self, directory: str | None) -> str:
        directory = directory or self.last_dir
        if not directory or not Path(directory).is_dir():
            return ""
        return f" default location (POSIX file {_applescript_string(directory)})"

    def ask_open(self, suffixes: Sequence[str], directory: str | None = None) -> str | None:
        types = ", ".join(_applescript_string(s.lstrip(".")) for s in suffixes)
        return self._run([f"POSIX path of (choose file of type {{{types}}}{self._location(directory)})"])

    def ask_save(self, filename: str, directory: str | None = None) -> str | None:
        return self._run(
            [f"POSIX path of (choose file name default name {_applescript_string(filename)}{self._location(directory)})"]
        )

"""PyInstaller entry script for FontHatch.app."""

import hashlib
import multiprocessing
import os
import sys
from pathlib import Path

# PyInstaller's matplotlib runtime hook points MPLCONFIGDIR at a fresh temp
# dir on every launch (meant for onefile builds, which unpack to a new path
# each run). Matplotlib then rescans every installed font through
# `system_profiler` — ~10 s — each time the app opens. This onedir bundle has
# stable paths, so keep the font cache in Application Support instead, keyed
# by the bundle's location so moving the app starts a fresh cache. Must run
# before anything imports matplotlib.
_bundle = hashlib.sha1(str(Path(sys.executable).resolve()).encode()).hexdigest()[:10]
os.environ["MPLCONFIGDIR"] = str(Path.home() / "Library" / "Application Support" / "FontHatch" / "matplotlib" / _bundle)

from fonthatch.web.desktop import main  # noqa: E402 - after MPLCONFIGDIR

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()

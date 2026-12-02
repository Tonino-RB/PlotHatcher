# PyInstaller spec for FontHatch.app — run through build_app.sh, not directly.
import os

from importlib import metadata

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

HERE = os.path.abspath(SPECPATH)  # noqa: F821 - provided by PyInstaller
VERSION = os.environ.get("FONTHATCH_VERSION", "0.1.0")
ICON = os.environ.get("FONTHATCH_ICON") or None

datas = (
    collect_data_files("fonthatch")  # web UI: index.html, app.js, app.css, sample.svg
    + collect_data_files("vpype")  # Hershey single-line fonts
    + collect_data_files("vpype_cli")
    + collect_data_files("occult")
)
# Some libraries read their own dist-info at import time (pnoise, via vpype,
# calls importlib.metadata.version("pnoise")). It's a few KB each, so ship
# the metadata of every runtime package rather than chase them one by one.
_BUILD_ONLY = {"pip", "setuptools", "wheel", "pyinstaller", "pyinstaller-hooks-contrib", "altgraph", "macholib"}
for _dist in sorted({d.metadata["Name"].lower() for d in metadata.distributions()} - _BUILD_ONLY):
    datas += copy_metadata(_dist)
# fonthatch/__init__ resolves its exports by name at runtime, which
# PyInstaller cannot see statically, so name the engine modules outright.
hiddenimports = collect_submodules("occult") + collect_submodules("fonthatch.web") + collect_submodules("fonthatch.core")

# mypyc-compiled wheels (e.g. tomli >= 2.3, used by vpype) import a shared
# top-level helper like "ddc459050edb75a05942__mypyc" from C code, where
# PyInstaller can't see it. Bundle every such helper in the environment.
import glob
import site
import sysconfig

_site_dirs = {sysconfig.get_paths()["purelib"], sysconfig.get_paths()["platlib"], *site.getsitepackages()}
hiddenimports += sorted(
    {
        os.path.basename(path).split(".", 1)[0]
        for d in _site_dirs
        for path in glob.glob(os.path.join(d, "*__mypyc.*"))
    }
)

a = Analysis(
    [os.path.join(HERE, "launcher.py")],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=[
        # Legacy vsketch GUI and every Qt binding: not used by the app.
        "fonthatch.gui", "vsketch", "vsketch_cli", "vpype_viewer",
        "PySide6", "PySide2", "PyQt5", "PyQt6", "moderngl", "glcontext",
        "tkinter", "IPython", "pytest",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FontHatch",
    console=False,
    argv_emulation=False,
    codesign_identity=None,
)
coll = COLLECT(exe, a.binaries, a.datas, name="FontHatch")
app = BUNDLE(
    coll,
    name="FontHatch.app",
    icon=ICON,
    bundle_identifier="io.github.tonino-rb.fonthatch",
    version=VERSION,
    info_plist={
        "CFBundleDisplayName": "FontHatch",
        "CFBundleShortVersionString": VERSION,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "11.0",
        "LSApplicationCategoryType": "public.app-category.graphics-design",
        # The window loads the app's own server on 127.0.0.1.
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    },
)

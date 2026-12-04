#!/bin/bash
# Build a standalone FontHatch.app (Python + every library + the UI inside).
#
#   packaging/macos/build_app.sh
#
# Everything happens in ~/Library/Caches/FontHatch-build, outside this
# (possibly cloud-synced) project folder: its own fresh virtualenv, a copy of the
# source, and the PyInstaller output. Nothing is installed globally and the
# project's own .venv is never touched. The finished app is copied to
# ~/Applications/FontHatch.app.
#
# Environment overrides: PYTHON (interpreter to build with), BUILD_ROOT,
# INSTALL_DIR.
set -euo pipefail

PROJECT="$(cd "$(dirname "$0")/../.." && pwd)"
BUILD_ROOT="${BUILD_ROOT:-$HOME/Library/Caches/FontHatch-build}"
INSTALL_DIR="${INSTALL_DIR:-$HOME/Applications}"
# First interpreter found: $PYTHON, Homebrew's 3.13 (native arm64), the
# python.org 3.13, then whatever python3 is on the PATH.
if [ -z "${PYTHON:-}" ]; then
  for candidate in /opt/homebrew/bin/python3.13 /Library/Frameworks/Python.framework/Versions/3.13/bin/python3; do
    if [ -x "$candidate" ]; then PYTHON="$candidate"; break; fi
  done
fi
PYTHON="${PYTHON:-$(command -v python3)}"

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

step "Copying the source to $BUILD_ROOT"
mkdir -p "$BUILD_ROOT"
rm -rf "$BUILD_ROOT/source"
mkdir -p "$BUILD_ROOT/source"
rsync -a --exclude '__pycache__' --exclude '*.pyc' --exclude '*.egg-info' "$PROJECT/src" "$BUILD_ROOT/source/"
cp "$PROJECT/pyproject.toml" "$PROJECT/README.md" "$BUILD_ROOT/source/"
[ -f "$PROJECT/LICENSE" ] && cp "$PROJECT/LICENSE" "$BUILD_ROOT/source/"
cp "$PROJECT/packaging/macos/"{requirements.txt,launcher.py,FontHatch.spec} "$BUILD_ROOT/"
VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "$PROJECT/pyproject.toml" | head -1)"

step "Preparing the build environment ($("$PYTHON" --version))"
if [ ! -x "$BUILD_ROOT/venv/bin/python" ]; then
  "$PYTHON" -m venv "$BUILD_ROOT/venv"
fi
VPY="$BUILD_ROOT/venv/bin/python"
"$VPY" -m pip install --quiet --upgrade pip
"$VPY" -m pip install --quiet -r "$BUILD_ROOT/requirements.txt"
# The package itself, without its pyproject dependencies (those include the
# legacy vsketch GUI stack, which the app doesn't use).
"$VPY" -m pip install --quiet --no-deps --force-reinstall "$BUILD_ROOT/source"

step "Checking the engine works in the build environment"
(cd "$BUILD_ROOT" && "$VPY" -c "
from fonthatch.web import previews, desktop
assert previews.fill_previews() and previews.font_previews()
print('ok')
")

step "Making the app icon"
ICON="$BUILD_ROOT/FontHatch.icns"
ICONSET="$BUILD_ROOT/FontHatch.iconset"
rm -rf "$ICONSET" "$BUILD_ROOT/icon-render"
mkdir -p "$ICONSET" "$BUILD_ROOT/icon-render"
if qlmanage -t -s 1024 -o "$BUILD_ROOT/icon-render" "$PROJECT/src/fonthatch/web/static/icon.svg" >/dev/null 2>&1 \
   && [ -f "$BUILD_ROOT/icon-render/icon.svg.png" ]; then
  SRC="$BUILD_ROOT/icon-render/icon.svg.png"
  for size in 16 32 128 256 512; do
    sips -z $size $size "$SRC" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
    sips -z $((size * 2)) $((size * 2)) "$SRC" --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o "$ICON"
else
  echo "(couldn't render the icon; building with the default one)"
  ICON=""
fi

step "Building FontHatch.app"
(cd "$BUILD_ROOT" && FONTHATCH_VERSION="$VERSION" FONTHATCH_ICON="$ICON" \
  "$VPY" -m PyInstaller --noconfirm --clean --log-level WARN \
    --distpath "$BUILD_ROOT/dist" --workpath "$BUILD_ROOT/work" FontHatch.spec)

step "Installing to $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
rm -rf "$INSTALL_DIR/FontHatch.app"
ditto "$BUILD_ROOT/dist/FontHatch.app" "$INSTALL_DIR/FontHatch.app"

printf '\nDone: %s/FontHatch.app (%s)\n' "$INSTALL_DIR" "$(du -sh "$INSTALL_DIR/FontHatch.app" | cut -f1)"
echo "Open it from Finder, Launchpad or Spotlight. Logs: ~/Library/Logs/FontHatch.log"

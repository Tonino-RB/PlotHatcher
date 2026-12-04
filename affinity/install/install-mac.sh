#!/bin/bash
# Install FontHatch for Affinity on a Mac.
#
# Interactive: it explains what it's about to do, asks a few questions (each
# has a sensible default — just press Return), and ends with a step-by-step
# guide for Affinity plus troubleshooting, also saved as HOW-TO.txt.
#
# What it does, all inside your own user account (no admin password, nothing
# system-wide):
#   1. finds Python 3.10 or newer;
#   2. creates a private Python environment in
#      ~/Library/Application Support/FontHatch/affinity and installs FontHatch
#      (only the engine, not the legacy GUI) into it;
#   3. optionally starts FontHatch in the background at every login;
#   4. puts the Affinity script (FontHatch.js) on your clipboard, ready to
#      paste into Affinity's Script Editor.
#
# Run it from a downloaded copy of the project:
#     bash affinity/install/install-mac.sh
# or straight from GitHub:
#     curl -fsSL https://raw.githubusercontent.com/Tonino-RB/PlotHatcher/master/affinity/install/install-mac.sh | bash
#
# Options:
#   --yes            don't ask anything, take every default
#   --no-background  don't start FontHatch at login (you open FontHatch.app
#                    or run fonthatch-web yourself when you use the script)
#   --port N         port FontHatch listens on (default 8765)
# Environment overrides: FONTHATCH_REF (branch or tag to install from GitHub,
# default master), PYTHON (interpreter to use).
# Undo it all with affinity/install/uninstall-mac.sh.
set -euo pipefail

REPO="Tonino-RB/PlotHatcher"
REF="${FONTHATCH_REF:-master}"
DEFAULT_PORT=8765
APP_DIR="$HOME/Library/Application Support/FontHatch/affinity"
VENV="$APP_DIR/venv"
LABEL="com.fonthatch.affinity"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
GUIDE="$APP_DIR/HOW-TO.txt"

# The engine's dependencies, without vsketch and the Qt stack it pulls in
# (only the legacy fonthatch-gui uses them). Same list as packaging/macos.
DEPENDENCIES=(
  "vpype>=1.14" "vpype-occult>=0.4" "uharfbuzz>=0.40" "fonttools>=4.50" "shapely>=2.0"
  "lxml>=5.0" "matplotlib>=3.8" "click>=8.1" "numpy>=1.24"
)

ASSUME_YES=no
BACKGROUND=""
PORT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y) ASSUME_YES=yes ;;
    --no-background) BACKGROUND=no ;;
    --port) shift; PORT="${1:-}" ;;
    *) echo "unknown option: $1 (see the top of this file)" >&2; exit 2 ;;
  esac
  shift
done

BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GREEN=$'\033[32m'; OFF=$'\033[0m'
step() { printf '\n%s==> %s%s\n' "$BOLD" "$*" "$OFF"; }
fail() { printf '\n%sFontHatch could not be installed:%s %s\n' "$RED" "$OFF" "$*" >&2; exit 1; }

# Questions are read from the terminal even when this script arrives through
# a pipe (curl ... | bash); with no terminal at all, every default is taken.
TTY=""
if [ "$ASSUME_YES" = no ] && { : </dev/tty; } 2>/dev/null; then TTY=/dev/tty; fi
ask() {  # ask "Question" default -> answer in $REPLY
  local question="$1" default="$2"
  REPLY="$default"
  [ -n "$TTY" ] || return 0
  if [ -n "$default" ]; then
    printf '%s %s[%s]%s ' "$question" "$DIM" "$default" "$OFF"
  else
    printf '%s ' "$question"
  fi
  read -r REPLY <"$TTY" || REPLY=""
  REPLY="${REPLY:-$default}"
}
yes_no() {  # yes_no "Question" Y|N -> status 0 for yes
  ask "$1 (y/n)" "$2"
  case "$REPLY" in [Yy]*|[Oo]*) return 0 ;; *) return 1 ;; esac
}
port_busy() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

# Where this script lives, if it was run from a copy of the project (not piped).
HERE=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
PROJECT=""
if [ -n "$HERE" ] && [ -f "$HERE/../../pyproject.toml" ] && [ -f "$HERE/../FontHatch.js" ]; then
  PROJECT="$(cd "$HERE/../.." && pwd)"
fi

# --- 0. what is about to happen ---------------------------------------------------

cat <<INTRO

${BOLD}FontHatch for Affinity — installer${OFF}

FontHatch turns text in Affinity into pen-plotter strokes (hatch fill or a
single-stroke font). It has two parts:

  • a small ${BOLD}Affinity script${OFF} (FontHatch.js) that you run from Affinity's
    Scripts panel, and
  • ${BOLD}FontHatch itself${OFF}, a Python program that does the hatching. Affinity
    scripts can't run Python, so FontHatch runs next to Affinity on this Mac
    and the script talks to it over localhost. Nothing leaves this Mac.

This installer sets up the second part and hands you the first:
  1. finds Python 3.10 or newer
  2. installs FontHatch into its own folder:
       ${DIM}$APP_DIR${OFF}
  3. can start FontHatch automatically when you log in
  4. copies the Affinity script to your clipboard

You need: Affinity by Canva 3.2 or later, Python 3.10+ (python.org), and an
internet connection for the download (about 280 MB once installed).
No administrator password is needed.

INTRO
if [ -n "$TTY" ]; then
  ask "Press Return to continue, or Ctrl+C to cancel." ""
fi

# --- 1. questions -------------------------------------------------------------------

step "A few choices (press Return to keep the suggestion)"
if [ -z "$BACKGROUND" ]; then
  echo "FontHatch has to be running whenever you use the script. It can start by"
  echo "itself at every login (uses no CPU while idle), or you can open"
  echo "FontHatch.app / run it yourself when you need it."
  if yes_no "Start FontHatch automatically at login?" Y; then BACKGROUND=yes; else BACKGROUND=no; fi
fi
while :; do
  if [ -z "$PORT" ]; then
    echo
    echo "The script finds FontHatch on a local port. Keep $DEFAULT_PORT unless another"
    echo "program already uses it."
    ask "Port for FontHatch?" "$DEFAULT_PORT"
    PORT="$REPLY"
  fi
  if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1024 ] || [ "$PORT" -gt 65535 ]; then
    echo "${RED}$PORT isn't a port between 1024 and 65535.${OFF}"
    [ -n "$TTY" ] || fail "invalid port $PORT."
    PORT=""; continue
  fi
  if port_busy "$PORT" && ! launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    echo "Port $PORT is already in use (by FontHatch.app or fonthatch-web, probably)."
    if [ -n "$TTY" ] && ! yes_no "Use it anyway? FontHatch takes over once that program is closed." Y; then
      PORT=""; continue
    fi
  fi
  break
done
SAVE_ON_DESKTOP=no
echo
if yes_no "Also put a copy of FontHatch.js on your Desktop?" N; then SAVE_ON_DESKTOP=yes; fi

# --- 2. Python and FontHatch -----------------------------------------------------------

step "Looking for Python 3.10 or newer"
python_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; }
if [ -z "${PYTHON:-}" ]; then
  for candidate in python3.13 python3.12 python3.11 python3.10 \
      /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.13 /usr/local/bin/python3.12 \
      /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
      /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
      PYTHON="$(command -v "$candidate")"
      break
    fi
  done
fi
[ -n "${PYTHON:-}" ] && python_ok "$PYTHON" || fail "no Python 3.10 or newer was found.
Install Python 3.13 from https://www.python.org/downloads/macos/ and run this installer again."
echo "Using $("$PYTHON" --version) at $PYTHON"

step "Creating FontHatch's own Python environment (a few minutes the first time)"
mkdir -p "$APP_DIR"
if [ ! -x "$VENV/bin/python" ]; then
  "$PYTHON" -m venv "$VENV" || fail "couldn't create a Python environment in $VENV."
fi
VPY="$VENV/bin/python"
"$VPY" -m pip install --quiet --upgrade pip
"$VPY" -m pip install --quiet "${DEPENDENCIES[@]}" || fail "couldn't install FontHatch's libraries (is the Mac online?)."

step "Installing FontHatch"
if [ -n "$PROJECT" ]; then
  echo "From this copy of the project: $PROJECT"
  "$VPY" -m pip install --quiet --no-deps --force-reinstall "$PROJECT" || fail "couldn't install FontHatch from $PROJECT."
else
  echo "From GitHub: $REPO ($REF)"
  "$VPY" -m pip install --quiet --no-deps --force-reinstall "https://github.com/$REPO/archive/$REF.zip" \
    || fail "couldn't download FontHatch from GitHub ($REPO, $REF)."
fi
"$VPY" -c "import fonthatch.web.affinity" || fail "FontHatch installed, but doesn't start (see the error above)."

# --- 3. running in the background ------------------------------------------------------------

RUNNING=no
if [ "$BACKGROUND" = yes ]; then
  step "Starting FontHatch at every login (port $PORT)"
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VPY</string>
    <string>-m</string><string>fonthatch.web.server</string>
    <string>--no-browser</string>
    <string>--port</string><string>$PORT</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$APP_DIR/server.log</string>
  <key>StandardErrorPath</key><string>$APP_DIR/server.log</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST" || fail "couldn't start FontHatch in the background."
  printf 'Waiting for FontHatch to start (the first start reads every installed font, up to a minute)'
  for _ in $(seq 1 120); do
    if curl -fsS -m 2 "http://localhost:$PORT/api/affinity/ping" >/dev/null 2>&1; then RUNNING=yes; break; fi
    printf '.'
    sleep 1
  done
  echo
  [ "$RUNNING" = yes ] && echo "${GREEN}FontHatch is running.${OFF}" \
    || echo "FontHatch hasn't answered yet. See Troubleshooting below."
else
  # An earlier install's login item would otherwise keep running.
  if [ -f "$PLIST" ]; then
    launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
    rm -f "$PLIST"
  fi
fi

# --- 4. the Affinity script ------------------------------------------------------------------

step "Getting the Affinity script"
SCRIPT="$APP_DIR/FontHatch.js"
if [ -n "$PROJECT" ]; then
  cp "$PROJECT/affinity/FontHatch.js" "$SCRIPT"
else
  curl -fsSL "https://raw.githubusercontent.com/$REPO/$REF/affinity/FontHatch.js" -o "$SCRIPT" \
    || fail "couldn't download FontHatch.js from GitHub."
fi
if [ "$PORT" != "$DEFAULT_PORT" ]; then
  # The script looks for FontHatch on localhost:8765; point this copy at the chosen port.
  sed -i '' "s/localhost:$DEFAULT_PORT/localhost:$PORT/g; s/--port $DEFAULT_PORT/--port $PORT/g" "$SCRIPT"
  echo "This copy of the script looks for FontHatch on port $PORT."
fi
if [ "$SAVE_ON_DESKTOP" = yes ]; then
  cp "$SCRIPT" "$HOME/Desktop/FontHatch.js" && echo "Saved a copy as ~/Desktop/FontHatch.js"
fi
pbcopy < "$SCRIPT" 2>/dev/null && COPIED=yes || COPIED=no
[ "$COPIED" = yes ] && echo "The script is on your clipboard."

# --- 5. the guide ------------------------------------------------------------------------------

if [ "$BACKGROUND" = yes ]; then
  START_LINE="FontHatch starts by itself at login. Nothing to do."
  RESTART="launchctl kickstart -k gui/\$(id -u)/$LABEL"
else
  # FontHatch.app always uses the default port, so it only helps there.
  APP_HINT="$( [ "$PORT" = "$DEFAULT_PORT" ] && echo "open FontHatch.app, or " )"
  START_LINE="Before using the script, start FontHatch: ${APP_HINT}run
     \"$VENV/bin/fonthatch-web\" --no-browser --port $PORT
     and keep that Terminal window open."
  RESTART="close FontHatch and start it again as in step 0"
fi
PASTE_LINE="$( [ "$COPIED" = yes ] && echo "paste (Cmd+V — the script is already on your clipboard)" || echo "paste the contents of $SCRIPT" )"

cat > "$GUIDE" <<GUIDE
FONTHATCH FOR AFFINITY — HOW TO
===============================

FontHatch is installed in:
  $APP_DIR
It listens on http://localhost:$PORT (this Mac only).

ONE-TIME SETUP IN AFFINITY (3.2 or later)
-----------------------------------------
0. $START_LINE

1. Allow scripts. Affinity › Settings › Scripting:
   - turn on "Enable Affinity Scripting";
   - allow scripts to access files on your Desktop
     (the script exports your selection there, into Desktop/FontHatch);
   - allow scripts to access networks
     (the script talks to FontHatch on localhost — nothing goes online).
   On some versions these switches are under Settings › Model Context Protocol.

2. Add the script. Window › Scripting › Script Editor:
   - make a new script and $PASTE_LINE;
   - save it to the library with the title "FontHatch".
   It then appears in Window › General › Scripts.
   (A copy of the script is kept at $SCRIPT)

USING IT
--------
1. Select text:
   - a whole text box (or several) with the Move tool, or
   - some characters inside a text box with the Text tool.
2. Click "FontHatch" in Window › General › Scripts.
3. In the dialog:
   - Apply to (only when characters are selected): those characters only, or
     the whole text box;
   - Mode: hatch fill, or a single-stroke (Hershey) font, with optional round
     corners;
   - Fill, pen width, spacing and angle — sizes in millimetres;
   - Outline: draw it, and on its own pen if you want a second colour;
   - Colours as #rrggbb (empty = black).
4. OK. The strokes appear as curves on top; the original text (or just the
   selected characters) is hidden. Undo brings everything back.
Export the document as SVG for your plotter software as usual.

TROUBLESHOOTING
---------------
"FontHatch needs Affinity scripts to be allowed to ..."
   Turn on the permission it names (step 1 above), then run the script again.
   If you just changed it, restart Affinity.

"Couldn't reach FontHatch on localhost:$PORT"
   FontHatch isn't running, or is on another port.
   - Check it: open http://localhost:$PORT/api/affinity/ping in a browser.
     It should answer {"fonthatch": true, ...}.
   - Restart it: $RESTART
   - Its log: $APP_DIR/server.log
   - If another program took port $PORT, run the installer again and pick
     another port (it updates the script copy; paste it into Affinity again).

"Couldn't export the selection as SVG"
   Scripts aren't allowed to write to the Desktop (step 1), or the Desktop
   isn't writable.

"FontHatch found no text in the selection"
   Select a text box or characters in one. Shapes and text already
   converted to curves aren't hatched.

The strokes use a different typeface than the text
   FontHatch uses the fonts installed on this Mac. Fonts that only Affinity
   or a cloud service provides can't be found: install the font (Font Book)
   and restart FontHatch.

FontHatch isn't in the Scripts panel
   Save it to the library from the Script Editor (step 2), and make sure
   scripting is enabled.

The first run is slow
   The first start of FontHatch reads every installed font (up to a minute).

UPDATE / REMOVE
---------------
Update: run the installer again.
Remove: bash affinity/install/uninstall-mac.sh
   (or delete $APP_DIR and $PLIST), then delete the script from Affinity's
   Scripts panel.
GUIDE

step "Done"
echo "${GREEN}FontHatch is installed.${OFF}"
echo
sed -n '/^ONE-TIME SETUP/,$p' "$GUIDE"
echo
echo "This guide is saved as: $GUIDE"
if [ -n "$TTY" ] && yes_no "Open the guide in TextEdit now?" Y; then
  open -e "$GUIDE" 2>/dev/null || true
fi

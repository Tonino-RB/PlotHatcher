#!/bin/bash
# Remove what install-mac.sh set up: the background FontHatch and its private
# Python environment. The Affinity script itself stays in Affinity's script
# library; delete it there if you no longer want it.
set -uo pipefail

LABEL="com.fonthatch.affinity"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
APP_DIR="$HOME/Library/Application Support/FontHatch/affinity"

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
rm -f "$PLIST"
rm -rf "$APP_DIR"
rmdir "$HOME/Library/Application Support/FontHatch" 2>/dev/null || true

echo "FontHatch for Affinity is removed."
echo "Delete the FontHatch script from Affinity's Scripts panel if you don't want it any more."

#!/bin/bash
set -euo pipefail

PROJECT_DIR="/Users/johnpaulculala/weather-edge"
WEDGE_BIN="$PROJECT_DIR/.venv/bin/wedge"
AGENTS_DIR="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"

if [[ ! -x "$WEDGE_BIN" ]]; then
    echo "error: $WEDGE_BIN is not executable" >&2
    exit 1
fi

mkdir -p "$AGENTS_DIR" "$PROJECT_DIR/logs" "$PROJECT_DIR/data"

for label in com.weather-edge.scan com.weather-edge.settle; do
    src="$PROJECT_DIR/ops/$label.plist"
    dst="$AGENTS_DIR/$label.plist"
    cp "$src" "$dst"
    launchctl bootout "$DOMAIN/$label" >/dev/null 2>&1 || true
    launchctl bootstrap "$DOMAIN" "$dst"
    launchctl enable "$DOMAIN/$label" >/dev/null 2>&1 || true
    echo "installed and loaded $label"
done

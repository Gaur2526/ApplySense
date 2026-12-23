#!/usr/bin/env bash
set -euo pipefail

LABEL="com.applysense.run"
PLIST_PATH="${HOME}/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [[ -f "$PLIST_PATH" ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm "$PLIST_PATH"
  echo "Unloaded and removed $PLIST_PATH"
else
  echo "No installed plist found at $PLIST_PATH"
fi

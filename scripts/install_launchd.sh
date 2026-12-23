#!/usr/bin/env bash
set -euo pipefail

# Local schedule, in the Mac's timezone.
MORNING_HOUR=10
MORNING_MINUTE=0
EVENING_HOUR=19
EVENING_MINUTE=0

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
LOG_DIR="$REPO_ROOT/logs"
LABEL="com.applysense.run"
LAUNCH_AGENTS_DIR="${HOME}/Library/LaunchAgents"
PLIST_PATH="$LAUNCH_AGENTS_DIR/$LABEL.plist"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Virtual environment Python not found: $PYTHON_BIN" >&2
  exit 1
fi

mkdir -p "$LOG_DIR" "$LAUNCH_AGENTS_DIR"
REPO_ROOT="$REPO_ROOT" PYTHON_BIN="$PYTHON_BIN" LOG_DIR="$LOG_DIR" \
PLIST_PATH="$PLIST_PATH" LABEL="$LABEL" MORNING_HOUR="$MORNING_HOUR" \
MORNING_MINUTE="$MORNING_MINUTE" EVENING_HOUR="$EVENING_HOUR" \
EVENING_MINUTE="$EVENING_MINUTE" \
python3 - <<'PY'
import os
import plistlib
from pathlib import Path

root = os.environ["REPO_ROOT"]
python = os.environ["PYTHON_BIN"]
logs = os.environ["LOG_DIR"]
label = os.environ["LABEL"]
intervals = [
    {"Hour": int(os.environ["MORNING_HOUR"]), "Minute": int(os.environ["MORNING_MINUTE"])},
    {"Hour": int(os.environ["EVENING_HOUR"]), "Minute": int(os.environ["EVENING_MINUTE"])},
]
plist = {
    "Label": label,
    "ProgramArguments": [python, "-m", "app.cli", "scheduled-run"],
    "WorkingDirectory": root,
    "StartCalendarInterval": intervals,
    "StandardOutPath": str(Path(logs) / "launchd-stdout.log"),
    "StandardErrorPath": str(Path(logs) / "launchd-stderr.log"),
    "RunAtLoad": False,
}
Path(os.environ["PLIST_PATH"]).write_bytes(plistlib.dumps(plist, fmt=plistlib.FMT_XML))
PY

launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
echo "Installed $PLIST_PATH"
echo "Scheduled ApplySense at $(printf '%02d:%02d' "$MORNING_HOUR" "$MORNING_MINUTE") and $(printf '%02d:%02d' "$EVENING_HOUR" "$EVENING_MINUTE") local time."

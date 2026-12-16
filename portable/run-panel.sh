#!/bin/sh
# Launcher for the portable Operator build (Linux / macOS / Termux).
#
#   sh run-panel.sh status
#   sh run-panel.sh ask gemini "prompt"
#   sh run-panel.sh serve
#
# Why a launcher instead of calling app/panel.py directly: the panel's
# log file defaults to the system temp dir, which would scatter this
# device's logs outside the per-device area and lose them on temp
# cleaners. The launcher pins PANEL_LOG_FILE (the panel's own documented
# override) into device/logs/, so everything this device produces stays
# under device/. The liveness state file follows the log file's folder
# by the panel's own rule, so it lands in device/logs/ too.
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$HERE/device/logs"
PANEL_LOG_FILE="$HERE/device/logs/the-operator.log"
export PANEL_LOG_FILE
exec python3 "$HERE/app/panel.py" "$@"

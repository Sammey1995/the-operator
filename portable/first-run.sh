#!/bin/sh
# First run for the portable Operator build (Linux / macOS / Termux).
#
#   sh first-run.sh
#
# Why this exists: the portable folder ships no config.json and no
# credentials.conf, because both are per-device (config holds this
# machine's absolute paths; credentials can hold real passwords). This
# script generates them once, anchored at the folder's actual location,
# by calling portable_config.py — the generator lives in Python because
# it must build the JSON config precisely, and both first-run scripts
# (this one and first-run.ps1) share it so the two can never drift.
# Safe to re-run: it regenerates the config after a move and never
# overwrites an existing credentials.conf or any sign-in profile.
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$HERE/portable_config.py"

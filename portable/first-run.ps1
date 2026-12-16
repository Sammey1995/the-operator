# First run for the portable Operator build (Windows).
#
#   powershell -ExecutionPolicy Bypass -File first-run.ps1
#
# Why this exists: the portable folder ships no config.json and no
# credentials.conf, because both are per-device (config holds this
# machine's absolute paths; credentials can hold real passwords). This
# script generates them once, anchored at the folder's actual location,
# by calling portable_config.py — the generator lives in Python because
# it must build the JSON config precisely, and both first-run scripts
# (this one and first-run.sh) share it so the two can never drift.
# Safe to re-run: it regenerates the config after a move and never
# overwrites an existing credentials.conf or any sign-in profile.
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
& python (Join-Path $Here 'portable_config.py')
exit $LASTEXITCODE

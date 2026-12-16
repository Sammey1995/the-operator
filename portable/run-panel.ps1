# Launcher for the portable Operator build (Windows).
#
#   powershell -ExecutionPolicy Bypass -File run-panel.ps1 status
#
# Why a launcher instead of calling app\panel.py directly: the panel's
# log file defaults to the system temp dir, which would scatter this
# device's logs outside the per-device area and lose them on temp
# cleaners. The launcher pins PANEL_LOG_FILE (the panel's own documented
# override) into device\logs\, so everything this device produces stays
# under device\. The liveness state file follows the log file's folder
# by the panel's own rule, so it lands in device\logs\ too.
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
New-Item -ItemType Directory -Force -Path (Join-Path $Here 'device\logs') | Out-Null
$env:PANEL_LOG_FILE = Join-Path $Here 'device\logs\the-operator.log'
& python (Join-Path $Here 'app\panel.py') @args
exit $LASTEXITCODE

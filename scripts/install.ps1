# The Operator installer for Windows (PowerShell).
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1 [-Target DIR] [-Force]
# Copies this repo to the target (default %USERPROFILE%\the-operator) and
# writes a machine-local operator\config.json with Windows paths IF none
# exists. Never touches the engine installs themselves.
param(
  [string]$Target = "$env:USERPROFILE\the-operator",
  [switch]$Force
)
$ErrorActionPreference = "Stop"
$Src = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

if ((Test-Path $Target) -and ($Target -ne $Src)) {
  if (-not $Force) {
    Write-Host "target $Target exists — refusing to overwrite without -Force" -ForegroundColor Red
    exit 1
  }
  $bak = "$Target.bak-premuseaipanel-$(Get-Date -Format yyyyMMddHHmmss)"
  Move-Item $Target $bak
  Write-Host "old tree backed up to $bak"
}
if ($Target -ne $Src) {
  New-Item -ItemType Directory -Force -Path $Target | Out-Null
  Copy-Item -Recurse -Force "$Src\*" $Target
}
$cfgPath = Join-Path $Target "operator\config.json"
if (-not (Test-Path $cfgPath)) {
  $home = $env:USERPROFILE
  $cfg = @{
    gemini = @{ enabled = $true; script = "$home\custom-connectors\custom.gemini\bin\gemini.py"; model = $null; browser = @{ profile_dir = "$home\.config\the-operator\gemini-profile"; headless = $false; env = @{}; login_timeout_s = 120 } }
    chatgpt = @{ enabled = $true; command = @("$home\chatgpt-automation-mcp\.venv\Scripts\chatgpt-mcp.exe"); cwd = "$home\chatgpt-automation-mcp"; cdp_url = "http://127.0.0.1:9222"; env = @{} }
    perplexity = @{ enabled = $true; command = @("node", "$home\perplexity-web-mcp\node_modules\perplexity-web-mcp\dist\index.js", "--timeout=120"); cwd = "$home\perplexity-web-mcp"; env = @{}; login_timeout_s = 25 }
  }
  $cfg | ConvertTo-Json -Depth 6 | Set-Content -Encoding UTF8 $cfgPath
  Write-Host "wrote $cfgPath — verify the engine paths for this machine"
} else {
  Write-Host "kept existing $cfgPath"
}
$credPath = Join-Path $Target "operator\credentials.conf"
if (-not (Test-Path $credPath)) {
  Copy-Item (Join-Path $Target "operator\credentials.example.conf") $credPath
  Write-Host "wrote $credPath (empty placeholders) — fill in browser-login credentials yourself if you want them; keep the file private and never commit or share it"
} else {
  Write-Host "kept existing $credPath"
}
Write-Host "installed to $Target"
Write-Host "try:  python $Target\panel.py status"

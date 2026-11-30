[CmdletBinding()]
param(
  [switch]$SkipInstall
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$VenvPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $VenvPython)) {
  python -m venv .venv
}

if (-not $SkipInstall) {
  & $VenvPython -m pip install -r backend\requirements-dev.txt
  if ($LASTEXITCODE -ne 0) { throw 'Python dependency installation failed.' }
  npm install
  if ($LASTEXITCODE -ne 0) { throw 'npm dependency installation failed.' }
}

$env:KARAOKE_PYTHON = $VenvPython
$env:PATH = "$(Split-Path -Parent $VenvPython);$env:PATH"
npm run dev

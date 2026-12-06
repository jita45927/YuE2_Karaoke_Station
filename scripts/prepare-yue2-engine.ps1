param(
    [string]$Source = ""
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

if (-not $Source) {
    $Source = $env:KARAOKE_YUE2_ENGINE_SOURCE
}
if (-not $Source) {
    $Source = 'E:\comfyui\_yue2\engines\yue2\build\Release'
}
if (-not (Test-Path (Join-Path $Source 'yue-server.exe'))) {
    throw "yue-server.exe not found: $Source (use -Source or KARAOKE_YUE2_ENGINE_SOURCE)"
}

$target = Join-Path $root 'build\yue2-engine'
if (Test-Path $target) {
    Remove-Item -LiteralPath $target -Recurse -Force
}
New-Item -ItemType Directory -Path $target -Force | Out-Null

Copy-Item -LiteralPath (Join-Path $Source 'yue-server.exe') -Destination $target
Get-ChildItem -LiteralPath $Source -Filter '*.dll' -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $target
}

$license = Join-Path (Split-Path -Parent (Split-Path -Parent $Source)) 'LICENSE'
if (Test-Path $license) {
    Copy-Item -LiteralPath $license -Destination (Join-Path $target 'LICENSE.txt')
}

$size = (Get-ChildItem -LiteralPath $target -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Host ("Prepared local engine runtime: {0} ({1:N1} MB)" -f $target, ($size / 1MB))

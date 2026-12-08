param(
    [string]$OutputDir = "",
    [string]$OutFile = ""
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

if (-not $OutputDir) {
    $candidateDirs = @('release', 'dist') | ForEach-Object { Join-Path $root $_ }
    $OutputDir = $candidateDirs |
        Where-Object { Test-Path -LiteralPath $_ -PathType Container } |
        Select-Object -First 1
    if (-not $OutputDir) {
        throw "未找到发布目录（release 或 dist），请先执行打包或通过 -OutputDir 指定。"
    }
}

$outputPath = (Resolve-Path -LiteralPath $OutputDir).Path
if (-not $OutFile) {
    $OutFile = Join-Path $outputPath 'SHA256SUMS.txt'
} elseif (-not [System.IO.Path]::IsPathRooted($OutFile)) {
    $OutFile = Join-Path $outputPath $OutFile
}

$patterns = @('*.exe', '*.msi', '*.zip', '*.dmg', '*.AppImage', '*.pkg')
$installers = @()
foreach ($pattern in $patterns) {
    $installers += @(Get-ChildItem -LiteralPath $outputPath -Filter $pattern -File -ErrorAction SilentlyContinue)
}
$installers = @($installers | Where-Object { $_.FullName -ne $OutFile } | Sort-Object Name)
if ($installers.Count -eq 0) {
    throw "发布目录内未找到安装包：$outputPath"
}

$lines = @()
foreach ($file in $installers) {
    $hash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    # 与 Linux sha256sum 输出格式兼容：<hash>  <文件名>
    $lines += "$hash  $($file.Name)"
}

# 显式写入 UTF-8（带 BOM），便于 Windows 记事本与 PowerShell 直接阅读。
[System.IO.File]::WriteAllLines($OutFile, $lines, (New-Object System.Text.UTF8Encoding($true)))
Write-Host "已生成 $OutFile（$($installers.Count) 个安装包）"

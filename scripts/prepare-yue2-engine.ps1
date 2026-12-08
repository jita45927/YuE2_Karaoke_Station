param(
    [string]$Source = "",
    [string]$CudaBin = "",
    [switch]$SkipCuda
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

function Resolve-EngineSource {
    param([string[]]$Candidates)
    foreach ($candidate in $Candidates) {
        if (-not $candidate) { continue }
        if (Test-Path (Join-Path $candidate 'yue-server.exe')) {
            return (Resolve-Path $candidate).Path
        }
    }
    return $null
}

function Resolve-CudaBin {
    param([string]$Explicit)
    if ($Explicit) {
        if (-not (Test-Path $Explicit)) {
            throw "CUDA bin directory not found: $Explicit"
        }
        return (Resolve-Path $Explicit).Path
    }
    if ($env:CUDA_PATH) {
        $fromEnv = Join-Path $env:CUDA_PATH 'bin'
        if (Test-Path $fromEnv) { return (Resolve-Path $fromEnv).Path }
    }
    $toolkitRoot = 'C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA'
    if (Test-Path $toolkitRoot) {
        $versions = Get-ChildItem $toolkitRoot -Directory |
            Where-Object { $_.Name -match '^v12\.' } |
            Sort-Object { [version]($_.Name.TrimStart('v')) } -Descending
        foreach ($version in $versions) {
            $bin = Join-Path $version.FullName 'bin'
            if (Test-Path (Join-Path $bin 'cublasLt64_12.dll')) { return $bin }
        }
    }
    $nvcc = Get-Command nvcc -ErrorAction SilentlyContinue
    if ($nvcc) { return (Split-Path -Parent $nvcc.Source) }
    return $null
}

$sourceCandidates = @()
if ($Source) { $sourceCandidates += $Source }
if ($env:KARAOKE_YUE2_ENGINE_SOURCE) { $sourceCandidates += $env:KARAOKE_YUE2_ENGINE_SOURCE }
$sourceCandidates += 'E:\comfyui\_yue2\engines\yue2\build\Release'
$sourceCandidates += 'E:\comfyui\_yue2\engines\yue2\build-all\Release'

$engineSource = Resolve-EngineSource -Candidates $sourceCandidates
if (-not $engineSource) {
    throw "yue-server.exe not found. Tried: $($sourceCandidates -join '; '). Use -Source or KARAOKE_YUE2_ENGINE_SOURCE."
}
Write-Host "Engine source: $engineSource"

$target = Join-Path $root 'build\yue2-engine'
if (Test-Path $target) {
    Remove-Item -LiteralPath $target -Recurse -Force
}
New-Item -ItemType Directory -Path $target -Force | Out-Null

Copy-Item -LiteralPath (Join-Path $engineSource 'yue-server.exe') -Destination $target
Get-ChildItem -LiteralPath $engineSource -Filter '*.dll' -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $target
}

$cudaNames = @('cudart64_*.dll', 'cublas64_*.dll', 'cublasLt64_*.dll', 'nvJitLink*.dll')
if (-not $SkipCuda) {
    $cudaBin = Resolve-CudaBin -Explicit $CudaBin
    if (-not $cudaBin) {
        throw "CUDA runtime DLLs not found. Install CUDA Toolkit 12.x, set CUDA_PATH, or pass -CudaBin <path>."
    }
    Write-Host "CUDA runtime: $cudaBin"
    $missing = @()
    foreach ($pattern in $cudaNames) {
        if (Get-ChildItem -LiteralPath $target -Filter $pattern -File) { continue }
        $candidate = Get-ChildItem -LiteralPath $cudaBin -Filter $pattern -File | Select-Object -First 1
        if ($candidate) {
            Copy-Item -LiteralPath $candidate.FullName -Destination $target
        } else {
            $missing += $pattern
        }
    }
    if ($missing.Count -gt 0) {
        throw "Missing CUDA runtime DLLs: $($missing -join ', ') in $cudaBin"
    }
}

$required = @('yue-server.exe', 'ggml.dll', 'ggml-base.dll', 'ggml-vulkan.dll')
if (-not $SkipCuda) { $required += 'ggml-cuda.dll' }
$missingRequired = @()
foreach ($name in $required) {
    if (-not (Test-Path (Join-Path $target $name))) { $missingRequired += $name }
}
if ($missingRequired.Count -gt 0) {
    throw "Engine package incomplete, missing: $($missingRequired -join ', '). Build the all-backends engine first."
}

$license = Join-Path (Split-Path -Parent (Split-Path -Parent $engineSource)) 'LICENSE'
if (-not (Test-Path $license)) { $license = Join-Path $engineSource 'LICENSE.txt' }
if (Test-Path $license) {
    Copy-Item -LiteralPath $license -Destination (Join-Path $target 'LICENSE.txt')
}

$files = Get-ChildItem -LiteralPath $target -Recurse -File
$size = ($files | Measure-Object -Property Length -Sum).Sum
Write-Host ("Prepared local engine runtime: {0} ({1:N1} MB, {2} files, cuda={3})" -f $target, ($size / 1MB), $files.Count, (-not $SkipCuda))
$files | Sort-Object Name | ForEach-Object {
    Write-Host ("  {0,-28} {1,8:N1} MB" -f $_.Name, ($_.Length / 1MB))
}

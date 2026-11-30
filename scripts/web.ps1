﻿[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$BackendUrl = 'http://127.0.0.1:8765'
$RendererUrl = 'http://127.0.0.1:5173'

function Test-HttpReady([string]$Uri) {
  try {
    Invoke-WebRequest -UseBasicParsing -Uri $Uri -TimeoutSec 2 | Out-Null
    return $true
  } catch {
    return $false
  }
}

Set-Location $ProjectRoot
$started = @()

if (-not (Test-HttpReady "$BackendUrl/api/health")) {
  $VenvPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
  if (-not (Test-Path $VenvPython)) {
    throw '未找到项目 Python 环境，请先运行 scripts\dev.ps1 完成初始化。'
  }
  Write-Host '正在启动本机后端…'
  $started += Start-Process -FilePath $VenvPython `
    -ArgumentList @('-m', 'uvicorn', 'app.main:app', '--app-dir', 'backend', '--host', '127.0.0.1', '--port', '8765') `
    -WorkingDirectory $ProjectRoot -WindowStyle Minimized -PassThru
}

if (-not (Test-HttpReady $RendererUrl)) {
  $Npm = (Get-Command npm.cmd -ErrorAction Stop).Source
  Write-Host '正在启动网页界面…'
  $started += Start-Process -FilePath $Npm `
    -ArgumentList @('run', 'dev:renderer', '--', '--host', '127.0.0.1') `
    -WorkingDirectory $ProjectRoot -WindowStyle Minimized -PassThru
}

Write-Host '正在等待服务就绪…'
$deadline = [DateTime]::UtcNow.AddSeconds(120)
$ready = $false
while ([DateTime]::UtcNow -lt $deadline) {
  if ((Test-HttpReady "$BackendUrl/api/health") -and (Test-HttpReady $RendererUrl)) {
    $ready = $true
    break
  }
  foreach ($process in $started) {
    if ($process.HasExited) {
      throw "启动进程已退出，退出码：$($process.ExitCode)。请检查最小化的服务窗口。"
    }
  }
  Start-Sleep -Seconds 1
}

if (-not $ready) {
  throw '等待服务就绪超时，请检查最小化的后端和网页服务窗口。'
}

Start-Process $RendererUrl
Write-Host "YuE2 已在浏览器打开：$RendererUrl"
if ($started.Count -gt 0) {
  Write-Host '服务在最小化窗口中运行；关闭对应窗口即可停止。'
}

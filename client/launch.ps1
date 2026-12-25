$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$HostDir = Join-Path $PSScriptRoot "host"
$OutDir = Join-Path $Root "build\client\windows"
$Exe = Join-Path $OutDir "task-loom.exe"
$NeedBuild = -not (Test-Path $Exe)

if ($NeedBuild) {
  if (-not (Get-Command go -ErrorAction SilentlyContinue)) {
    throw "未找到 task-loom.exe，也未找到 Go，无法构建客户端"
  }
  New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
  Push-Location $HostDir
  try {
    $env:CGO_ENABLED = "0"
    & go build -ldflags "-H windowsgui" -o $Exe .
    if ($LASTEXITCODE -ne 0) {
      throw "客户端构建失败"
    }
  } finally {
    Pop-Location
  }
}

Start-Process -FilePath $Exe -WorkingDirectory $Root

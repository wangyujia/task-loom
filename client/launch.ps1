$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$HostDir = Join-Path $PSScriptRoot "host"
$OutDir = Join-Path $Root "build\client\windows"
$Exe = Join-Path $OutDir "tloom.exe"
$Icon = Join-Path $PSScriptRoot "icon.ico"
$Syso = Join-Path $HostDir "rsrc_windows_amd64.syso"

function Get-RsrcPath {
  $cmd = Get-Command rsrc -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  $fallback = Join-Path $env:USERPROFILE "go\bin\rsrc.exe"
  if (Test-Path $fallback) { return $fallback }
  return $null
}

$NeedBuild = -not (Test-Path $Exe)
if (-not $NeedBuild) {
  $exeTime = (Get-Item $Exe).LastWriteTimeUtc
  $buildInputs = @(
    Get-ChildItem $HostDir -File | Where-Object { $_.Extension -in ".go", ".syso" }
    Get-Item $Icon -ErrorAction SilentlyContinue
  )
  foreach ($buildInput in $buildInputs) {
    if ($buildInput -and $buildInput.LastWriteTimeUtc -gt $exeTime) {
      $NeedBuild = $true
      break
    }
  }
}

if ($NeedBuild) {
  if (-not (Get-Command go -ErrorAction SilentlyContinue)) {
    throw "未找到 tloom.exe，也未找到 Go，无法构建客户端"
  }
  $rsrc = Get-RsrcPath
  if (-not $rsrc) {
    & go install github.com/akavel/rsrc@latest
    if ($LASTEXITCODE -ne 0) {
      throw "无法安装 rsrc，客户端图标无法写入 tloom.exe"
    }
    $rsrc = Get-RsrcPath
  }
  if ($rsrc -and (Test-Path $Icon)) {
    & $rsrc -ico $Icon -o $Syso
    if ($LASTEXITCODE -ne 0) {
      throw "客户端图标资源生成失败"
    }
  } elseif (-not (Test-Path $Syso)) {
    throw "未找到 rsrc，无法把图标写入 tloom.exe"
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

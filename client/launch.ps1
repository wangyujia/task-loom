$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Port = 7420
$Url = "http://127.0.0.1:$Port/"

function Test-Health {
  try {
    $resp = Invoke-WebRequest -Uri ($Url + "api/health") -UseBasicParsing -TimeoutSec 2
    return $resp.StatusCode -eq 200
  } catch {
    return $false
  }
}

if (-not (Test-Health)) {
  $wslRoot = "/mnt/c/code/task-loom"
  Start-Process -FilePath "wsl.exe" -ArgumentList @(
    "-e", "bash", "-lc",
    "cd $wslRoot && python3 -m task_loom serve --port $Port"
  ) -WindowStyle Hidden
  $ok = $false
  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 400
    if (Test-Health) { $ok = $true; break }
  }
  if (-not $ok) {
    throw "编排核心未能在 WSL 中启动"
  }
}

$edge = "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
if (-not (Test-Path $edge)) {
  throw "未找到 Microsoft Edge，无法打开本机 WebView 窗口"
}
Start-Process -FilePath $edge -ArgumentList @(
  "--app=$Url",
  "--user-data-dir=$env:LOCALAPPDATA\task-loom-webview",
  "--no-first-run"
)

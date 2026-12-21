param(
  [Parameter(Mandatory = $true)][string]$Cwd,
  [Parameter(Mandatory = $true)][string]$Cli,
  [Parameter(Mandatory = $true)][string]$ArgsJson
)

$ErrorActionPreference = "Stop"
if ($Cwd) {
  Set-Location -LiteralPath $Cwd
}
$raw = [System.IO.File]::ReadAllText($ArgsJson, [System.Text.UTF8Encoding]::new($false))
$parsed = ConvertFrom-Json -InputObject $raw
$cliArgs = @($parsed)
& $Cli @cliArgs
if ($null -eq $LASTEXITCODE) {
  exit 0
}
exit $LASTEXITCODE

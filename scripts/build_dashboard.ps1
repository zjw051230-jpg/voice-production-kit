[CmdletBinding()]
param([switch]$Verify)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
$sourcePath = Join-Path $repoRoot 'package\skills\voice-production-dashboard\scripts\voice_dashboard.py'
$programRoot = Join-Path $repoRoot 'package\program'
$tempRoot = Join-Path ([IO.Path]::GetTempPath()) ('voice-dashboard-build-' + [guid]::NewGuid().ToString('N'))
$distRoot = if ($Verify) { Join-Path $tempRoot 'dist' } else { $programRoot }
$workRoot = Join-Path $tempRoot 'work'
$specRoot = Join-Path $tempRoot 'spec'
$executable = Join-Path $distRoot '配音任务看板.exe'

try {
  if (-not (Test-Path -LiteralPath $sourcePath -PathType Leaf)) { throw "Dashboard source is missing: $sourcePath" }
  $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
  New-Item -ItemType Directory -Force -Path $distRoot,$workRoot,$specRoot | Out-Null
  if ($pythonCmd) {
    & $pythonCmd.Source -m PyInstaller --noconfirm --clean --onefile --windowed --name '配音任务看板' `
      --distpath $distRoot --workpath $workRoot --specpath $specRoot $sourcePath
  } elseif (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name '配音任务看板' `
      --distpath $distRoot --workpath $workRoot --specpath $specRoot $sourcePath
  } else {
    throw 'Python (python or py) is required.'
  }
  if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE." }
  if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) { throw 'PyInstaller did not create the dashboard executable.' }
  if ((Get-Item -LiteralPath $executable).Length -le 0) { throw 'The generated dashboard executable is empty.' }
  if ($Verify) { Write-Output 'Dashboard build verification passed in temporary staging.' }
  else { Write-Output "Dashboard executable created: $executable" }
} finally {
  if (Test-Path -LiteralPath $tempRoot) { Remove-Item -LiteralPath $tempRoot -Recurse -Force -ErrorAction SilentlyContinue }
}

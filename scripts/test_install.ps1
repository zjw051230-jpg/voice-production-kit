[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
$packageRoot = Join-Path $repoRoot 'package'
$installerPath = Join-Path $packageRoot 'install.ps1'
$resolverPath = Join-Path $packageRoot 'scripts\Resolve-Env4BC.ps1'
$tempRoot = Join-Path ([IO.Path]::GetTempPath()) ('voice-install-smoke-' + [guid]::NewGuid().ToString('N'))
$workspaceRoot = Join-Path $tempRoot 'workspace'
$codexHome = Join-Path $tempRoot 'codex-home'
$shortcutPath = Join-Path $tempRoot 'shortcuts\voice-dashboard.lnk'
$environmentRoot = Join-Path $tempRoot 'media-production-env'
$stubBin = Join-Path $tempRoot 'test-bin'
$originalPath = $env:PATH

function Assert-Equal([string]$Expected,[string]$Actual,[string]$Message) {
  if ($Expected -cne $Actual) { throw "$Message`nExpected: $Expected`nActual:   $Actual" }
}

try {
  if (-not (Get-Command py -ErrorAction SilentlyContinue)) { throw 'The Windows Python launcher (py) is required for this smoke test.' }
  New-Item -ItemType Directory -Force -Path $workspaceRoot,$codexHome,(Split-Path -Parent $shortcutPath),$environmentRoot,$stubBin | Out-Null

  $ffmpegStub = Join-Path $stubBin 'ffmpeg.cmd'
  @('@echo off','echo ffmpeg version release-smoke','exit /b 0') | Set-Content -LiteralPath $ffmpegStub -Encoding ASCII
  $env:PATH = "$stubBin;$originalPath"

  $ccSwitchPath = Join-Path $environmentRoot 'cc-switch.exe'
  $apiToolPath = Join-Path $environmentRoot 'seedance-api-tool.exe'
  Set-Content -LiteralPath $ccSwitchPath -Value 'smoke fixture' -Encoding ASCII
  Set-Content -LiteralPath $apiToolPath -Value 'smoke fixture' -Encoding ASCII
  [ordered]@{
    material_directories_touched = @()
    cc_switch = @{ path = $ccSwitchPath }
    seedance_api_tool = @{ path = $apiToolPath }
  } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $environmentRoot 'install-state.json') -Encoding UTF8

  $freshArgs = @(
    '-NoProfile','-ExecutionPolicy','Bypass','-File',$installerPath,
    '-WorkspaceRoot',$workspaceRoot,'-ProjectName','smoke-project',
    '-CodexHome',$codexHome,'-DashboardShortcutPath',$shortcutPath,
    '-Env4BCRoot',$environmentRoot,'-Offline'
  )
  & powershell.exe @freshArgs
  if ($LASTEXITCODE -ne 0) { throw "Fresh installation failed with exit code $LASTEXITCODE." }

  $projectRoot = Join-Path $workspaceRoot 'smoke-project'
  $projectFixture = Join-Path $projectRoot '01_输入资料\04_临时素材\release-fixture.txt'
  $userSkillFixture = Join-Path $workspaceRoot '声音本体\01_程序与工具\用户Skills\全局\user-skill-fixture.md'
  Set-Content -LiteralPath $projectFixture -Value 'protected project fixture' -Encoding UTF8
  Set-Content -LiteralPath $userSkillFixture -Value 'protected user skill fixture' -Encoding UTF8
  $projectDigest = (Get-FileHash -LiteralPath $projectFixture -Algorithm SHA256).Hash
  $userSkillDigest = (Get-FileHash -LiteralPath $userSkillFixture -Algorithm SHA256).Hash

  $updateArgs = @(
    '-NoProfile','-ExecutionPolicy','Bypass','-File',$installerPath,
    '-WorkspaceRoot',$workspaceRoot,'-ProjectName','must-not-be-created',
    '-CodexHome',$codexHome,'-DashboardShortcutPath',$shortcutPath,
    '-Env4BCRoot',$environmentRoot,'-Offline','-UpdateOnly','-Force'
  )
  & powershell.exe @updateArgs
  if ($LASTEXITCODE -ne 0) { throw "Repeat UpdateOnly installation failed with exit code $LASTEXITCODE." }
  Assert-Equal $projectDigest (Get-FileHash -LiteralPath $projectFixture -Algorithm SHA256).Hash 'UpdateOnly changed a protected project fixture.'
  Assert-Equal $userSkillDigest (Get-FileHash -LiteralPath $userSkillFixture -Algorithm SHA256).Hash 'UpdateOnly changed a user Skills fixture.'
  if (Test-Path -LiteralPath (Join-Path $workspaceRoot 'must-not-be-created')) { throw 'UpdateOnly created a project directory.' }
  $registry = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $workspaceRoot '项目注册表.json') | ConvertFrom-Json
  if ($registry.projects.PSObject.Properties.Name -contains 'must-not-be-created') { throw 'UpdateOnly registered a project.' }

  $shell = New-Object -ComObject WScript.Shell
  $shortcut = $shell.CreateShortcut($shortcutPath)
  $canonicalTarget = [IO.Path]::GetFullPath((Join-Path $workspaceRoot '.codex-dashboard\app\配音任务看板.exe'))
  $asciiTarget = [IO.Path]::GetFullPath((Join-Path $workspaceRoot '.codex-dashboard\app\voice-dashboard.exe'))
  $actualTarget = [IO.Path]::GetFullPath($shortcut.TargetPath)
  if ($actualTarget -cne $canonicalTarget -and $actualTarget -cne $asciiTarget) {
    throw "Dashboard shortcut target is invalid: $actualTarget"
  }
  Assert-Equal (Get-FileHash -LiteralPath $canonicalTarget -Algorithm SHA256).Hash (Get-FileHash -LiteralPath $actualTarget -Algorithm SHA256).Hash 'Dashboard shortcut target digest does not match bundled executable.'

  $invalidBundle = Join-Path $tempRoot 'missing-environment-package.zip'
  $invalidArgs = @(
    '-NoProfile','-ExecutionPolicy','Bypass','-File',$resolverPath,
    '-InstallRoot',$environmentRoot,'-LocalPackage',$invalidBundle,'-Offline'
  )
  $prevPref = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & powershell.exe @invalidArgs 2>&1 | Out-Null
    $invalidCode = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $prevPref
  }
  if ($invalidCode -eq 0) { throw 'An invalid explicit environment bundle unexpectedly succeeded.' }

  [ordered]@{
    status = 'OK'
    fresh_install = $true
    update_only_preserved_project_sha256 = $projectDigest
    update_only_preserved_user_skill_sha256 = $userSkillDigest
    invalid_explicit_bundle_rejected = $true
    shortcut_target = $actualTarget
  } | ConvertTo-Json -Depth 4
} finally {
  $env:PATH = $originalPath
  if (Test-Path -LiteralPath $tempRoot) { Remove-Item -LiteralPath $tempRoot -Recurse -Force -ErrorAction SilentlyContinue }
}

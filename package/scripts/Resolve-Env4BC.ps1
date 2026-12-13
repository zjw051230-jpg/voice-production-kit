[CmdletBinding()]
param(
  [string]$InstallRoot = '',
  [string]$LocalPackage = '',
  [switch]$Offline
)

$ErrorActionPreference = 'Stop'
$officialRepo = 'zjw051230-jpg/media-production-env'
$localAppData = [Environment]::GetFolderPath('LocalApplicationData')
$mediaStateRoot = Join-Path $localAppData 'media-production-env'
$legacyStateRoot = Join-Path $localAppData 'env4BC'
$stateRoot = if ($InstallRoot) { [IO.Path]::GetFullPath($InstallRoot) } else { $mediaStateRoot }

function Test-EnvironmentReady([string]$Root = $stateRoot) {
  $statePath = Join-Path $Root 'install-state.json'
  if (-not (Test-Path -LiteralPath $statePath -PathType Leaf)) { return $false }
  try {
    $state = Get-Content -Raw -Encoding UTF8 -LiteralPath $statePath | ConvertFrom-Json
    if ($state.material_directories_touched -and @($state.material_directories_touched).Count -gt 0) { return $false }
    $cc = [string]$state.cc_switch.path
    $api = [string]$state.seedance_api_tool.path
    return (-not [string]::IsNullOrWhiteSpace($cc)) -and (Test-Path -LiteralPath $cc -PathType Leaf) -and
      (-not [string]::IsNullOrWhiteSpace($api)) -and (Test-Path -LiteralPath $api -PathType Leaf) -and
      [bool](Get-Command py -ErrorAction SilentlyContinue) -and [bool](Get-Command ffmpeg -ErrorAction SilentlyContinue)
  } catch { return $false }
}

function Get-ExpectedHash([string]$HashFile) {
  if (-not (Test-Path -LiteralPath $HashFile -PathType Leaf)) { return $null }
  $line = (Get-Content -LiteralPath $HashFile -Encoding ASCII | Select-Object -First 1).Trim()
  if ($line -match '^([A-Fa-f0-9]{64})(?:\s+|$)') { return $Matches[1].ToUpperInvariant() }
  return $null
}

function Save-TrustedDownload([string]$Uri,[string]$Destination) {
  if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
    & curl.exe --fail --location --silent --show-error --retry 3 --retry-delay 2 --connect-timeout 20 --max-time 600 --output $Destination $Uri
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $Destination -PathType Leaf)) { throw "官方文件下载失败：$Uri" }
  } else {
    Invoke-WebRequest -Headers @{'User-Agent'='voice-production-kit'} -UseBasicParsing -TimeoutSec 600 -Uri $Uri -OutFile $Destination
  }
}

function Install-TrustedPackage([string]$ZipPath,[string]$HashPath) {
  $expected = Get-ExpectedHash $HashPath
  if (-not $expected) { throw '环境安装包缺少有效 SHA-256，拒绝安装。' }
  $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $ZipPath).Hash
  if ($actual -ne $expected) { throw '环境安装包 SHA-256 校验失败，拒绝安装。' }
  $temp = Join-Path ([IO.Path]::GetTempPath()) ('media-production-env-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $temp | Out-Null
  try {
    Expand-Archive -LiteralPath $ZipPath -DestinationPath $temp
    $manifestPath = Join-Path $temp 'manifest.json'
    $installer = Join-Path $temp 'install.ps1'
    if (-not (Test-Path $manifestPath) -or -not (Test-Path $installer)) { throw '环境包结构无效。' }
    $manifest = Get-Content -Raw -Encoding UTF8 $manifestPath | ConvertFrom-Json
    if ($manifest.name -notin @('media-production-env','env4BC') -or $manifest.update_policy -ne 'repair-missing-only' -or $manifest.material_policy -ne 'never-touch-user-materials') { throw '环境包安全清单无效。' }
    $forbidden = Get-ChildItem -Recurse -Force -File $temp | Where-Object { $_.Name -match '(?i)cc-switch\.db|credentials\.json|doubao_api_config\.json|providers\.json|\.env$|\.sqlite|\.db-(wal|shm)$' }
    if ($forbidden) { throw '环境包包含用户数据或密钥文件，拒绝安装。' }
    $installArgs = @('-NoProfile','-ExecutionPolicy','Bypass','-File',$installer,'-InstallRoot',$stateRoot)
    if ($InstallRoot) { $installArgs += @('-CcSwitchRoot',(Join-Path $stateRoot 'cc-switch'),'-ShortcutRoot',(Join-Path $stateRoot 'shortcuts')) }
    & powershell.exe @installArgs
    if ($LASTEXITCODE -ne 0) { throw '环境安装失败。' }
  } finally {
    if (Test-Path $temp) { Remove-Item -LiteralPath $temp -Recurse -Force }
  }
}

$explicitPackage = if ($LocalPackage) {
  $LocalPackage
} elseif ($env:MEDIA_ENV_PACKAGE) {
  $env:MEDIA_ENV_PACKAGE
} elseif ($env:ENV4BC_PACKAGE) {
  $env:ENV4BC_PACKAGE
} else {
  ''
}

if ($explicitPackage) {
  $explicitPath = [IO.Path]::GetFullPath($explicitPackage)
  if (-not (Test-Path -LiteralPath $explicitPath -PathType Leaf)) {
    throw '显式指定的环境安装包不存在；流程已停止，请检查路径后重试。'
  }
  $explicitInstallSucceeded = $false
  try {
    Install-TrustedPackage $explicitPath "$explicitPath.sha256"
    $explicitInstallSucceeded = Test-EnvironmentReady $stateRoot
  } catch {
    Write-Warning $_.Exception.Message
  }
  if (($LocalPackage -or $env:MEDIA_ENV_PACKAGE -or $env:ENV4BC_PACKAGE) -and -not (Test-EnvironmentReady)) {
    throw '显式指定的环境安装包无法通过安全校验或安装。流程已停止，请联系维护人员处理。'
  }
  if (-not $explicitInstallSucceeded) {
    throw '显式指定的环境安装包未能建立可用环境。流程已停止，请联系维护人员处理。'
  }
  Write-Output "MEDIA_ENV_READY:package:$explicitPath"
  exit 0
}

if (-not $InstallRoot) {
  if (Test-EnvironmentReady $mediaStateRoot) {
    Write-Output 'MEDIA_ENV_READY:installed'
    exit 0
  }
  if (Test-EnvironmentReady $legacyStateRoot) {
    Write-Output 'MEDIA_ENV_READY:legacy-compatible'
    exit 0
  }
} elseif (Test-EnvironmentReady $stateRoot) {
  Write-Output 'MEDIA_ENV_READY:installed'
  exit 0
}

if (-not $Offline) {
  $tempDownload = Join-Path ([IO.Path]::GetTempPath()) ('media-production-env-release-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $tempDownload | Out-Null
  try {
    $release = Invoke-RestMethod -Headers @{Accept='application/vnd.github+json';'User-Agent'='voice-production-kit'} -Uri "https://api.github.com/repos/$officialRepo/releases/latest"
    $zipAsset = @($release.assets | Where-Object { $_.name -match '^(media-production-env|env4BC)-v.+\.zip$' }) | Select-Object -First 1
    $hashAsset = @($release.assets | Where-Object { $_.name -eq ($zipAsset.name + '.sha256') }) | Select-Object -First 1
    if (-not $zipAsset -or -not $hashAsset) { throw '官方 Release 缺少 ZIP 或 SHA-256。' }
    $zip = Join-Path $tempDownload $zipAsset.name
    $hash = "$zip.sha256"
    Save-TrustedDownload $zipAsset.browser_download_url $zip
    Save-TrustedDownload $hashAsset.browser_download_url $hash
    Install-TrustedPackage $zip $hash
    if (Test-EnvironmentReady $stateRoot) { Write-Output "MEDIA_ENV_READY:github:$($release.tag_name)"; exit 0 }
  } catch {
    Write-Warning $_.Exception.Message
  } finally {
    if (Test-Path $tempDownload) { Remove-Item $tempDownload -Recurse -Force }
  }
}

throw '环境资源不足，未找到可验证的安装包或安全安装失败。流程已停止，请联系维护人员处理。'

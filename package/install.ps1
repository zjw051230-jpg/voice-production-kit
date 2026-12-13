param(
  [string]$WorkspaceRoot = 'D:\VoiceWorkspace',
  [string]$ProjectName = 'default-project',
  [string]$ProjectRoot = '',
  [string]$CodexHome = '',
  [string]$DashboardShortcutPath = '',
  [Alias('Env4BCRoot')][string]$MediaEnvRoot = '',
  [Alias('Env4BCPackage')][string]$MediaEnvPackage = '',
  [switch]$Offline,
  [switch]$UpdateOnly,
  [switch]$Force
)

$ErrorActionPreference = 'Stop'
$packageRoot = $PSScriptRoot
$manifest = Get-Content -LiteralPath (Join-Path $packageRoot 'manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$resolverArgs = @('-NoProfile','-ExecutionPolicy','Bypass','-File',(Join-Path $packageRoot 'scripts\Resolve-Env4BC.ps1'))
if ($MediaEnvRoot) { $resolverArgs += @('-InstallRoot',$MediaEnvRoot) }
if ($MediaEnvPackage) { $resolverArgs += @('-LocalPackage',$MediaEnvPackage) }
if ($Offline) { $resolverArgs += '-Offline' }
& powershell.exe @resolverArgs
if ($LASTEXITCODE -ne 0) { throw 'media-production-env 检查或安装失败。' }
if ([string]::IsNullOrWhiteSpace($CodexHome)) {
  $CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }
}
if (-not (Get-Command py -ErrorAction SilentlyContinue)) { throw 'media-production-env 未能提供 Python，已停止，请联系维护人员处理。' }

$skillTarget = Join-Path $CodexHome 'skills'
New-Item -ItemType Directory -Force -Path $skillTarget | Out-Null
foreach ($skill in $manifest.skills) {
  $source = Join-Path (Join-Path $packageRoot 'skills') $skill
  $target = Join-Path $skillTarget $skill
  if (-not (Test-Path -LiteralPath $source)) { throw "Package is missing skill: $skill" }
  if ((Test-Path -LiteralPath $target) -and -not $Force) { throw "Skill already exists: $target. Use -Force only after approving replacement." }
  if (Test-Path -LiteralPath $target) {
    Move-Item -LiteralPath $target -Destination "$target.backup.$(Get-Date -Format 'yyyyMMddHHmmss')"
  }
  Copy-Item -LiteralPath $source -Destination $target -Recurse
}

# 用户 Skills 与官方 Skills 分离：首次安装可以建立分类目录；仅更新时不触碰此路径。
if (-not $UpdateOnly) {
  $userSkillRoot = Join-Path $WorkspaceRoot '声音本体\01_程序与工具\用户Skills'
  foreach ($dir in @('全局','角色','分任务')) { New-Item -ItemType Directory -Force -Path (Join-Path $userSkillRoot $dir) | Out-Null }
  if (-not (Test-Path -LiteralPath (Join-Path $userSkillRoot 'README.md'))) {
    @('# 用户 Skills\n\n此目录可放全局、角色和分任务 Skill。官方更新永不覆盖这里的内容。\n') | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $userSkillRoot 'README.md')
  }
}

if (-not $UpdateOnly) {
  $creator = Join-Path $skillTarget 'manage-voice-production\scripts\create_voice_project.py'
  $createArgs = @('-3','-B','-X','utf8',$creator,'--workspace-root',$WorkspaceRoot,'--project-name',$ProjectName)
  if ($ProjectRoot) { $createArgs += @('--project-root',$ProjectRoot) }
  & py @createArgs
  if ($LASTEXITCODE -ne 0) { throw "Project initialization failed: $LASTEXITCODE" }
}

$dashboardRoot = Join-Path $WorkspaceRoot '.codex-dashboard'
$dashboardApp = Join-Path $dashboardRoot 'app'
New-Item -ItemType Directory -Force -Path $dashboardApp | Out-Null
$dashboardExe = Join-Path $dashboardApp '配音任务看板.exe'
Copy-Item -LiteralPath (Join-Path $packageRoot 'program\配音任务看板.exe') -Destination $dashboardExe -Force
Copy-Item -LiteralPath (Join-Path $skillTarget 'voice-production-dashboard\scripts\voice_dashboard.py') -Destination (Join-Path $dashboardApp 'voice_dashboard.py') -Force
[ordered]@{schema_version=2;workspace_root=[IO.Path]::GetFullPath($WorkspaceRoot);app_mode='desktop-exe';copy_mode='copy-only-no-overwrite';installed_version=$manifest.version;updated_at=(Get-Date).ToString('o')} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dashboardApp 'dashboard-config.json') -Encoding UTF8
attrib +h $dashboardRoot | Out-Null

# BaaS 协作层：只放静态前端和本地回环代理，不放素材、密钥或生产状态。
$collabRoot = Join-Path $WorkspaceRoot '.voice-production-collab'
$collabApp = Join-Path $collabRoot 'baas-app'
$collabAgent = Join-Path $collabRoot 'local-agent'
New-Item -ItemType Directory -Force -Path $collabRoot | Out-Null
New-Item -ItemType Directory -Force -Path $collabApp, $collabAgent | Out-Null
Get-ChildItem -LiteralPath (Join-Path $packageRoot 'baas-app') -Force | Copy-Item -Destination $collabApp -Recurse -Force
Get-ChildItem -LiteralPath (Join-Path $packageRoot 'local-agent') -Force | Copy-Item -Destination $collabAgent -Recurse -Force
Copy-Item -LiteralPath (Join-Path $skillTarget 'voice-production-dashboard\scripts\voice_dashboard.py') -Destination (Join-Path $collabAgent 'voice_dashboard.py') -Force
[ordered]@{schema_version=1;workspace_root=[IO.Path]::GetFullPath($WorkspaceRoot);app_root=$collabApp;agent_script=(Join-Path $collabAgent 'voice_agent.py');agent_bind='127.0.0.1';agent_port=8765;materials_touched=$false;updated_at=(Get-Date).ToString('o')} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $collabRoot 'collab-config.json') -Encoding UTF8
attrib +h $collabRoot | Out-Null

if (-not $DashboardShortcutPath) { $DashboardShortcutPath = Join-Path ([Environment]::GetFolderPath('Desktop')) '配音任务看板.lnk' }
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut([IO.Path]::GetFullPath($DashboardShortcutPath))
try {
  $shortcut.TargetPath = [IO.Path]::GetFullPath($dashboardExe)
} catch [System.ArgumentException] {
  # On non-Chinese Windows locales (e.g. cp1252), WScript.Shell COM rejects non-ANSI TargetPath.
  $asciiExe = Join-Path $dashboardApp 'voice-dashboard.exe'
  if (Test-Path -LiteralPath $asciiExe) { Remove-Item -LiteralPath $asciiExe -Force }
  try {
    New-Item -ItemType HardLink -Path $asciiExe -Target $dashboardExe | Out-Null
  } catch {
    Copy-Item -LiteralPath $dashboardExe -Destination $asciiExe -Force
  }
  $shortcut.TargetPath = [IO.Path]::GetFullPath($asciiExe)
}
$shortcut.WorkingDirectory = [IO.Path]::GetFullPath($dashboardApp)
$shortcut.Description = 'Voice Production Dashboard'
$shortcut.Save()

if ($UpdateOnly) {
  & py -3 -B -X utf8 (Join-Path $packageRoot 'scripts\validate_package.py') --package-root $packageRoot
} else {
  & py -3 -B -X utf8 (Join-Path $packageRoot 'scripts\validate_package.py') --package-root $packageRoot --workspace-root $WorkspaceRoot --project-name $ProjectName --codex-home $CodexHome
}
if ($LASTEXITCODE -ne 0) { throw "Installation validation failed: $LASTEXITCODE" }
Write-Output "Install complete. Workspace: $WorkspaceRoot; project: $ProjectName"
Write-Output "Dashboard program: $dashboardExe"
Write-Output 'Environment owner: media-production-env (not modified by this installer)'

$toolStateRoot = Join-Path $WorkspaceRoot '.voice-production-toolkit'
New-Item -ItemType Directory -Force -Path $toolStateRoot | Out-Null
Copy-Item -LiteralPath (Join-Path $packageRoot 'scripts\Update-Toolkit.ps1') -Destination (Join-Path $toolStateRoot 'Update-Toolkit.ps1') -Force
[ordered]@{schema_version=2;repository='https://github.com/zjw051230-jpg/voice-production-kit';installed_version=$manifest.version;update_command="powershell -ExecutionPolicy Bypass -File `"$toolStateRoot\Update-Toolkit.ps1`" -WorkspaceRoot `"$WorkspaceRoot`"";managed_scope=@('Codex official skills','.codex-dashboard','.voice-production-collab','声音本体\01_程序与工具\用户Skills\README.md');user_skill_scope='声音本体\01_程序与工具\用户Skills';official_skill_scope=$skillTarget;protected_scope=@('声音本体\01_程序与工具\用户Skills','项目注册表.json','项目四大目录','.codex task records','API private configuration','素材','提示词','视频','MP3');updated_at=(Get-Date).ToString('o')} | ConvertTo-Json -Depth 6 | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $toolStateRoot 'update-source.json')
attrib +h $toolStateRoot | Out-Null

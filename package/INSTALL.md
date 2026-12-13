# 安装与更新 · v3.1.0

## 依赖

- Windows PowerShell and the Windows Python launcher (py).
- **media-production-env**, which owns Python, FFmpeg, API configuration, and model routing.
- Network access only when retrieving an official release or submitting real generation jobs.

## Fresh install

From the repository root:

    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\package\install.ps1 -WorkspaceRoot D:\配音工作区 -ProjectName 项目名

The installer checks the environment state at %LOCALAPPDATA%\media-production-env\install-state.json. It prefers an explicit package path, then a ready media-production-env state, then a ready legacy state. A missing or invalid explicit package stops the operation. If no state is ready, the resolver accepts a SHA-256-verified local package or the official environment release; it does not search third-party sources.

The installer deploys the declared voice skills, creates a project only for a fresh install, copies the dashboard, and installs the optional static collaboration app and local agent. It does not install or modify environment tools, private provider data, or API credentials.

New projects use the “声音本体 + 项目文件夹” layout. Existing projects keep their current layout; installation does not migrate project material. The workspace directory 声音本体\01_程序与工具\用户Skills is independent from official Codex Skills.

## Update only

To refresh declared tools without project creation or migration:

    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\package\install.ps1 -WorkspaceRoot D:\配音工作区 -CodexHome $env:CODEX_HOME -UpdateOnly -Force

UpdateOnly copies only manifest-declared official Skills and managed toolkit files. It does not create a project, change the project registry, initialize or migrate the workspace, or read or write user Skills. The updater snapshots project files and verifies their SHA-256 digests before and after the update.

Force backs up an existing official skill before replacement. It is not required to preserve or rewrite a user-authored skill.

## Environment compatibility

The media-production-env state root is preferred. Existing installations using the previous state root or old installer parameter names remain supported for 90 days or until the next minor release, whichever comes first. New installs should use the media-production-env name and location.

## Windows checks

Run the offline install smoke test with:

    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\test_install.ps1

Build the dashboard into the tracked program folder with the pinned requirements from scripts\dashboard-build-requirements.txt. To verify buildability without changing the bundled executable:

    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_dashboard.ps1 -Verify

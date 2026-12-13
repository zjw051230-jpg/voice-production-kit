#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Iterable


REQUIRED_PACKAGE = (
    "START-HERE.md", "INSTALL.md", "manifest.json", "install.ps1",
    "scripts/Resolve-Env4BC.ps1", "scripts/Update-Toolkit.ps1",
    "program/配音任务看板.exe",
)
TEXT_SUFFIXES = {
    ".js", ".html", ".css", ".yaml", ".yml", ".md", ".json",
    ".py", ".pyw", ".ps1", ".txt",
}
FORBIDDEN_NAMES = {
    "cc-switch.exe", "cc-switch.db", "seedance api配置工具.exe",
    "配置seedance api.ps1", "credentials.json", "doubao_api_config.json",
    ".env", "providers.json", "provider.json", "task-log.jsonl",
}
DATABASE_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".mdb", ".accdb", ".db-wal", ".db-shm"}
MEDIA_SUFFIXES = {
    ".aac", ".aiff", ".avi", ".bmp", ".flac", ".gif", ".jpeg", ".jpg",
    ".m4a", ".m4v", ".mkv", ".mov", ".mp3", ".mp4", ".mpeg", ".mpg",
    ".ogg", ".opus", ".png", ".svg", ".wav", ".webm", ".webp", ".wma",
}
FORBIDDEN_MATERIAL_PARTS = {
    "角色音色素材", "文字素材", "已生成视频", "已转mp3", "1.projects",
    "2.submission", "6.snapshot",
}
CACHE_DIRS = {"__pycache__", ".pytest_cache"}
LOCAL_RUNTIME_DIRS = {".git", ".anti-codex-state", ".venv", "venv", "node_modules"}
BLOCKED_TEXT_MARKERS = ("q1" + ".com", "Glacier" + "BaaS")
SECRET_PATTERNS = (
    re.compile(
        r'''(?i)(?:"|\b)(?:api[_-]?key|access[_-]?token|client[_-]?secret|secret)(?:"|\b)\s*[:=]\s*["']'''
        r'''(?!YOUR_API_KEY|YOUR_TOKEN|fixture(?:[_-]|$)|example(?:[_-]|$)|dummy(?:[_-]|$)|test(?:[_-]|$)|sample(?:[_-]|$)|placeholder(?:[_-]|$)|你的API_KEY|请在本机填写|<[^>]+>|\*+|\$\{|\{\{)[^"'\r\n]{20,}["']'''
    ),
    re.compile(r"\b(?:sk|gh[opsu])[-_][A-Za-z0-9_-]{20,}\b", re.I),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{24,}={0,2}"),
)


def _walk(root: Path, *, skip_local_runtime: bool) -> Iterable[Path]:
    if not root.exists():
        return
    excluded = LOCAL_RUNTIME_DIRS if skip_local_runtime else {".git"}
    for current, directories, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        directories[:] = sorted(
            name for name in directories
            if name.lower() not in excluded and not (current_path / name).is_symlink()
        )
        for name in sorted(directories):
            yield current_path / name
        for name in sorted(files):
            path = current_path / name
            if not path.is_symlink():
                yield path


def _content_errors(root: Path, *, skip_local_runtime: bool, allowed_binaries: set[str]) -> list[str]:
    errors: list[str] = []
    for path in _walk(root, skip_local_runtime=skip_local_runtime):
        relative = path.relative_to(root)
        rel = relative.as_posix()
        lowered_parts = {part.lower() for part in relative.parts}
        suffix = path.suffix.lower()
        if lowered_parts & {name.lower() for name in CACHE_DIRS}:
            errors.append(f"cache directory: {rel}")
        if suffix in {".pyc", ".pyo", ".log", ".tmp", ".bak"} or path.name == ".DS_Store":
            errors.append(f"cache/runtime file: {rel}")
        if any(part.lower() in {item.lower() for item in FORBIDDEN_MATERIAL_PARTS} for part in relative.parts):
            errors.append(f"material/runtime directory: {rel}")
        if not path.is_file():
            continue
        if path.name.lower() in FORBIDDEN_NAMES:
            errors.append(f"environment/private file: {rel}")
        if suffix in DATABASE_SUFFIXES:
            errors.append(f"database file: {rel}")
        if suffix in MEDIA_SUFFIXES:
            errors.append(f"media file: {rel}")
        if suffix in {".exe", ".dll", ".so", ".dylib", ".bin", ".zip", ".7z"} and rel not in allowed_binaries:
            errors.append(f"unexpected binary/archive: {rel}")
        if suffix in TEXT_SUFFIXES:
            try:
                content = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError) as exc:
                errors.append(f"unreadable text file {rel}: {exc}")
                continue
            if any(marker.casefold() in content.casefold() for marker in BLOCKED_TEXT_MARKERS):
                errors.append(f"blocked internal-domain marker: {rel}")
            if any(pattern.search(content) for pattern in SECRET_PATTERNS):
                errors.append(f"possible secret: {rel}")
    return errors


def validate_package(package: Path) -> tuple[list[str], dict]:
    errors: list[str] = []
    for relative in REQUIRED_PACKAGE:
        if not (package / relative).is_file():
            errors.append(f"missing package file: {relative}")
    try:
        manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"invalid manifest: {exc}"], {}

    if manifest.get("version") != "3.1.0":
        errors.append("manifest version must be 3.1.0")
    if manifest.get("environment_dependency") != "media-production-env":
        errors.append("environment dependency must be media-production-env")
    if set(manifest.get("bundled_programs", {})) != {"voice_dashboard"}:
        errors.append("voice package may bundle only the voice dashboard")
    for skill in manifest.get("skills", []):
        if not (package / "skills" / skill / "SKILL.md").is_file():
            errors.append(f"missing skill: {skill}")

    resolver_path = package / "scripts/Resolve-Env4BC.ps1"
    updater_path = package / "scripts/Update-Toolkit.ps1"
    install_path = package / "install.ps1"
    try:
        resolver = resolver_path.read_text(encoding="utf-8-sig")
        updater = updater_path.read_text(encoding="utf-8-sig")
        installer = install_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        errors.append(f"missing installer contract file: {exc}")
        resolver = updater = installer = ""
    if (
        "zjw051230-jpg/media-production-env" not in resolver
        or "SHA-256" not in resolver
        or "联系维护人员" not in resolver
        or "if (($LocalPackage -or $env:MEDIA_ENV_PACKAGE -or $env:ENV4BC_PACKAGE) -and -not (Test-EnvironmentReady))" not in resolver
    ):
        errors.append("media-production-env trust, explicit-package stop, or install contract is incomplete")
    if (
        "zjw051230-jpg/voice-production-kit" not in updater
        or "SHA-256" not in updater
        or "-UpdateOnly" not in updater
        or "Revision must be latest or a plain release tag." not in updater
    ):
        errors.append("GitHub update contract is incomplete")
    if "Alias('Env4BCRoot')" not in installer or "Alias('Env4BCPackage')" not in installer:
        errors.append("legacy installer parameter aliases are missing")
    if "if (-not $UpdateOnly)" not in installer or "用户 Skills" not in installer:
        errors.append("UpdateOnly must skip project creation and leave user Skills untouched")

    allowed_binary = {"program/配音任务看板.exe"}
    errors.extend(_content_errors(package, skip_local_runtime=False, allowed_binaries=allowed_binary))
    return sorted(set(errors)), manifest


def validate_install(workspace: Path, project_name: str, codex_home: Path, manifest: dict) -> list[str]:
    errors: list[str] = []
    registry_path = workspace / "项目注册表.json"
    if not registry_path.is_file():
        return ["workspace project registry is missing"]
    registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
    entry = registry.get("projects", {}).get(project_name)
    if not entry:
        return [f"project is not registered: {project_name}"]
    project = Path(entry["project_root"])
    for dirname in ("01_输入资料", "02_生产成品", "03_交付与版本", "04_管理与记录", ".codex"):
        if not (project / dirname).is_dir():
            errors.append(f"project directory missing: {dirname}")
    for skill in manifest.get("skills", []):
        if not (codex_home / "skills" / skill / "SKILL.md").is_file():
            errors.append(f"installed skill missing: {skill}")
    dashboard = workspace / ".codex-dashboard" / "app" / "配音任务看板.exe"
    config = dashboard.parent / "dashboard-config.json"
    if not dashboard.is_file() or not config.is_file():
        errors.append("installed voice dashboard is incomplete")
    collab = workspace / ".voice-production-collab"
    if not (collab / "baas-app" / "index.html").is_file() or not (collab / "local-agent" / "voice_agent.py").is_file():
        errors.append("installed BaaS collaboration app is incomplete")
    if (workspace / ".codex-tools").exists():
        errors.append("voice installer must not create environment tool directory")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--package-root", required=True, type=Path)
    parser.add_argument("--repo-root", type=Path, help="Also audit all active repository files, including tests and docs.")
    parser.add_argument("--workspace-root", type=Path)
    parser.add_argument("--project-name")
    parser.add_argument("--codex-home", type=Path)
    args = parser.parse_args()

    package = args.package_root.resolve()
    errors, manifest = validate_package(package)
    if args.repo_root:
        repo = args.repo_root.resolve()
        if not repo.is_dir():
            errors.append(f"repository root is not a directory: {repo}")
        else:
            errors.extend(_content_errors(
                repo,
                skip_local_runtime=True,
                allowed_binaries={"package/program/配音任务看板.exe"},
            ))
            version_path = repo / "VERSION"
            if version_path.is_file() and version_path.read_text(encoding="utf-8-sig").strip() != manifest.get("version"):
                errors.append("VERSION does not match package manifest")
    if args.workspace_root and args.project_name and args.codex_home:
        errors.extend(validate_install(args.workspace_root.resolve(), args.project_name, args.codex_home.resolve(), manifest))
    if errors:
        print("VALIDATION FAILED")
        for error in sorted(set(errors)):
            print(f"- {error}")
        return 1
    print(json.dumps({
        "status": "OK",
        "version": manifest["version"],
        "environment_dependency": "media-production-env",
        "repo_audit": bool(args.repo_root),
        "materials_touched": False,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "package"
TEXT_SUFFIXES = {".py", ".js", ".html", ".ps1", ".md", ".json", ".yml", ".yaml", ".txt"}
BLOCKED_MARKERS = ("q1" + ".com", "Glacier" + "BaaS")
REMOVED_PDFS = (
    Path("docs/配音工具v2.0使用说明.pdf"),
    Path("docs/配音工具v2.0详细使用手册.pdf"),
    Path("package/配音工具v2.1快速操作说明.pdf"),
    Path("package/配音工具v2.1详细使用手册.pdf"),
)


def active_text_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        check=True,
        stdout=subprocess.PIPE,
    )
    files: list[Path] = []
    for raw_path in result.stdout.split(b"\0"):
        if not raw_path:
            continue
        path = ROOT / Path(raw_path.decode("utf-8", errors="surrogateescape"))
        if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES:
            files.append(path)
    return files


class ReleaseAcceptanceTests(unittest.TestCase):
    def test_full_package_and_repository_validator(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(PACKAGE / "scripts" / "validate_package.py"),
                "--package-root",
                str(PACKAGE),
                "--repo-root",
                str(ROOT),
            ],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('"repo_audit": true', result.stdout)

    def test_repository_text_has_no_blocked_markers(self) -> None:
        files = active_text_files()
        self.assertTrue(files, "No active text files were found.")
        for path in files:
            content = path.read_text(encoding="utf-8-sig", errors="replace").casefold()
            for marker in BLOCKED_MARKERS:
                self.assertNotIn(marker.casefold(), content, f"Blocked marker in {path.relative_to(ROOT)}")

    def test_version_manifest_and_dashboard_artifact(self) -> None:
        version = (ROOT / "VERSION").read_text(encoding="utf-8-sig").strip()
        manifest = json.loads((PACKAGE / "manifest.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(version, "3.1.0")
        self.assertEqual(manifest.get("version"), version)
        dashboard = PACKAGE / "program" / "配音任务看板.exe"
        self.assertTrue(dashboard.is_file())
        self.assertGreater(dashboard.stat().st_size, 0)

    def test_historical_pdfs_are_removed(self) -> None:
        for relative in REMOVED_PDFS:
            with self.subTest(path=str(relative)):
                self.assertFalse((ROOT / relative).exists())


if __name__ == "__main__":
    unittest.main()

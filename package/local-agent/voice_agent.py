#!/usr/bin/env python3
"""Loopback-only companion for the collaboration voice dashboard."""
from __future__ import annotations

import argparse
import importlib.util
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


API_AGENT_NAME = "voice-local-agent"
API_VERSION = "0.3"
TOKEN_HEADER = "x-voice-agent-token"
SCAN_FIELDS = (
    "source_name", "key", "project", "task_id", "status", "stage", "done",
    "total", "downloaded", "complete", "qc_verdict", "updated_at",
)


def load_dashboard_module(script: Path):
    spec = importlib.util.spec_from_file_location("voice_dashboard_for_agent", script)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载看板扫描器")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def open_directory_native(target: Path) -> None:
    if os.name == "nt":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


class Agent:
    def __init__(
        self,
        workspace: Path,
        dashboard_script: Path,
        allowed_origins: set[str] | None = None,
        session_token: str | None = None,
        ui_root: Path | None = None,
    ):
        self.workspace = workspace.resolve()
        self.dashboard = load_dashboard_module(dashboard_script)
        self.allowed_origins = set(allowed_origins or ())
        self.session_token = session_token or secrets.token_urlsafe(24)
        default_ui_root = Path(__file__).resolve().parent.parent / "baas-app"
        selected_ui_root = ui_root if ui_root is not None else default_ui_root
        self.ui_root = selected_ui_root.resolve() if selected_ui_root.is_dir() else None

    def scan(self) -> list[dict]:
        return self.dashboard.scan_workspace(self.workspace)

    def projects(self) -> list[dict]:
        return [{"name": name} for name, _root in self.dashboard.load_projects(self.workspace)]

    def qc_summary(self) -> dict:
        counts = {"checked": 0, "pass": 0, "warn": 0, "fail": 0}
        by_project: dict[str, dict[str, int]] = {}
        for project_name, root in self.dashboard.load_projects(self.workspace):
            video_root = self.dashboard.find_named(root, "已生成视频", "02_生产成品/01_生成视频")
            jobs_by_task = self.dashboard.collect_jobs(video_root)
            proj_counts = {"checked": 0, "pass": 0, "warn": 0, "fail": 0}
            for jobs in jobs_by_task.values():
                for job in jobs:
                    verdict, _score = self.dashboard.job_qc(job)
                    if verdict in {"pass", "warn", "fail"}:
                        counts["checked"] += 1
                        counts[verdict] += 1
                        proj_counts["checked"] += 1
                        proj_counts[verdict] += 1
            by_project[project_name] = proj_counts
        return {"totals": counts, "projects": by_project}

    def open_output(self, key: str) -> dict:
        _row, files = self.dashboard.resolve_completed(self.workspace, key)
        target_file = next((path for path in files if path.suffix.lower() == ".mp3"), files[0])
        target = target_file.parent.resolve()
        if not self._inside_workspace(target) or target == self.workspace:
            raise ValueError("拒绝打开工作区之外的路径")
        open_directory_native(target)
        return {"opened": True}

    def _inside_workspace(self, path: Path) -> bool:
        try:
            path.relative_to(self.workspace)
            return True
        except ValueError:
            return False

    def is_origin_allowed(self, origin: str | None) -> bool:
        if not origin or origin == "null":
            return False
        if origin in self.allowed_origins:
            return True
        if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}", origin):
            if not re.fullmatch(r"http://\[::1\]:[0-9]{1,5}", origin):
                return False
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError:
            return False
        if (parsed.scheme != "http" or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment or port is None or not 1 <= port <= 65535):
            return False
        return parsed.hostname in {"127.0.0.1", "localhost", "::1"}

    def _json_response(self, status: int, payload: object, origin: str | None) -> tuple[int, dict[str, str], bytes]:
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
        }
        if origin and self.is_origin_allowed(origin):
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"
        return status, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _static_response(self, route: str) -> tuple[int, dict[str, str], bytes]:
        if self.ui_root is None:
            return 404, {"Content-Type": "application/json; charset=utf-8"}, b'{"ok":false,"error":"not_found"}'
        relative = {"/": "index.html", "/app.js": "app.js", "/styles.css": "styles.css"}.get(route)
        if relative is None:
            return 404, {"Content-Type": "application/json; charset=utf-8"}, b'{"ok":false,"error":"not_found"}'
        target = self.ui_root / relative
        try:
            target.resolve().relative_to(self.ui_root)
            raw = target.read_bytes()
        except (OSError, ValueError):
            return 404, {"Content-Type": "application/json; charset=utf-8"}, b'{"ok":false,"error":"not_found"}'
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if relative == "index.html":
            page = raw.decode("utf-8")
            token_meta = f'<meta name="voice-agent-token" content="{self.session_token}">'
            meta_pattern = r'<meta\s+name=["\']voice-agent-token["\']\s+content=["\'][^"\']*["\']\s*/?>'
            if re.search(meta_pattern, page, flags=re.IGNORECASE):
                page = re.sub(meta_pattern, token_meta, page, count=1, flags=re.IGNORECASE)
            elif re.search(r"</head\s*>", page, flags=re.IGNORECASE):
                page = re.sub(r"</head\s*>", token_meta + "\n</head>", page, count=1, flags=re.IGNORECASE)
            raw = page.encode("utf-8")
            content_type = "text/html"
        return 200, {
            "Content-Type": f"{content_type}; charset=utf-8",
            "Cache-Control": "no-store",
        }, raw

    def dispatch_request(
        self, method: str, path: str, headers: dict[str, str], body_bytes: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        lowered_headers = {str(key).lower(): str(value) for key, value in headers.items()}
        origin = lowered_headers.get("origin")
        if origin is not None and not self.is_origin_allowed(origin):
            return self._json_response(403, {"ok": False, "error": "origin_forbidden"}, None)
        route = urlsplit(path).path
        method = method.upper()
        cors_headers = {}
        if origin and self.is_origin_allowed(origin):
            cors_headers = {
                "Access-Control-Allow-Origin": origin,
                "Vary": "Origin",
                "Access-Control-Allow-Headers": "Content-Type, X-Voice-Agent-Token",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            }
        if method == "OPTIONS":
            return 204, {"Content-Type": "text/plain; charset=utf-8", **cors_headers}, b""
        if method == "GET" and route in {"/", "/app.js", "/styles.css"}:
            status, response_headers, response_body = self._static_response(route)
            return status, {**response_headers, **cors_headers}, response_body
        if method == "GET":
            try:
                if route == "/api/health":
                    payload = {
                        "ok": True, "agent": API_AGENT_NAME, "version": API_VERSION,
                        "workspace_name": self.workspace.name or "workspace",
                    }
                elif route == "/api/scan":
                    rows = [
                        {field: row[field] for field in SCAN_FIELDS if field in row}
                        for row in self.scan()
                    ]
                    payload = {"ok": True, "tasks": rows}
                elif route == "/api/projects":
                    payload = {"ok": True, "projects": self.projects()}
                elif route == "/api/qc-summary":
                    payload = {"ok": True, **self.qc_summary()}
                else:
                    payload = {"ok": False, "error": "not_found"}
                    return self._json_response(404, payload, origin)
                return self._json_response(200, payload, origin)
            except Exception:
                return self._json_response(500, {"ok": False, "error": "agent_error"}, origin)
        if method == "POST":
            if route != "/api/open-output":
                return self._json_response(404, {"ok": False, "error": "not_found"}, origin)
            supplied_token = lowered_headers.get(TOKEN_HEADER, "").encode("utf-8")
            expected_token = self.session_token.encode("utf-8")
            if not secrets.compare_digest(supplied_token, expected_token):
                return self._json_response(401, {"ok": False, "error": "unauthorized"}, origin)
            try:
                body = json.loads(body_bytes or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                return self._json_response(400, {"ok": False, "error": "invalid_json"}, origin)
            if not isinstance(body, dict):
                return self._json_response(400, {"ok": False, "error": "invalid_request"}, origin)
            key = str(body.get("key") or "")
            if not key or len(key) > 300:
                return self._json_response(400, {"ok": False, "error": "invalid_task_key"}, origin)
            try:
                payload = {"ok": True, **self.open_output(key)}
                return self._json_response(200, payload, origin)
            except ValueError as error:
                return self._json_response(400, {"ok": False, "error": str(error)}, origin)
            except Exception:
                return self._json_response(500, {"ok": False, "error": "agent_error"}, origin)
        return self._json_response(405, {"ok": False, "error": "method_not_allowed"}, origin)


class Handler(BaseHTTPRequestHandler):
    server_version = "VoiceLocalAgent/0.3"

    def _dispatch(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b""
        status, headers, raw = self.server.agent.dispatch_request(  # type: ignore[attr-defined]
            self.command, self.path, dict(self.headers.items()), body,
        )
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()


def main() -> int:
    parser = argparse.ArgumentParser(description="配音协作看板本地工作代理")
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--dashboard-script", type=Path)
    parser.add_argument("--ui-root", type=Path)
    parser.add_argument("--session-token", help="固定会话令牌（仅用于测试或受控启动）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allowed-origin", action="append", default=[])
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("本地代理只允许绑定回环地址")
    workspace = args.workspace_root.resolve()
    if not workspace.is_dir():
        parser.error(f"工作区不存在：{workspace}")
    script = args.dashboard_script
    if script is None:
        bundled = Path(__file__).resolve().with_name("voice_dashboard.py")
        script = bundled if bundled.is_file() else Path(__file__).resolve().parents[1] / "skills" / "voice-production-dashboard" / "scripts" / "voice_dashboard.py"
    if not script.is_file():
        parser.error(f"找不到看板扫描器：{script}")
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.agent = Agent(  # type: ignore[attr-defined]
        workspace, script, set(args.allowed_origin), args.session_token, args.ui_root,
    )
    print(f"Voice local agent listening on http://{args.host}:{args.port}")
    print(f"Workspace: {workspace.name}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

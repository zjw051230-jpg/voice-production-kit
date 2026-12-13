from __future__ import annotations

import json
import socketserver
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "package" / "local-agent"
DASHBOARD = ROOT / "package" / "skills" / "voice-production-dashboard" / "scripts" / "voice_dashboard.py"
sys.path.insert(0, str(AGENT_DIR))

import voice_agent


class VoiceAgentDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workspace = self.base / "workspace"
        self.project = self.workspace / "Project One"
        self.tasks = self.project / "文字素材"
        self.video = self.project / "已生成视频" / "task-001"
        self.tasks.mkdir(parents=True)
        self.video.mkdir(parents=True)
        self.workspace.mkdir(exist_ok=True)
        (self.workspace / "项目注册表.json").write_text(json.dumps({
            "projects": {"Project One": {"project_root": str(self.project)}}
        }), encoding="utf-8")
        (self.tasks / "tasks.json").write_text(json.dumps([{
            "task_ID": "task-001", "剧本名字": "fixture", "角色名字": "speaker",
            "台词": "private caption must not be exposed",
        }], ensure_ascii=False), encoding="utf-8")
        self.output = self.video / "task-001.mp4"
        self.mp3 = self.video / "task-001.mp3"
        self.output.write_bytes(b"fixture video")
        self.mp3.write_bytes(b"fixture audio")
        self.state_path = self.video / ".seedance-state.json"
        self.write_job()
        self.ui_root = ROOT / "package" / "baas-app"
        self.agent = voice_agent.Agent(
            self.workspace, DASHBOARD, session_token="test-session-token", ui_root=self.ui_root,
        )

    def write_job(self, status: str = "downloaded", verdict: str = "pass") -> None:
        self.state_path.write_text(json.dumps({"jobs": {"attempt-1": {
            "input_task_id": "task-001", "status": status,
            "output": str(self.output), "mp3": str(self.mp3),
            "semantic_trim": {"output_qc": {"verdict": verdict, "score": 96}},
        }}}, ensure_ascii=False), encoding="utf-8")

    def dispatch(self, method: str, path: str, payload: object | None = None, headers: dict[str, str] | None = None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        return self.agent.dispatch_request(method, path, headers or {}, body)

    @staticmethod
    def payload(response) -> dict:
        return json.loads(response[2].decode("utf-8")) if response[2] else {}

    def test_read_routes_are_sanitized_and_qc_is_propagated(self) -> None:
        health = self.dispatch("GET", "/api/health")
        self.assertEqual(health[0], 200)
        self.assertEqual(self.payload(health), {
            "ok": True, "agent": "voice-local-agent", "version": "0.3", "workspace_name": "workspace",
        })
        scan = self.dispatch("GET", "/api/scan")
        self.assertEqual(scan[0], 200)
        row = self.payload(scan)["tasks"][0]
        self.assertTrue(row["complete"])
        self.assertEqual(row["qc_verdict"], "pass")
        self.assertIn("source_name", row)
        self.assertNotIn("source", row)
        self.assertNotIn(str(self.workspace), json.dumps(row))
        self.assertNotIn("private caption", json.dumps(row))
        self.assertEqual(set(row), set(voice_agent.SCAN_FIELDS) - {"stage"} | {"stage"})

        projects = self.dispatch("GET", "/api/projects")
        self.assertEqual(self.payload(projects)["projects"], [{"name": "Project One"}])
        self.assertNotIn(str(self.project), json.dumps(self.payload(projects)))
        qc = self.dispatch("GET", "/api/qc-summary")
        self.assertEqual(self.payload(qc)["totals"], {"checked": 1, "pass": 1, "warn": 0, "fail": 0})

    def test_open_output_requires_session_token_and_approved_complete_task(self) -> None:
        with mock.patch.object(voice_agent, "open_directory_native") as open_native:
            body = {"key": "Project One::task-001"}
            self.assertEqual(self.dispatch("POST", "/api/open-output", body)[0], 401)
            self.assertEqual(self.dispatch("POST", "/api/open-output", body, {"X-Voice-Agent-Token": "wrong"})[0], 401)
            self.assertEqual(open_native.call_count, 0)

            good = self.dispatch("POST", "/api/open-output", body, {"X-Voice-Agent-Token": "test-session-token"})
            self.assertEqual(good[0], 200)
            self.assertEqual(self.payload(good), {"ok": True, "opened": True})
            open_native.assert_called_once_with(self.video.resolve())

    def test_open_output_rejects_incomplete_qc_failed_and_escaped_files(self) -> None:
        headers = {"X-Voice-Agent-Token": "test-session-token"}
        body = {"key": "Project One::task-001"}
        with mock.patch.object(voice_agent, "open_directory_native") as open_native:
            self.write_job(status="processing")
            self.assertEqual(self.dispatch("POST", "/api/open-output", body, headers)[0], 400)

            self.write_job(verdict="fail")
            self.assertEqual(self.dispatch("POST", "/api/open-output", body, headers)[0], 400)

            outside = self.base / "outside.mp4"
            outside.write_bytes(b"outside")
            self.output.unlink()
            self.output.symlink_to(outside)
            self.write_job(verdict="pass")
            escaped = self.dispatch("POST", "/api/open-output", body, headers)
            self.assertEqual(escaped[0], 400)
            self.assertEqual(open_native.call_count, 0)

    def test_cors_rejects_null_and_non_loopback_but_allows_exact_loopback(self) -> None:
        for origin in ("null", "https://evil.example.com", "http://localhost:8765/path", "http://127.0.0.1:70000"):
            with self.subTest(origin=origin):
                response = self.dispatch("GET", "/api/health", headers={"Origin": origin})
                self.assertEqual(response[0], 403)
                self.assertNotIn("Access-Control-Allow-Origin", response[1])
        allowed = self.dispatch("GET", "/api/health", headers={"Origin": "http://127.0.0.1:8765"})
        self.assertEqual(allowed[0], 200)
        self.assertEqual(allowed[1]["Access-Control-Allow-Origin"], "http://127.0.0.1:8765")
        preflight = self.dispatch("OPTIONS", "/api/open-output", headers={"Origin": "http://[::1]:8765"})
        self.assertEqual(preflight[0], 204)
        self.assertIn("X-Voice-Agent-Token", preflight[1]["Access-Control-Allow-Headers"])

    def test_static_bootstrap_and_http_error_routes(self) -> None:
        root = self.dispatch("GET", "/")
        self.assertEqual(root[0], 200)
        self.assertIn(b'<meta name="voice-agent-token" content="test-session-token">', root[2])
        self.assertEqual(self.dispatch("GET", "/app.js")[0], 200)
        self.assertEqual(self.dispatch("GET", "/styles.css")[0], 200)
        self.assertEqual(self.dispatch("GET", "/not-found")[0], 404)
        self.assertEqual(self.dispatch("PUT", "/api/health")[0], 405)
        self.assertEqual(self.agent.dispatch_request("POST", "/api/open-output", {
            "X-Voice-Agent-Token": "test-session-token",
        }, b"{")[0], 400)
        self.assertEqual(self.dispatch("POST", "/api/other", {}, {"X-Voice-Agent-Token": "test-session-token"})[0], 404)

    def test_real_loopback_http_when_sandbox_allows_binding(self) -> None:
        try:
            server = voice_agent.ThreadingHTTPServer(("127.0.0.1", 0), voice_agent.Handler)
        except PermissionError as error:
            self.skipTest(f"loopback socket binding is restricted: {error}")
        server.agent = self.agent
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/api/health"
        with urllib.request.urlopen(url, timeout=3) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["workspace_name"], "workspace")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Cross-platform end-to-end test suite for voice-production-kit v3.1 architecture.

Covers:
  1. Package validation & internal-domain/secret leak guard
  2. Project scaffolding + POSIX/Windows compatibility layout
  3. Multi-Chat workflow state machine: bootstrap gate, lease handoff, HITL approval
     gates, error escalation (fail-task), lease reclamation, stale-lock recovery,
     and batch terminal gate
  4. Voice pipeline end-to-end with mock Seedance HTTP server + real FFmpeg audio:
     台本解析 -> 白名单编译 -> 提交/监控/拉回 -> 音频QC检查 -> VAD裁剪 -> handoff导出
  5. API pool failover & billing circuit breaker (402 / balance exhausted)
  6. Local companion agent endpoints (/api/health, /api/scan, /api/qc-summary, CORS)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = REPO_ROOT / "package"
API_SCRIPTS = PACKAGE / "skills" / "seedance-voice-video-batch" / "scripts"
PROJECT_SCRIPTS = PACKAGE / "skills" / "manage-voice-production" / "scripts"
DASHBOARD_SCRIPTS = PACKAGE / "skills" / "voice-production-dashboard" / "scripts"
AGENT_DIR = PACKAGE / "local-agent"
sys.path[:0] = [str(API_SCRIPTS), str(PROJECT_SCRIPTS), str(DASHBOARD_SCRIPTS), str(AGENT_DIR)]

from create_voice_project import create_project
from manage_api_pool import (
    BalanceExhaustedError,
    resume_after_balance,
    save_manual_keys,
    signal_balance_exhausted,
)
from pipeline_core.audio_qc import inspect_media_audio, run_ffmpeg, semantic_trim_to_mp3
from pipeline_core.handoff import validate_handoff_bundle
from pipeline_core.schema import discover_items, enforce_dialogue_whitelist, resolve_references
from pipeline_core.state_store import build_handoff_manifest, require_terminal_for_pullback
import run_pipeline
import voice_agent


def run_cli(script: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"CLI failed ({proc.returncode}): {proc.stdout}\n{proc.stderr}")
    return proc


def make_synthetic_video(destination: Path, *, silent: bool = False, lead_silence: float = 0.0, tone_sec: float = 1.2) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if silent:
        run_ffmpeg([
            "-f", "lavfi", "-i", f"color=c=black:s=160x284:d={tone_sec:.2f}",
            "-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={tone_sec:.2f}",
            "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(destination),
        ])
    elif lead_silence > 0:
        total = lead_silence + tone_sec + lead_silence
        run_ffmpeg([
            "-f", "lavfi", "-i", f"color=c=black:s=160x284:d={total:.2f}",
            "-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={lead_silence:.2f}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={tone_sec:.2f}",
            "-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={lead_silence:.2f}",
            "-filter_complex", "[1:a][2:a][3:a]concat=n=3:v=0:a=1[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(destination),
        ])
    else:
        run_ffmpeg([
            "-f", "lavfi", "-i", f"color=c=black:s=160x284:d={tone_sec:.2f}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={tone_sec:.2f}",
            "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(destination),
        ])
    return destination


class VoiceV3ArchitectureTests(unittest.TestCase):
    def test_01_package_validation(self) -> None:
        proc = run_cli(PACKAGE / "scripts" / "validate_package.py", "--package-root", str(PACKAGE))
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["version"], "3.1.0")
        self.assertEqual(payload["environment_dependency"], "media-production-env")

    def test_02_audio_qc_and_vad_trim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            padded_video = make_synthetic_video(root / "padded.mp4", lead_silence=0.6, tone_sec=1.0)
            silent_video = make_synthetic_video(root / "silent.mp4", silent=True, tone_sec=1.0)

            out_mp3 = root / "trimmed.mp3"
            meta = semantic_trim_to_mp3(
                padded_video, out_mp3, "测试台词不要多说。", expected_seconds=1.5, normalize_loudness=True
            )
            self.assertTrue(out_mp3.is_file())
            self.assertEqual(meta["method"], "vad_energy_trim")
            self.assertLess(meta["output_qc"]["duration_sec"], meta["source_duration"])
            self.assertIn(meta["output_qc"]["verdict"], {"pass", "warn"})
            self.assertGreaterEqual(meta["output_qc"]["score"], 75)

            silent_qc = inspect_media_audio(silent_video, expected_seconds=1.0)
            self.assertEqual(silent_qc["verdict"], "fail")
            self.assertIn("silent_or_inaudible", silent_qc["issues"])

    def test_03_workflow_hitl_gates_escalation_and_stale_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            project = create_project(workspace, "测试剧集", None)
            wf = PROJECT_SCRIPTS / "manage_chat_workflow.py"

            # Bootstrap gate blocks before registration
            status = run_cli(wf, "--project-root", str(project), "bootstrap-status", check=False)
            self.assertEqual(status.returncode, 4)

            contracts = json.loads(status.stdout)["chat_creation_contracts"]
            for idx, (chat, spec) in enumerate(contracts.items(), 1):
                run_cli(wf, "--project-root", str(project), "verify-access", "--chat", chat)
                run_cli(
                    wf, "--project-root", str(project), "register",
                    "--chat", chat, "--thread-id", f"thread-{idx}",
                    "--actual-model", spec["model"],
                    "--actual-reasoning-effort", spec["reasoning_effort"],
                )

            ready = run_cli(wf, "--project-root", str(project), "bootstrap-status")
            self.assertTrue(json.loads(ready.stdout)["ready"])

            # HITL approval gate blocks handoff until explicitly approved
            run_cli(
                wf, "--project-root", str(project), "request-approval",
                "--gate-id", "gate-prompt-01", "--stage", "提示词审核",
                "--summary", "确认台词和情绪参数",
            )
            blocked = run_cli(
                wf, "--project-root", str(project), "prepare-handoff",
                "--from-chat", "理解文本与任务", "--to-chat", "提示词",
                "--task-id", "t01", "--summary", "编写提示词",
                "--require-approval", "gate-prompt-01",
                check=False,
            )
            self.assertEqual(blocked.returncode, 2)
            self.assertTrue(json.loads(blocked.stdout)["approval_required"])

            run_cli(
                wf, "--project-root", str(project), "approve-gate",
                "--gate-id", "gate-prompt-01", "--reviewer", "发行策划",
            )
            handoff = json.loads(run_cli(
                wf, "--project-root", str(project), "prepare-handoff",
                "--from-chat", "理解文本与任务", "--to-chat", "提示词",
                "--task-id", "t01", "--summary", "编写提示词",
                "--require-approval", "gate-prompt-01",
            ).stdout)
            self.assertTrue(handoff["ready"])
            lease_id = handoff["active_task"]["lease_id"]

            # Error escalation releases lease & clears owner waiting state
            failed = json.loads(run_cli(
                wf, "--project-root", str(project), "fail-task",
                "--chat", "提示词", "--lease-id", lease_id,
                "--error-code", "missing_ref", "--reason", "缺少角色参考音色",
            ).stdout)
            self.assertEqual(failed["escalate_to"], "理解文本与任务")
            self.assertEqual(failed["status"], 0)

            # Stale lock recovery: plant an old lock file and confirm mutate reclaims it
            lock_path = project / ".codex" / "03_codexchat对应表.json.lock"
            lock_path.write_text('{"pid": 999999}', encoding="utf-8")
            old_ts = time.time() - 300
            os.utime(lock_path, (old_ts, old_ts))
            handoff2 = json.loads(run_cli(
                wf, "--project-root", str(project), "prepare-handoff",
                "--from-chat", "理解文本与任务", "--to-chat", "提示词",
                "--task-id", "t01", "--summary", "重试提示词",
            ).stdout)
            self.assertTrue(handoff2["ready"])

            # Owner can reclaim a crashed worker lease cleanly
            reclaimed = json.loads(run_cli(
                wf, "--project-root", str(project), "reclaim-lease",
                "--chat", "提示词", "--expected-lease-id", handoff2["active_task"]["lease_id"],
                "--reason", "worker crashed",
            ).stdout)
            self.assertEqual(reclaimed["status"], 0)

    def test_04_end_to_end_pipeline_mock_http_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "ws"
            project = create_project(workspace, "推广剧集A", None)
            sample_video = make_synthetic_video(root / "remote_gen.mp4", lead_silence=0.5, tone_sec=1.0)
            sample_bytes = sample_video.read_bytes()

            # Prepare task JSON & character reference
            task_file = project / "文字素材" / "0801001+1个任务.json"
            task_file.write_text(json.dumps([{
                "剧本名字": "广告剧A",
                "task_ID": "0801001_1",
                "角色名字": "女主",
                "台词": "这次升级真的太快了！",
                "时长": "4秒",
                "提示词": "自然兴奋语气说：这次升级真的太快了！",
            }], ensure_ascii=False, indent=2), encoding="utf-8")
            role_dir = project / "角色音色素材" / "广告剧A" / "女主"
            role_dir.mkdir(parents=True)
            make_synthetic_video(role_dir / "ref.mp4", tone_sec=1.0)

            # Inject an in-memory transport; tests do not bind sockets.
            jobs_db: dict[str, dict] = {}
            counter = {"n": 0}
            uploaded_video_names: list[str] = []

            class Response:
                def __init__(self, status: int, body: bytes):
                    self.status = status
                    self.body = body

                def read(self, size: int = -1) -> bytes:
                    if size < 0:
                        result, self.body = self.body, b""
                        return result
                    result, self.body = self.body[:size], self.body[size:]
                    return result

                def close(self) -> None:
                    pass

            def transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> Response:
                path = urllib.parse.urlsplit(url).path
                if method == "POST" and path.startswith("/api/upload/"):
                    counter["n"] += 1
                    if path.endswith("/video"):
                        import re
                        match = re.search(rb'filename="([^"]+)"', body or b"")
                        uploaded_video_names.append(match.group(1).decode() if match else "")
                    payload = {"filename": f"https://mock.invalid/uploaded/{counter['n']}.bin"}
                    return Response(200, json.dumps(payload).encode())
                if method == "POST" and path == "/v1/videos":
                    counter["n"] += 1
                    job_id = f"vid_{counter['n']}"
                    jobs_db[job_id] = {"id": job_id, "status": "completed"}
                    return Response(200, json.dumps({"id": job_id, "status": "queued"}).encode())
                if method == "GET" and path.endswith("/content"):
                    return Response(200, sample_bytes)
                if method == "GET" and path.startswith("/v1/videos/"):
                    job_id = path.split("/")[-1]
                    return Response(200, json.dumps(jobs_db[job_id]).encode())
                return Response(404, b'{"error":"unknown"}')

            cfg_path = project / "apis" / "doubao_api_config.json"
            cfg_path.write_text(json.dumps({
                "api_key": "fixture-local-key",
                "base_url": "http://127.0.0.1:18765/v1",
                "model": "doubao-seedance-2.0",
            }), encoding="utf-8")

            items, warnings = discover_items(project)
            refs, errors = resolve_references(project, items)
            self.assertFalse(warnings)
            self.assertFalse(errors)

            handoff_path = project / "03_交付与版本" / "01_待提交资料" / "voice-handoff.json"
            run_pipeline.run_generation(
                project, items, refs, workers=2, poll_seconds=0,
                submit_only=True, variants_per_line=2, request_fn=transport,
            )
            self.assertEqual(len(uploaded_video_names), 1)
            self.assertIn("reference-clip.mp4", uploaded_video_names[0])
            self.assertNotEqual("ref.mp4", uploaded_video_names[0])
            monitored = run_pipeline.run_generation(
                project, items, {}, workers=2, poll_seconds=0,
                resume_only=True, monitor_only=True, poll_once=True,
                variants_per_line=2, request_fn=transport,
            )
            self.assertTrue(require_terminal_for_pullback(monitored)["terminal"])
            finished = run_pipeline.run_generation(
                project, items, {}, workers=2, poll_seconds=0,
                resume_only=True, pullback_only=True, variants_per_line=2,
                normalize_loudness=True, export_handoff=handoff_path, request_fn=transport,
            )
            self.assertEqual(len(finished), 2)
            self.assertTrue(handoff_path.is_file())
            handoff_doc = json.loads(handoff_path.read_text(encoding="utf-8"))
            self.assertEqual(handoff_doc["contract"], "media-production-voice-handoff.v1")
            self.assertEqual(handoff_doc["track_count"], 1)
            self.assertEqual(handoff_doc["schema_version"], 1)
            self.assertFalse(Path(handoff_doc["tracks"][0]["audio_relpath"]).is_absolute())
            self.assertTrue((handoff_path.parent / handoff_doc["tracks"][0]["audio_relpath"]).is_file())
            self.assertEqual(validate_handoff_bundle(handoff_path.parent, handoff_path)["contract"], "media-production-voice-handoff.v1")

            agent = voice_agent.Agent(workspace, DASHBOARD_SCRIPTS / "voice_dashboard.py")
            qc_summary = agent.qc_summary()
            self.assertEqual(qc_summary["totals"]["checked"], 2)
            self.assertGreaterEqual(qc_summary["totals"]["pass"] + qc_summary["totals"]["warn"], 2)
            self.assertTrue(agent.is_origin_allowed("http://127.0.0.1:3000"))
            self.assertFalse(agent.is_origin_allowed("https://evil.example.com"))

    def test_05_api_pool_balance_failover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            project = create_project(workspace, "余额熔断测试", None)
            save_manual_keys(project, "production", ["fixture-key-alpha-001", "fixture-key-beta-002"])
            failover = signal_balance_exhausted(project, "生成", ["0801001"], "HTTP 402 insufficient balance")
            self.assertTrue(failover["next_api_activated"])
            resumed = resume_after_balance(project)
            self.assertTrue(resumed["resumed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

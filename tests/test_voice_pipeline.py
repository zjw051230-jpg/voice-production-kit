from __future__ import annotations

import io
import json
import struct
import sys
import tempfile
import urllib.error
import urllib.parse
import wave
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
API_SCRIPTS = ROOT / "package" / "skills" / "seedance-voice-video-batch" / "scripts"
WORKFLOW_SCRIPTS = ROOT / "package" / "skills" / "manage-voice-production" / "scripts"
DASHBOARD_SCRIPTS = ROOT / "package" / "skills" / "voice-production-dashboard" / "scripts"
sys.path[:0] = [str(API_SCRIPTS), str(WORKFLOW_SCRIPTS), str(DASHBOARD_SCRIPTS)]

from create_voice_project import create_project
from manage_api_pool import (
    ENVIRONMENT_HOSTS,
    BalanceExhaustedError,
    environment_from_url,
    normalize_base_url,
    resume_after_balance,
    save_manual_keys,
    signal_balance_exhausted,
)
from pipeline_core.audio_qc import inspect_wav_pcm, run_ffmpeg, semantic_trim_to_mp3
from pipeline_core.schema import (
    Item,
    Reference,
    normalize_api_base_url,
    reference_key,
    safe_name,
    validate_transport_url,
)
from pipeline_core.seedance_client import HTTPStatusError, json_request
from pipeline_core.state_store import (
    build_handoff_manifest,
    save_states,
    state_path,
    terminal_summary,
)
from workflow_state import replay_submit_journal
import run_pipeline
import voice_dashboard


class MemoryResponse:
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


def make_fixture_video(destination: Path, lead: float = 0.55, tone: float = 1.15, tail: float = 0.55) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    total = lead + tone + tail
    run_ffmpeg([
        "-f", "lavfi", "-i", f"color=c=black:s=160x284:d={total:.2f}",
        "-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={lead:.2f}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={tone:.2f}",
        "-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={tail:.2f}",
        "-filter_complex", "[1:a][2:a][3:a]concat=n=3:v=0:a=1[aout]",
        "-map", "0:v", "-map", "[aout]", "-shortest", "-c:v", "mpeg4", "-c:a", "aac",
        str(destination),
    ])
    return destination


def make_fixture_wav(destination: Path, *, clipped: bool = False, silent: bool = False) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(destination), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        if silent:
            samples = [0] * 32000
        elif clipped:
            samples = [32767] * 32000
        else:
            import math
            samples = [int(12000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(32000)]
        stream.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return destination


def fixture_project(root: Path, task_count: int = 1) -> tuple[Path, list[Item], dict[str, Reference], Path]:
    project = root / "project"
    for folder in ("文字素材", "角色音色素材", "已生成视频", "已转mp3", "apis"):
        (project / folder).mkdir(parents=True, exist_ok=True)
    task_name = f"fixture+{task_count}个任务"
    role_dir = project / "角色音色素材" / "Story" / "Role"
    role_dir.mkdir(parents=True, exist_ok=True)
    video = make_fixture_video(role_dir / "source-reference.mp4")
    audio = make_fixture_wav(role_dir / "voice-reference.wav")
    items = [
        Item(
            task_name, f"{task_name}.json", f"{index:03d}", "Story", f"fixture_{index}",
            "Role", f"目标台词 {index}。", "4", "自然表达目标台词",
        )
        for index in range(1, task_count + 1)
    ]
    refs = {
        reference_key("Story", "Role"): Reference("Story", "Role", role_dir, (video,), (audio,))
    }
    config_path = project / "apis" / "doubao_api_config.json"
    write_config(config_path)
    return project, items, refs, config_path


def write_config(
    path: Path,
    *,
    api_key: str = "fixture-api-key",
    base_url: str = f"https://{ENVIRONMENT_HOSTS['production']}/v1",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "api_key": api_key,
        "base_url": base_url,
        "model": "doubao-seedance-fixture",
    }), encoding="utf-8")


def state_key(item: Item, variant: int) -> str:
    return f"{item.key}/v{variant:02d}"


def base_state(item: Item, variant: int, output: Path, base_url: str) -> dict[str, Any]:
    return {
        "task_name": item.task_name,
        "source_task_name": item.task_name,
        "source": item.source,
        "item_id": item.item_id,
        "script_name": item.script_name,
        "input_task_id": item.input_task_id,
        "role": item.role,
        "line": item.line,
        "seconds": item.seconds,
        "variant": variant,
        "status": "processing",
        "remote_status": "processing",
        "artifact_status": "not_downloaded",
        "qc_verdict": None,
        "api_id": "",
        "route_base_url": base_url,
        "output": str(output),
    }


class VoicePipelineTests(unittest.TestCase):
    def test_strict_https_loopback_and_pool_host_validation(self) -> None:
        production = f"https://{ENVIRONMENT_HOSTS['production']}/v1"
        test_url = f"https://{ENVIRONMENT_HOSTS['test']}/v1"
        self.assertEqual(environment_from_url(production), "production")
        self.assertEqual(environment_from_url(test_url), "test")
        self.assertIsNone(environment_from_url("https://test-unknown.invalid/v1"))
        self.assertIsNone(environment_from_url("http://127.0.0.1:8123/v1"))
        self.assertEqual(environment_from_url("http://127.0.0.1:8123/v1", allow_loopback_fixture=True), "test")
        self.assertEqual(normalize_base_url(production, "production"), production)
        self.assertEqual(
            normalize_base_url("http://127.0.0.1:8123/v1", "test", allow_loopback_fixture=True),
            "http://127.0.0.1:8123/v1",
        )
        self.assertEqual(normalize_api_base_url("http://[::1]:8123/v1"), "http://[::1]:8123/v1")
        self.assertEqual(validate_transport_url("http://localhost:8123/upload").hostname, "localhost")
        with self.assertRaises(ValueError):
            normalize_base_url("https://unconfigured.invalid/v1", "production")
        with self.assertRaises(ValueError):
            normalize_base_url("http://unconfigured.invalid/v1", "production", allow_loopback_fixture=True)
        with self.assertRaises(ValueError):
            validate_transport_url("http://external.invalid/v1")

    def test_transport_errors_redact_bearer_api_keys_and_signed_queries(self) -> None:
        api_key = "fixture-transport-key"
        url = (
            f"https://{ENVIRONMENT_HOSTS['production']}/v1/videos?Signature=url-signature"
            "&token=url-token&X-Amz-Credential=url-credential"
        )
        body = (
            "Bearer fixture-transport-key api_key=fixture-transport-key "
            "https://cdn.invalid/audio?Signature=body-signature&token=body-token&X-Amz-Signature=body-amz"
        ).encode()

        def fail_transport(method: str, target: str, headers: dict, data: bytes | None, timeout: float) -> Any:
            raise urllib.error.HTTPError(target, 403, "forbidden", {}, io.BytesIO(body))

        with self.assertRaises(HTTPStatusError) as caught:
            json_request("POST", url, api_key, {"model": "fixture"}, request_fn=fail_transport)
        message = str(caught.exception)
        for secret in (api_key, "url-signature", "url-token", "url-credential", "body-signature", "body-token", "body-amz"):
            self.assertNotIn(secret, message)
        self.assertIn("<REDACTED>", message)

    def test_reference_upload_sends_only_derived_compact_video_clip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, _, refs, config_path = fixture_project(root)
            uploaded: list[tuple[str, str]] = []

            def transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> MemoryResponse:
                if method == "POST":
                    filename = b""
                    if body:
                        import re
                        match = re.search(rb'filename="([^"]+)"', body)
                        filename = match.group(1) if match else b""
                    uploaded.append((urllib.parse.urlsplit(url).path, filename.decode()))
                    return MemoryResponse(200, json.dumps({"filename": f"https://cdn.invalid/{len(uploaded)}"}).encode())
                return MemoryResponse(404, b"{}")

            run_pipeline.upload_all_references(project, refs, json.loads(config_path.read_text()), 1, request_fn=transport)
            video_uploads = [name for path, name in uploaded if path.endswith("/video")]
            self.assertEqual(len(video_uploads), 1)
            self.assertIn("reference-clip.mp4", video_uploads[0])
            self.assertNotEqual("source-reference.mp4", video_uploads[0])

    def test_lost_paid_post_response_is_reconciliation_blocked_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, items, refs, _ = fixture_project(Path(tmp))
            post_calls = 0

            def transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> MemoryResponse:
                nonlocal post_calls
                path = urllib.parse.urlsplit(url).path
                if method == "POST" and path.startswith("/api/upload/"):
                    return MemoryResponse(200, b'{"filename":"https://cdn.invalid/reference"}')
                if method == "POST" and path == "/v1/videos":
                    post_calls += 1
                    raise TimeoutError("response lost after submit")
                return MemoryResponse(404, b"{}")

            first = run_pipeline.run_generation(
                project, items, refs, workers=1, poll_seconds=0, submit_only=True,
                variants_per_line=1, request_fn=transport,
            )
            key = state_key(items[0], 1)
            self.assertEqual(first[key]["attempt_status"], "needs_reconciliation")
            self.assertFalse(first[key].get("api_id"))
            journal = replay_submit_journal(project)
            self.assertEqual(len(journal["needs_reconciliation"]), 1)
            self.assertEqual(journal["needs_reconciliation"][0]["details"]["request_digest"], first[key]["request_digest"])

            second = run_pipeline.run_generation(
                project, items, refs, workers=1, poll_seconds=0, submit_only=True,
                variants_per_line=1, request_fn=transport,
            )
            self.assertEqual(second[key]["attempt_status"], "needs_reconciliation")
            self.assertEqual(post_calls, 1, "paid POST must not retry or duplicate after an ambiguous response")

    def test_402_failover_submits_only_work_without_remote_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, items, refs, config_path = fixture_project(Path(tmp), task_count=1)
            base_url = f"https://{ENVIRONMENT_HOSTS['production']}/v1"
            save_manual_keys(project, "production", ["fixture-key-alpha-001", "fixture-key-beta-002"])
            output = project / "已生成视频" / items[0].task_name / "existing.mp4"
            existing = base_state(items[0], 1, output, base_url)
            existing.update(api_id="remote-already-submitted", remote_status="processing")
            save_states(project, {state_key(items[0], 1): existing})
            paid_calls: list[tuple[str, str]] = []
            jobs_db: dict[str, dict[str, str]] = {}
            failed_first = False

            def transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> MemoryResponse:
                nonlocal failed_first
                path = urllib.parse.urlsplit(url).path
                key = headers.get("Authorization", "").removeprefix("Bearer ")
                if method == "POST" and path.startswith("/api/upload/"):
                    return MemoryResponse(200, b'{"filename":"https://cdn.invalid/reference"}')
                if method == "POST" and path == "/v1/videos":
                    paid_calls.append((key, path))
                    if key.endswith("alpha-001") and not failed_first:
                        failed_first = True
                        return MemoryResponse(402, b'{"error":"insufficient balance"}')
                    job_id = f"accepted-{len(jobs_db) + 1}"
                    jobs_db[job_id] = {"id": job_id, "status": "queued"}
                    return MemoryResponse(200, json.dumps(jobs_db[job_id]).encode())
                return MemoryResponse(404, b"{}")

            with self.assertRaises(BalanceExhaustedError):
                run_pipeline.run_generation(
                    project, items, refs, workers=1, poll_seconds=0, submit_only=True,
                    variants_per_line=3, request_fn=transport,
                )
            failover = signal_balance_exhausted(project, "生成", [items[0].input_task_id], "HTTP 402 insufficient balance")
            self.assertTrue(failover["next_api_activated"])
            resume_after_balance(project)
            self.assertEqual(json.loads(config_path.read_text())["api_key"], "fixture-key-beta-002")

            finished = run_pipeline.run_generation(
                project, items, refs, workers=1, poll_seconds=0, submit_only=True,
                variants_per_line=3, request_fn=transport,
            )
            self.assertEqual(finished[state_key(items[0], 1)]["api_id"], "remote-already-submitted")
            self.assertEqual(len(paid_calls), 3)
            self.assertEqual(paid_calls[0][0], "fixture-key-alpha-001")
            self.assertEqual([call[0] for call in paid_calls[1:]], ["fixture-key-beta-002"] * 2)
            self.assertTrue(finished[state_key(items[0], 2)].get("api_id"))
            self.assertTrue(finished[state_key(items[0], 3)].get("api_id"))

    def test_resume_refuses_remote_ids_on_changed_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, items, refs, config_path = fixture_project(Path(tmp))
            post_calls = 0
            get_calls = 0

            def transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> MemoryResponse:
                nonlocal post_calls, get_calls
                path = urllib.parse.urlsplit(url).path
                if method == "POST" and path.startswith("/api/upload/"):
                    return MemoryResponse(200, b'{"filename":"https://cdn.invalid/reference"}')
                if method == "POST" and path == "/v1/videos":
                    post_calls += 1
                    return MemoryResponse(200, b'{"id":"saved-remote-id","status":"queued"}')
                if method == "GET":
                    get_calls += 1
                return MemoryResponse(200, b'{"id":"saved-remote-id","status":"completed"}')

            run_pipeline.run_generation(
                project, items, refs, workers=1, poll_seconds=0, submit_only=True,
                variants_per_line=1, request_fn=transport,
            )
            write_config(config_path, base_url=f"https://{ENVIRONMENT_HOSTS['test']}/v1")
            with self.assertRaisesRegex(ValueError, "active endpoint"):
                run_pipeline.run_generation(
                    project, items, {}, workers=1, poll_seconds=0, resume_only=True,
                    monitor_only=True, poll_once=True, variants_per_line=1, request_fn=transport,
                )
            self.assertEqual(post_calls, 1)
            self.assertEqual(get_calls, 0)

    def test_interrupted_pullback_reuses_existing_downloaded_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, items, refs, _ = fixture_project(root)
            remote_video = make_fixture_video(root / "remote-result.mp4")
            content_calls = 0
            jobs_db: dict[str, dict[str, str]] = {}

            def transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> MemoryResponse:
                nonlocal content_calls
                path = urllib.parse.urlsplit(url).path
                if method == "POST" and path.startswith("/api/upload/"):
                    return MemoryResponse(200, b'{"filename":"https://cdn.invalid/reference"}')
                if method == "POST" and path == "/v1/videos":
                    jobs_db["remote-1"] = {"id": "remote-1", "status": "completed"}
                    return MemoryResponse(200, b'{"id":"remote-1","status":"completed"}')
                if method == "GET" and path.endswith("/content"):
                    content_calls += 1
                    return MemoryResponse(200, remote_video.read_bytes())
                return MemoryResponse(200, json.dumps(jobs_db.get("remote-1", {"status": "completed"})).encode())

            submitted = run_pipeline.run_generation(
                project, items, refs, workers=1, poll_seconds=0, submit_only=True,
                variants_per_line=1, request_fn=transport,
            )
            key = state_key(items[0], 1)
            output = Path(submitted[key]["output"])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(remote_video.read_bytes())
            submitted[key]["remote_status"] = "completed"
            save_states(project, submitted)

            pulled = run_pipeline.run_generation(
                project, items, {}, workers=1, poll_seconds=0, resume_only=True,
                pullback_only=True, variants_per_line=1, direct_mp3=True,
                request_fn=transport,
            )
            self.assertEqual(content_calls, 0)
            self.assertEqual(pulled[key]["artifact_status"], "downloaded")
            self.assertTrue(Path(pulled[key]["mp3"]).is_file())

    def test_pcm_silence_clipping_vad_trim_and_uncertain_asr_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            silence = inspect_wav_pcm(make_fixture_wav(root / "silence.wav", silent=True))
            clipped = inspect_wav_pcm(make_fixture_wav(root / "clipped.wav", clipped=True))
            self.assertEqual(silence["verdict"], "fail")
            self.assertIn("silent_or_inaudible", silence["issues"])
            self.assertIn("audio_clipping", clipped["issues"])

            source = make_fixture_video(root / "padded.mp4")
            vad_result = semantic_trim_to_mp3(
                source, root / "vad.mp3", "目标台词需要准确识别。", expected_seconds=1.2, backend="vad",
            )
            self.assertEqual(vad_result["method"], "vad_energy_trim")
            self.assertLess(vad_result["output_qc"]["duration_sec"], vad_result["source_duration"])

            calls: list[str] = []

            def uncertain_recognizer(wav_path: Path, target: str = "") -> list[dict[str, Any]]:
                calls.append(target)
                return [{"text": "随便说说别的", "start": 0.7, "end": 1.3, "confidence": 0.05}]

            asr_result = semantic_trim_to_mp3(
                source, root / "asr-uncertain.mp3", "目标台词需要准确识别。",
                expected_seconds=1.2, backend="windows_asr", recognizer=uncertain_recognizer,
            )
            self.assertTrue(calls)
            self.assertEqual(asr_result["method"], "vad_energy_trim")
            self.assertTrue(asr_result["recognition_note"])

    def test_terminal_summary_and_legacy_dashboard_expose_only_approved_mp3s(self) -> None:
        summary = terminal_summary([
            {"remote_status": "completed", "artifact_status": "postprocess_failed"},
            {"remote_status": "completed", "artifact_status": "not_downloaded"},
        ])
        self.assertEqual(summary["postprocess_failed"], 1)
        self.assertEqual(summary["missing_mp3"], 1)
        self.assertEqual(summary["downloaded"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            project = create_project(workspace, "Dashboard QC", None)
            task_name = "dashboard+3个任务"
            task_data = []
            for index, verdict in enumerate(("pass", "fail", "pass"), 1):
                task_data.append({
                    "剧本名字": "Story", "task_ID": f"dashboard_{index}", "角色名字": "Role",
                    "台词": f"line {index}", "时长": "4秒", "提示词": "fixture",
                })
            (project / "文字素材" / f"{task_name}.json").write_text(json.dumps(task_data), encoding="utf-8")
            jobs: dict[str, dict[str, Any]] = {}
            for index, verdict in enumerate(("pass", "fail", "pass"), 1):
                video = project / "已生成视频" / task_name / f"video-{index}.mp4"
                mp3 = project / "已转mp3" / task_name / f"audio-{index}.mp3"
                video.parent.mkdir(parents=True, exist_ok=True)
                video.write_bytes(b"video")
                if index != 3:
                    mp3.parent.mkdir(parents=True, exist_ok=True)
                    mp3.write_bytes(b"mp3")
                item = Item(task_name, f"{task_name}.json", f"{index:03d}", "Story", f"dashboard_{index}",
                            "Role", f"line {index}", "4", "fixture")
                jobs[f"{item.input_task_id}/v01"] = {
                    "task_name": task_name,
                    "input_task_id": item.input_task_id,
                    "script_name": "Story",
                    "role": "Role",
                    "line": item.line,
                    "variant": 1,
                    "status": "completed",
                    "remote_status": "completed",
                    "artifact_status": "downloaded",
                    "qc_verdict": verdict,
                    "semantic_trim": {"output_qc": {"verdict": verdict, "score": 95 if verdict == "pass" else 10}},
                    "output": str(video),
                    "mp3": str(mp3),
                }
            save_states(project, jobs)
            saved_jobs = json.loads(state_path(project, task_name).read_text(encoding="utf-8"))["jobs"]
            self.assertEqual(saved_jobs["dashboard_1/v01"]["status"], "downloaded")
            self.assertEqual(saved_jobs["dashboard_2/v01"]["status"], "qc_failed")
            self.assertNotEqual(saved_jobs["dashboard_3/v01"]["status"], "downloaded")

            rows = {row["task_id"]: row for row in voice_dashboard.scan_workspace(workspace)}
            self.assertTrue(rows["dashboard_1"]["complete"])
            self.assertEqual(rows["dashboard_1"]["downloaded"], 1)
            self.assertFalse(rows["dashboard_2"]["complete"])
            self.assertEqual(rows["dashboard_2"]["downloaded"], 0)
            self.assertFalse(rows["dashboard_3"]["complete"])
            self.assertEqual(rows["dashboard_3"]["downloaded"], 0)
            selected, files = voice_dashboard.resolve_completed(workspace, "Dashboard QC::dashboard_1")
            self.assertTrue(selected["complete"])
            self.assertEqual(len(files), 2)
            with self.assertRaises(ValueError):
                voice_dashboard.resolve_completed(workspace, "Dashboard QC::dashboard_2")
            manifest = build_handoff_manifest("Dashboard QC", jobs)
            self.assertEqual(manifest["track_count"], 1)
            self.assertEqual(manifest["tracks"][0]["task_id"], "dashboard_1")


if __name__ == "__main__":
    unittest.main(verbosity=2)

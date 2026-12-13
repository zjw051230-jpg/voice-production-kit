#!/usr/bin/env python3
"""Batch Seedance voice production pipeline CLI.

Stages:
  1. 台本理解 (schema.py)         — strict 6-field task JSON & dialogue whitelist validation
  2. 配音生成 (seedance_client.py) — resumable submit/monitor/pullback with balance circuit breaker
  3. 音频检查 (audio_qc.py)       — PCM loudness/clipping/VAD inspection & variant ranking
  4. 自动裁剪与输出 (audio_qc.py)  — semantic/VAD trim, loudness norm, MP3 & cross-kit handoff JSON
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from manage_api_pool import (
    BalanceExhaustedError,
    ensure_not_paused,
    is_balance_error,
    pool_paths,
    read_json as read_pool_json,
    sanitize_error,
    signal_balance_exhausted,
)
from pipeline_core.audio_qc import (
    align_target_speech,
    extract_mp3,
    extract_reference_audio,
    ffmpeg_exe,
    inspect_media_audio,
    rank_variants,
    recognize_wav,
    run_ffmpeg,
    semantic_trim_to_mp3,
    spoken_text,
)
from pipeline_core.schema import (
    AUDIO_EXTS,
    INVALID_FOLDER_NAME,
    REQUIRED_KEYS,
    TASK_FILE_RE,
    VIDEO_EXTS,
    Item,
    Reference,
    discover_items,
    duration_text,
    enforce_dialogue_whitelist,
    output_name,
    override_reference_audio,
    parse_voice_task_json,
    read_json,
    reference_key,
    resolve_project_dir,
    resolve_references,
    safe_name,
    selected_files,
    normalize_api_base_url,
)
from pipeline_core.seedance_client import HTTPStatusError, RequestFn, download, json_request, multipart_upload
from pipeline_core.handoff import export_voice_handoff_bundle
from pipeline_core.state_store import (
    REMOTE_FAILURE_STATUSES,
    REMOTE_SUCCESS_STATUSES,
    STATE_LOCK,
    append_failure,
    load_states,
    print_terminal_summary,
    require_terminal_for_pullback,
    save_states,
    state_path,
    terminal_summary,
)

_WORKFLOW_SCRIPTS = Path(__file__).resolve().parents[2] / "manage-voice-production" / "scripts"
if str(_WORKFLOW_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_WORKFLOW_SCRIPTS))
from workflow_state import record_submit_intent, record_submit_outcome, replay_submit_journal

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")


def upload_all_references(
    root: Path,
    refs: dict[str, Reference],
    config: dict[str, Any],
    workers: int,
    request_fn: RequestFn | None = None,
) -> dict[str, dict[str, list[str]]]:
    api_key = config["api_key"]
    parsed_base = urllib.parse.urlsplit(normalize_api_base_url(str(config["base_url"])))
    host = urllib.parse.urlunsplit((parsed_base.scheme, parsed_base.netloc, "", "", "")).rstrip("/")
    temp_dir = resolve_project_dir(root, "已生成视频", create=True) / ".reference-audio-cache"

    def one(key: str, ref: Reference) -> tuple[str, dict[str, list[str]]]:
        audios = list(ref.audios)
        if not audios:
            for index, video in enumerate(ref.videos, 1):
                destination = temp_dir / safe_name(ref.script_name) / f"{safe_name(ref.role)}_{index:02d}.wav"
                audios.append(extract_reference_audio(video, destination))
        video_urls = []
        for index, video in enumerate(ref.videos, 1):
            try:
                clip = temp_dir / safe_name(ref.script_name) / f"{safe_name(ref.role)}_{index:02d}_reference-clip.mp4"
                clip.parent.mkdir(parents=True, exist_ok=True)
                if not clip.is_file():
                    run_ffmpeg(["-i", str(video), "-t", "10", "-c", "copy", str(clip)])
                video_urls.append(
                    multipart_upload(
                        host + "/api/upload/video", api_key, clip, {"convert": "false"},
                        request_fn=request_fn,
                    )["filename"]
                )
            except Exception as exc:
                raise RuntimeError(f"上传视频失败 {video}: {exc}") from exc
        audio_urls = []
        for audio in audios:
            try:
                audio_urls.append(
                    multipart_upload(
                        host + "/api/upload/audio",
                        api_key,
                        audio,
                        {"convert": "false", "compress": "false"},
                        request_fn=request_fn,
                    )["filename"]
                )
            except Exception as exc:
                raise RuntimeError(f"上传音频失败 {audio}: {exc}") from exc
        return key, {"videos": video_urls, "audios": audio_urls}

    uploaded: dict[str, dict[str, list[str]]] = {}
    # Upload role bundles serially to avoid upstream temporary-file races.
    with cf.ThreadPoolExecutor(max_workers=1) as pool:
        for key, value in pool.map(lambda pair: one(*pair), refs.items()):
            uploaded[key] = value
    return uploaded


def _config_route(config: dict[str, Any], root: Path, base_url: str) -> tuple[str, str]:
    index = read_pool_json(pool_paths(root)["index"], {}) or {}
    active_id = str(index.get("active_id") or "")
    active = next((item for item in index.get("configs", []) if item.get("id") == active_id), {})
    key_fingerprint = hashlib.sha256(str(config.get("api_key") or "").encode("utf-8")).hexdigest()[:12]
    active_matches = bool(active.get("fingerprint") and active.get("fingerprint") == key_fingerprint)
    route_alias = str(
        config.get("route_alias")
        or (active_id if active_matches else "")
        or config.get("environment")
        or "configured"
    )
    identity = str(active.get("fingerprint")) if active_matches else key_fingerprint
    material = "\0".join((base_url, str(config.get("model") or ""), identity))
    return route_alias, hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _handoff_bundle_location(destination: Path) -> tuple[Path, Path]:
    if destination.suffix.lower() == ".json":
        return destination.parent, destination
    return destination, destination / "voice-handoff.v1.json"


def _handoff_project_id(root: Path) -> str:
    """Return a stable opaque project ID without putting host paths in a manifest."""
    identity = root.resolve().as_posix()
    return "proj_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def _recover_submit_journal(
    jobs: dict[str, dict[str, Any]],
    journal: dict[str, Any],
) -> set[str]:
    """Apply durable submit outcomes and mark ambiguous paid attempts for reconciliation."""
    intents = {
        str(event.get("intent_id")): event
        for event in journal.get("intents", [])
        if event.get("intent_id")
    }
    relevant_unresolved: set[str] = set()
    for intent in journal.get("needs_reconciliation", []):
        details = intent.get("details") if isinstance(intent.get("details"), dict) else {}
        key = str(details.get("job_key") or "")
        if key not in jobs:
            continue
        job = jobs[key]
        job["attempt_id"] = intent.get("intent_id")
        job["attempt_status"] = "needs_reconciliation"
        job["route_alias"] = details.get("route_alias")
        job["route_base_url"] = details.get("route_base_url")
        job["config_fingerprint"] = details.get("config_fingerprint")
        job["request_digest"] = details.get("request_digest")
        job["error"] = "Paid submit response was lost; reconcile this attempt before resubmitting."
        relevant_unresolved.add(key)
    for outcome in journal.get("outcomes", []):
        intent = intents.get(str(outcome.get("intent_id")), {})
        intent_details = intent.get("details") if isinstance(intent.get("details"), dict) else {}
        outcome_details = outcome.get("details") if isinstance(outcome.get("details"), dict) else {}
        details = {**intent_details, **outcome_details}
        key = str(details.get("job_key") or "")
        if key not in jobs:
            continue
        job = jobs[key]
        if outcome.get("outcome") == "submitted" and not job.get("api_id"):
            job["api_id"] = details.get("api_id")
            job["remote_status"] = details.get("remote_status") or "queued"
            job["attempt_id"] = outcome.get("intent_id")
            job["attempt_status"] = "submitted"
            job["route_alias"] = details.get("route_alias")
            job["route_base_url"] = details.get("route_base_url")
            job["config_fingerprint"] = details.get("config_fingerprint")
        elif str(outcome.get("outcome") or "").startswith("rejected"):
            job["attempt_id"] = outcome.get("intent_id")
            job["attempt_status"] = str(outcome.get("outcome"))
        elif outcome.get("outcome") in {"not_submitted", "not_submitted_after_reconciliation"}:
            job["attempt_id"] = outcome.get("intent_id")
            job["attempt_status"] = "reconciled_not_submitted"
    return relevant_unresolved


def run_generation(
    root: Path,
    items: list[Item],
    refs: dict[str, Reference],
    workers: int,
    poll_seconds: int,
    force_regenerate: bool = False,
    output_folder: str | None = None,
    resume_only: bool = False,
    submit_only: bool = False,
    direct_mp3: bool = False,
    poll_once: bool = False,
    monitor_only: bool = False,
    pullback_only: bool = False,
    only_variants: set[tuple[str, int]] | None = None,
    variants_per_line: int = 4,
    config_file: str | None = None,
    normalize_loudness: bool = False,
    export_handoff: Path | None = None,
    request_fn: RequestFn | None = None,
    max_poll_rounds: int = 120,
    include_captions: bool = False,
) -> dict[str, dict[str, Any]]:
    apis_dir = resolve_project_dir(root, "apis")
    config_candidates = [
        Path(config_file) if config_file else apis_dir / "doubao_api_config.json",
        *([] if config_file else [root / "doubao_api_config.json"]),
    ]
    config_path = next((path for path in config_candidates if path.exists()), None)
    if config_path is None:
        raise ValueError("缺少配置文件：" + " 或 ".join(str(path) for path in config_candidates))
    config = read_json(config_path)
    for field in ("api_key", "base_url", "model"):
        if not config.get(field):
            raise ValueError(f"配置缺少字段：{field}")
    base_url = normalize_api_base_url(str(config["base_url"]))
    if max_poll_rounds < 1:
        raise ValueError("max_poll_rounds must be at least 1")
    if not monitor_only:
        ffmpeg_exe()
    api_key = config["api_key"]
    route_alias, config_fingerprint = _config_route(config, root, base_url)

    video_root = resolve_project_dir(root, "已生成视频", create=True)
    mp3_root = resolve_project_dir(root, "已转mp3", create=True)
    destination_tasks = {output_folder} if output_folder else {item.task_name for item in items}
    state_sources = set(destination_tasks) if output_folder else (set(destination_tasks) | {items[0].task_name})
    states = load_states(root, state_sources)
    journal = replay_submit_journal(root)
    unresolved_keys = {
        str((event.get("details") or {}).get("job_key") or "")
        for event in journal.get("needs_reconciliation", [])
        if isinstance(event.get("details"), dict)
    }
    jobs: dict[str, dict[str, Any]] = {}
    for item in items:
        destination_task = output_folder or item.task_name
        for variant in range(1, variants_per_line + 1):
            if only_variants and (item.input_task_id, variant) not in only_variants:
                continue
            key = f"{item.key}/v{variant:02d}"
            if force_regenerate and key in unresolved_keys:
                raise RuntimeError(f"Cannot force-regenerate unresolved paid attempt: {key}")
            output = video_root / destination_task / output_name(item, variant)
            default_job = {
                "task_name": destination_task,
                "source_task_name": item.task_name,
                "source": item.source,
                "item_id": item.item_id,
                "script_name": item.script_name,
                "input_task_id": item.input_task_id,
                "role": item.role,
                "line": item.line,
                "seconds": item.seconds,
                "variant": variant,
                "status": "new",
                "remote_status": "new",
                "artifact_status": "not_downloaded",
                "qc_verdict": None,
                "delivery_status": "not_approved",
                "approved_for_delivery": False,
                "api_id": "",
                "output": str(output),
            }
            job = states.get(key, default_job)
            previous_status = str(job.get("status") or "new").lower()
            if not job.get("remote_status"):
                job["remote_status"] = (
                    "completed" if previous_status in {"downloaded", "postprocess_failed", "qc_failed", "download_blocked"}
                    else previous_status
                )
            if not job.get("artifact_status"):
                job["artifact_status"] = (
                    "downloaded" if previous_status in {"downloaded", "qc_failed"}
                    else "postprocess_failed" if previous_status == "postprocess_failed"
                    else "not_downloaded"
                )
            if not job.get("qc_verdict"):
                trim = job.get("semantic_trim")
                if isinstance(trim, dict):
                    qc = trim.get("output_qc") or trim.get("source_qc") or {}
                    job["qc_verdict"] = qc.get("verdict") if isinstance(qc, dict) else None
            if force_regenerate and (not job.get("force_pending") or str(job.get("remote_status")).lower() == "failed"):
                job = dict(default_job)
                job["force_pending"] = True
            job["script_name"] = item.script_name
            job["input_task_id"] = item.input_task_id
            job["task_name"] = destination_task
            job["source_task_name"] = item.task_name
            job["output"] = str(output)
            job["original_prompt"] = item.prompt
            prompt = enforce_dialogue_whitelist(item.prompt, item.line)
            if force_regenerate:
                prompt += (
                    "\n【返工稳定性要求】只输出清晰的单人近距离人声与目标台词；"
                    "不生成复杂画面、多人互动、动作或额外叙事。"
                )
            job["prompt"] = prompt
            jobs[key] = job
    recovered_unresolved = _recover_submit_journal(jobs, journal)
    states.update(jobs)
    save_states(root, states)

    route_mismatches = []
    for key, job in jobs.items():
        if not job.get("api_id"):
            continue
        recorded_route = job.get("route_base_url")
        if not recorded_route:
            route_mismatches.append((key, "unknown route"))
            continue
        if normalize_api_base_url(str(recorded_route)) != base_url:
            route_mismatches.append((key, str(recorded_route)))
    if route_mismatches and not submit_only:
        key, recorded_route = route_mismatches[0]
        raise ValueError(
            f"Saved remote task {key} belongs to {recorded_route}; active endpoint is {base_url}. "
            "Restore the original endpoint before monitoring or pullback."
        )

    should_upload = (
        not (resume_only or monitor_only or pullback_only)
        and any(
            not job.get("api_id")
            and key not in recovered_unresolved
            and not Path(str(job.get("output") or "")).is_file()
            for key, job in jobs.items()
        )
    )
    uploaded = upload_all_references(root, refs, config, workers, request_fn=request_fn) if should_upload else {}

    if resume_only or monitor_only or pullback_only:
        if recovered_unresolved:
            raise RuntimeError(
                "Paid submit intent needs reconciliation before resume: "
                + ", ".join(sorted(recovered_unresolved)[:8])
            )
        missing_ids = [
            key for key, job in jobs.items()
            if not job.get("api_id")
            and str(job.get("remote_status") or "new").lower() not in REMOTE_FAILURE_STATUSES
        ]
        if missing_ids:
            raise ValueError("--resume-only 发现尚未提交的任务，不能跳过素材上传：" + ", ".join(missing_ids[:8]))

    balance_stop = threading.Event()

    def submit(pair: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        key, job = pair
        if balance_stop.is_set():
            job["attempt_status"] = "not_submitted_balance_paused"
            job["error"] = "Other work detected an exhausted balance before this task was submitted."
            return key, job
        if Path(job["output"]).is_file() and not job.get("force_pending"):
            if str(job.get("remote_status") or "new").lower() == "new":
                job["remote_status"] = "completed"
            return key, job
        if job.get("api_id"):
            return key, job
        if job.get("attempt_status") == "needs_reconciliation":
            return key, job
        reference_urls = uploaded[reference_key(job["script_name"], job["role"])]
        reference_index = job["variant"] - 1
        payload = {
            "model": config["model"],
            "prompt": job["prompt"],
            "n": 1,
            "size": "480x854",
            "seconds": job["seconds"],
            "aspect_ratio": "9:16",
            "quality": "480p",
            "generate_audio": True,
            "reference_video": reference_urls["videos"][reference_index % len(reference_urls["videos"])],
            "reference_audio": reference_urls["audios"][reference_index % len(reference_urls["audios"])],
        }
        request_digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        attempt_id = uuid.uuid4().hex
        intent = record_submit_intent(
            root,
            stage="seedance_video_submission",
            task_id=job["input_task_id"],
            artifact_digest=request_digest,
            intent_id=attempt_id,
            details={
                "attempt_id": attempt_id,
                "job_key": key,
                "request_digest": request_digest,
                "route_alias": route_alias,
                "base_url": base_url,
                "route_base_url": base_url,
                "config_fingerprint": config_fingerprint,
            },
        )
        job.update(
            attempt_id=attempt_id,
            attempt_status="intent_recorded",
            request_digest=request_digest,
            route_alias=route_alias,
            route_base_url=base_url,
            config_fingerprint=config_fingerprint,
        )
        states[key] = job
        save_states(root, states)
        try:
            result = json_request("POST", base_url + "/videos", api_key, payload, request_fn=request_fn)
            api_id = result.get("id")
            if not api_id:
                job["attempt_status"] = "needs_reconciliation"
                job["error"] = "Paid submit returned without a remote task ID."
                return key, job
            remote_status = str(result.get("status") or "queued").lower()
            outcome_details = {
                "job_key": key,
                "api_id": api_id,
                "remote_status": remote_status,
                "route_alias": route_alias,
                "route_base_url": base_url,
                "config_fingerprint": config_fingerprint,
                "request_digest": request_digest,
            }
            record_submit_outcome(root, intent["intent_id"], "submitted", details=outcome_details)
            job.update(api_id=api_id, remote_status=remote_status, attempt_status="submitted")
        except BalanceExhaustedError as exc:
            record_submit_outcome(
                root, intent["intent_id"], "rejected_balance",
                details={"job_key": key, "route_base_url": base_url, "message": sanitize_error(str(exc), (api_key,))},
            )
            job["attempt_status"] = "rejected_balance"
            job["error"] = sanitize_error(str(exc), (api_key,))
            balance_stop.set()
            raise
        except HTTPStatusError as exc:
            if exc.status in {400, 401, 403, 404, 422}:
                record_submit_outcome(
                    root, intent["intent_id"], "rejected_http",
                    details={"job_key": key, "route_base_url": base_url, "status": exc.status},
                )
                job["attempt_status"] = "rejected_http"
                job["remote_status"] = "submit_failed"
            else:
                job["attempt_status"] = "needs_reconciliation"
            job["error"] = sanitize_error(str(exc), (api_key,))
            if job["attempt_status"] == "rejected_http":
                append_failure(root, job, job["error"])
        except Exception as exc:
            job["attempt_status"] = "needs_reconciliation"
            job["error"] = sanitize_error(str(exc), (api_key,))
        return key, job

    balance_error: BalanceExhaustedError | None = None
    if not (monitor_only or pullback_only):
        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(submit, pair): pair[0] for pair in jobs.items()}
            for future in cf.as_completed(futures):
                try:
                    key, job = future.result()
                    states[key] = job
                    save_states(root, states)
                except BalanceExhaustedError as exc:
                    balance_stop.set()
                    balance_error = balance_error or exc
                    key = futures[future]
                    states[key] = jobs[key]
                    save_states(root, states)
    if balance_error:
        raise balance_error

    if submit_only:
        counts: dict[str, int] = {}
        for job in jobs.values():
            status = str(job.get("remote_status") or "new")
            counts[status] = counts.get(status, 0) + 1
        print("已提交并记录：" + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())), flush=True)
        return jobs

    poll_round = 0
    while not pullback_only and poll_round < max_poll_rounds:
        pending = [
            (key, job) for key, job in jobs.items()
            if job.get("api_id")
            and str(job.get("remote_status") or "new").lower()
            not in REMOTE_SUCCESS_STATUSES | REMOTE_FAILURE_STATUSES
        ]
        if not pending:
            break
        poll_round += 1
        if not poll_once:
            time.sleep(poll_seconds)

        def poll(pair: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
            key, job = pair
            try:
                result = json_request(
                    "GET", f"{base_url}/videos/{job['api_id']}", api_key, request_fn=request_fn
                )
                job["remote_status"] = str(result.get("status") or job["remote_status"]).lower()
                if job["remote_status"] == "failed":
                    job["error"] = sanitize_error(
                        str(result.get("error") or "Seedance returned failed"), (api_key,)
                    )
                    append_failure(root, job, job["error"])
            except BalanceExhaustedError:
                raise
            except Exception as exc:
                job["last_poll_error"] = sanitize_error(str(exc), (api_key,))
            return key, job

        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            for key, job in pool.map(poll, pending):
                states[key] = jobs[key] = job
        save_states(root, states)
        counts: dict[str, int] = {}
        for job in jobs.values():
            status = str(job.get("remote_status") or "new")
            counts[status] = counts.get(status, 0) + 1
        print("状态：" + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())), flush=True)
        if poll_once:
            break

    print_terminal_summary(jobs, "monitor" if monitor_only else "pullback-gate")
    if monitor_only:
        return jobs
    require_terminal_for_pullback(jobs)

    completed = [
        (key, job) for key, job in jobs.items()
        if str(job.get("remote_status") or "").lower() in REMOTE_SUCCESS_STATUSES
        and str(job.get("artifact_status") or "not_downloaded").lower() != "downloaded"
    ]

    def finish(pair: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        key, job = pair
        video = Path(job["output"])
        try:
            if job.get("force_pending") or not video.exists():
                download(f"{base_url}/videos/{job['api_id']}/content", api_key, video, request_fn=request_fn)
            mp3 = mp3_root / job["task_name"] / (video.stem + ".mp3")
            expected_sec = float(job.get("seconds") or 0) or None
            if direct_mp3:
                extract_mp3(video, mp3, normalize_loudness=normalize_loudness)
                qc = inspect_media_audio(mp3, expected_seconds=expected_sec)
                job["semantic_trim"] = {
                    "method": "direct_full_track",
                    "trimmed": False,
                    "normalized_loudness": normalize_loudness,
                    "output_qc": qc,
                }
            else:
                job["semantic_trim"] = semantic_trim_to_mp3(
                    video,
                    mp3,
                    job["line"],
                    expected_seconds=expected_sec,
                    normalize_loudness=normalize_loudness,
                )
            job["mp3"] = str(mp3)
            job["artifact_status"] = "downloaded"
            job["qc_verdict"] = str(job["semantic_trim"]["output_qc"].get("verdict") or "unknown").lower()
            job["force_pending"] = False
        except BalanceExhaustedError:
            raise
        except Exception as exc:
            job["artifact_status"] = "postprocess_failed"
            job["error"] = sanitize_error(str(exc), (api_key,))
            append_failure(root, job, job["error"])
        return key, job

    # Windows System.Speech recognizers share native state and must run serially.
    with cf.ThreadPoolExecutor(max_workers=1) as pool:
        for key, job in pool.map(finish, completed):
            states[key] = jobs[key] = job
    save_states(root, states)
    print_terminal_summary(jobs, "pullback-complete")
    if export_handoff is not None:
        bundle_dir, manifest_path = _handoff_bundle_location(export_handoff)
        manifest = export_voice_handoff_bundle(
            bundle_dir, _handoff_project_id(root), jobs,
            include_captions=include_captions, manifest_path=manifest_path,
        )
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        print(json.dumps({"stage": "handoff-exported", "path": str(manifest), "tracks": payload["track_count"]}, ensure_ascii=False))
    return jobs


def extract_existing(
    root: Path,
    workers: int,
    task_ids: set[str] | None = None,
    normalize_loudness: bool = False,
) -> None:
    items, _ = discover_items(root, task_ids)
    video_root = resolve_project_dir(root, "已生成视频")
    mp3_root = resolve_project_dir(root, "已转mp3", create=True)
    task_dirs = sorted(
        (
            path for path in video_root.iterdir()
            if path.is_dir()
            and TASK_FILE_RE.fullmatch(path.name)
            and (not task_ids or TASK_FILE_RE.fullmatch(path.name).group(1) in task_ids)
        ),
        key=lambda path: path.name,
    )
    videos = sorted(video for task_dir in task_dirs for video in task_dir.glob("*.mp4"))
    if not videos:
        selected = "、".join(sorted(task_ids)) if task_ids else "全部任务"
        raise ValueError(f"没有找到可提取的 MP4：{selected}")

    def one(video: Path) -> tuple[Path, dict[str, Any]]:
        matches = [
            item for item in items
            if item.task_name == video.parent.name
            and video.name.startswith(f"{safe_name(item.input_task_id)}_{safe_name(item.role)}_")
        ]
        if len(matches) != 1:
            raise RuntimeError(f"无法为视频唯一匹配 JSON 台词：{video}")
        destination = mp3_root / video.parent.name / (video.stem + ".mp3")
        metadata = semantic_trim_to_mp3(
            video,
            destination,
            matches[0].line,
            expected_seconds=float(matches[0].seconds),
            normalize_loudness=normalize_loudness,
        )
        return destination, metadata

    failures = []
    with cf.ThreadPoolExecutor(max_workers=1) as pool:
        future_to_video = {pool.submit(one, video): video for video in videos}
        for future in cf.as_completed(future_to_video):
            video = future_to_video[future]
            try:
                destination, metadata = future.result()
                print(json.dumps({"path": str(destination), **metadata}, ensure_ascii=False))
            except Exception as exc:
                failures.append((video, str(exc)))
                print(f"语义裁剪失败：{video}：{exc}", file=sys.stderr)
    if failures:
        raise RuntimeError(f"{len(failures)} 个视频语义裁剪失败；失败文件未覆盖")


def run_qc_audit(
    root: Path,
    task_ids: set[str] | None = None,
    export_handoff: Path | None = None,
    include_captions: bool = False,
) -> dict[str, Any]:
    """Run deterministic Audio QC across existing MP3/MP4 outputs and optionally emit handoff JSON."""
    items, _ = discover_items(root, task_ids)
    task_names = {item.task_name for item in items}
    states = load_states(root, task_names)
    reports: list[dict[str, Any]] = []
    for key, job in sorted(states.items()):
        mp3_path = Path(str(job.get("mp3") or ""))
        media = mp3_path if mp3_path.is_file() else Path(str(job.get("output") or ""))
        if not media.is_file():
            continue
        expected = float(job.get("seconds") or 0) or None
        qc = inspect_media_audio(media, expected_seconds=expected)
        trim = job.setdefault("semantic_trim", {})
        if isinstance(trim, dict):
            trim["output_qc"] = qc
        reports.append({
            "key": key,
            "task_id": job.get("input_task_id"),
            "variant": job.get("variant"),
            "media": str(media),
            "qc": qc,
        })
    if states:
        save_states(root, states)
    summary = {
        "checked": len(reports),
        "pass": sum(r["qc"]["verdict"] == "pass" for r in reports),
        "warn": sum(r["qc"]["verdict"] == "warn" for r in reports),
        "fail": sum(r["qc"]["verdict"] == "fail" for r in reports),
        "reports": reports,
    }
    if export_handoff is not None:
        bundle_dir, manifest_path = _handoff_bundle_location(export_handoff)
        manifest = export_voice_handoff_bundle(
            bundle_dir, _handoff_project_id(root), states,
            include_captions=include_captions, manifest_path=manifest_path,
        )
        handoff_doc = json.loads(manifest.read_text(encoding="utf-8"))
        summary["handoff_path"] = str(manifest)
        summary["handoff_tracks"] = handoff_doc["track_count"]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def print_plan(
    items: list[Item],
    refs: dict[str, Reference],
    warnings: list[str],
    errors: list[str],
    variants_per_line: int,
) -> None:
    by_task: dict[str, list[Item]] = {}
    for item in items:
        by_task.setdefault(item.task_name, []).append(item)
    for task, task_items in by_task.items():
        print(f"{task}: {len(task_items)} 条台词，生成 {len(task_items) * variants_per_line} 个视频")
        for item in task_items:
            print(f"  {item.input_task_id} | {item.script_name}/{item.role} | {item.seconds}s | {item.line}")
    print(f"总计：{len(items)} 条台词，{len(items) * variants_per_line} 个视频，角色 {len(refs)} 个")
    for reference in refs.values():
        print(f"参考素材：{reference.script_name}/{reference.role}")
        for video in reference.videos:
            print(f"  视频：{video}")
        if reference.audios:
            for audio in reference.audios:
                print(f"  音频：{audio}")
        else:
            print("  音频：将从参考视频提取")
    for warning in warnings:
        print("警告：" + warning)
    for error in errors:
        print("错误：" + error)


def self_test() -> int:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "文字素材"
        role = root / "角色音色素材" / "测试剧本" / "角色甲"
        source.mkdir(parents=True)
        role.mkdir(parents=True)
        (source / "task_id_demo+1个任务.json").write_text(json.dumps([{
            "剧本名字": "测试剧本",
            "task_ID": "task_id_demo_1",
            "角色名字": "角色甲",
            "台词": "不到十分钟。",
            "时长": "4秒",
            "提示词": "只用普通话自然说一次：不到十分钟。",
        }], ensure_ascii=False), encoding="utf-8")
        (role / "ref1.mp4").write_bytes(b"test")
        (role / "ref2.mp4").write_bytes(b"test")
        (role / "ref.mp3").write_bytes(b"test")
        items, warnings = discover_items(root)
        refs, errors = resolve_references(root, items)
        assert len(items) == 1 and items[0].seconds == "4" and items[0].item_id == "001"
        assert items[0].script_name == "测试剧本" and items[0].input_task_id == "task_id_demo_1"
        assert items[0].task_name == "task_id_demo+1个任务" and len(refs) == 1 and not warnings and not errors
        assert len(next(iter(refs.values())).videos) == 2 and len(next(iter(refs.values())).audios) == 1
        assert output_name(items[0], 4) == "task_id_demo_1_角色甲_不到十分钟。_v04.mp4"
        forced_prompt = enforce_dialogue_whitelist("基础提示。", "不到十分钟。")
        assert "最高优先级台词白名单" in forced_prompt
        assert forced_prompt.count("不到十分钟。") == 1
        assert is_balance_error("HTTP 402: payment required", 402)
        assert is_balance_error("余额不足，请充值", 403)
        assert not is_balance_error("HTTP 403: permission denied", 403)
        video = root / "sample.mp4"
        mp3 = root / "sample.mp3"
        run_ffmpeg([
            "-f", "lavfi", "-i", "color=c=black:s=160x284:d=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(video),
        ])
        meta = semantic_trim_to_mp3(video, mp3, "不到十分钟。", expected_seconds=2.0)
        assert mp3.stat().st_size > 0
        assert meta["output_qc"]["verdict"] in {"pass", "warn"}
        assert meta["output_qc"]["score"] >= 60
    print("self-test: OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch Seedance cloned-voice production pipeline.")
    parser.add_argument("--project-root", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="Perform paid generation.")
    mode.add_argument("--submit-only", action="store_true", help="Submit paid jobs, persist API IDs, then exit.")
    mode.add_argument("--dry-run", action="store_true", help="Validate and print the plan (default).")
    mode.add_argument("--extract-only", action="store_true")
    mode.add_argument("--qc-only", action="store_true", help="Run Audio QC across existing outputs.")
    mode.add_argument("--self-test", action="store_true")
    parser.add_argument("--max-workers", type=int, default=16)
    parser.add_argument("--poll-seconds", type=int, default=12)
    parser.add_argument("--max-poll-rounds", type=int, default=120)
    parser.add_argument("--task-id", action="append", default=[])
    parser.add_argument("--input-task-id", action="append", default=[])
    parser.add_argument("--force-regenerate", action="store_true")
    parser.add_argument("--only-task")
    parser.add_argument("--output-folder")
    parser.add_argument("--resume-only", action="store_true")
    parser.add_argument("--direct-mp3", action="store_true")
    parser.add_argument("--normalize-loudness", action="store_true", help="Apply EBU R128 loudness normalization.")
    parser.add_argument("--export-handoff", type=Path, help="Export a portable voice-handoff.v1 bundle or manifest JSON path.")
    parser.add_argument("--include-captions", action="store_true", help="Include dialogue caption text in the exported handoff.")
    parser.add_argument("--poll-once", action="store_true")
    parser.add_argument("--monitor-only", action="store_true")
    parser.add_argument("--pullback-only", action="store_true")
    parser.add_argument("--variant", action="append", default=[])
    parser.add_argument("--variants-per-line", type=int, default=4)
    parser.add_argument("--config-file")
    parser.add_argument(
        "--source-chat",
        default=os.environ.get("CODEX_CHAT_ROLE", "生成"),
        choices=("理解文本与任务", "提示词", "生成", "监控", "拉回", "记录"),
    )
    parser.add_argument("--reference-audio", action="append", default=[])
    args = parser.parse_args()
    if args.monitor_only and args.pullback_only:
        parser.error("--monitor-only 与 --pullback-only 不能同时使用")
    if (args.monitor_only or args.pullback_only) and not args.resume_only:
        parser.error("--monitor-only/--pullback-only 必须与 --resume-only 一起使用")
    if (args.monitor_only or args.pullback_only) and (args.variant or args.input_task_id):
        parser.error("整批终态门禁不允许使用 --variant 或 --input-task-id 缩小批次")
    if args.self_test:
        return self_test()
    root = Path(args.project_root)
    if args.max_workers < 1:
        raise ValueError("--max-workers 必须大于 0")
    if not 1 <= args.variants_per_line <= 8:
        raise ValueError("--variants-per-line 必须在 1 到 8 之间")
    if args.extract_only:
        extract_existing(root, args.max_workers, set(args.task_id) or None, args.normalize_loudness)
        return 0
    if args.qc_only:
        run_qc_audit(root, set(args.task_id) or None, args.export_handoff, args.include_captions)
        return 0
    items, warnings = discover_items(root, set(args.task_id) or None, set(args.input_task_id) or None)
    if args.only_task:
        items = [
            item for item in items
            if item.task_name == args.only_task or TASK_FILE_RE.fullmatch(item.task_name).group(1) == args.only_task
        ]
        if not items:
            raise ValueError(f"未找到指定任务：{args.only_task}")
    if args.resume_only:
        refs, errors = {}, []
        if args.reference_audio:
            raise ValueError("--resume-only 不上传参考素材，不能使用 --reference-audio")
    else:
        refs, errors = resolve_references(root, items)
        override_reference_audio(refs, args.reference_audio)
    print_plan(items, refs, warnings, errors, args.variants_per_line)
    if warnings or errors:
        return 2
    if args.run or args.resume_only or args.submit_only:
        ensure_not_paused(root)
        selected_variants = set()
        for value in args.variant:
            match = re.fullmatch(r"(.+)/v(0[1-8]|[1-8])", value.strip())
            if not match:
                raise ValueError(f"--variant 格式应为 task_ID/v01：{value}")
            selected_variants.add((match.group(1), int(match.group(2))))
        try:
            run_generation(
                root, items, refs, args.max_workers, args.poll_seconds,
                args.force_regenerate, args.output_folder, args.resume_only,
                args.submit_only, args.direct_mp3, args.poll_once,
                args.monitor_only, args.pullback_only,
                selected_variants or None, args.variants_per_line, args.config_file,
                args.normalize_loudness, args.export_handoff,
                max_poll_rounds=args.max_poll_rounds,
                include_captions=args.include_captions,
            )
        except BalanceExhaustedError as exc:
            file_task_ids = sorted({TASK_FILE_RE.fullmatch(item.task_name).group(1) for item in items})
            result = signal_balance_exhausted(root, args.source_chat, file_task_ids, str(exc))
            print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
            return 42
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("已中断；任务 ID 已保存，下次使用 --run 继续。", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1)

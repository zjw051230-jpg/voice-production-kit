"""Atomic state store, terminal batch gate, failure journal, and cross-kit handoff export."""
from __future__ import annotations

import json
import hashlib
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .handoff import build_voice_handoff_manifest
from .schema import read_json, resolve_project_dir

STATE_LOCK = threading.Lock()
REMOTE_SUCCESS_STATUSES = {
    "completed", "succeeded", "success", "done",
}
REMOTE_FAILURE_STATUSES = {
    "failed", "error", "cancelled", "canceled", "submit_failed",
}


def state_path(root: Path, task_name: str) -> Path:
    return resolve_project_dir(root, "已生成视频") / task_name / ".seedance-state.json"


def _job_remote_status(job: dict[str, Any]) -> str:
    status = str(job.get("remote_status") or job.get("status") or "new").strip().lower()
    if status in {"downloaded", "postprocess_failed", "qc_failed", "download_blocked"}:
        return "completed"
    return status


def _job_qc_verdict(job: dict[str, Any]) -> str | None:
    verdicts: set[str] = set()
    if job.get("qc_verdict"):
        verdicts.add(str(job["qc_verdict"]).lower())
    trim = job.get("semantic_trim")
    if isinstance(trim, dict):
        for field in ("output_qc", "source_qc"):
            qc = trim.get(field)
            if isinstance(qc, dict) and qc.get("verdict"):
                verdicts.add(str(qc["verdict"]).lower())
    if "fail" in verdicts:
        return "fail"
    if "warn" in verdicts:
        return "warn"
    if "pass" in verdicts:
        return "pass"
    return next(iter(verdicts), None)


def _existing_mp3(job: dict[str, Any]) -> bool:
    mp3 = job.get("mp3")
    return bool(mp3 and Path(str(mp3)).is_file())


def _project_legacy_status(job: dict[str, Any]) -> str:
    """Keep legacy dashboard status restricted to locally QC-approved MP3 files."""
    verdict = _job_qc_verdict(job)
    has_mp3 = _existing_mp3(job)
    artifact_status = str(job.get("artifact_status") or "").lower()
    remote_status = _job_remote_status(job)
    approved = has_mp3 and verdict in {"pass", "warn"}
    job["remote_status"] = remote_status
    job["qc_verdict"] = verdict
    job["approved_for_delivery"] = bool(approved)
    job["delivery_status"] = "approved_for_delivery" if approved else "not_approved"
    if has_mp3 and verdict == "fail":
        job["artifact_status"] = "downloaded"
        return "qc_failed"
    if approved:
        job["artifact_status"] = "downloaded"
        return "downloaded"
    if artifact_status == "postprocess_failed":
        return "postprocess_failed"
    return remote_status


def terminal_summary(jobs: dict[str, dict[str, Any]] | list[dict[str, Any]]) -> dict[str, Any]:
    values = list(jobs.values()) if isinstance(jobs, dict) else list(jobs)
    statuses = [_job_remote_status(job) for job in values]
    success = sum(status in REMOTE_SUCCESS_STATUSES for status in statuses)
    failed = sum(status in REMOTE_FAILURE_STATUSES for status in statuses)
    artifact_statuses = [str(job.get("artifact_status") or "").lower() for job in values]
    downloaded = sum(
        _existing_mp3(job) and _job_qc_verdict(job) in {"pass", "warn"}
        for job in values
    )
    postprocess_failed = sum(status == "postprocess_failed" for status in artifact_statuses)
    qc_pass = 0
    qc_warn = 0
    qc_fail = 0
    for job in values:
        verdict = _job_qc_verdict(job)
        if verdict == "pass":
            qc_pass += 1
        elif verdict == "warn":
            qc_warn += 1
        elif verdict == "fail":
            qc_fail += 1
    total = len(values)
    missing_mp3 = sum(
        _job_remote_status(job) in REMOTE_SUCCESS_STATUSES
        and not _existing_mp3(job)
        and str(job.get("artifact_status") or "").lower() != "postprocess_failed"
        for job in values
    )
    return {
        "total": total,
        "success": success,
        "failed": failed,
        "running": total - success - failed,
        "downloaded": downloaded,
        "postprocess_failed": postprocess_failed,
        "qc_failed": qc_fail,
        "missing_mp3": missing_mp3,
        "approved_for_delivery": downloaded,
        "terminal": total > 0 and success + failed == total,
        "qc_pass": qc_pass,
        "qc_warn": qc_warn,
        "qc_fail": qc_fail,
    }


def print_terminal_summary(jobs: dict[str, dict[str, Any]], stage: str) -> dict[str, Any]:
    summary = terminal_summary(jobs)
    print(json.dumps({"stage": stage, **summary}, ensure_ascii=False), flush=True)
    return summary


def require_terminal_for_pullback(jobs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    summary = terminal_summary(jobs)
    if not summary["terminal"]:
        raise RuntimeError(
            "整批远端任务尚未结束，禁止拉回："
            f"success={summary['success']}, failed={summary['failed']}, "
            f"running={summary['running']}, total={summary['total']}"
        )
    return summary


def load_states(root: Path, task_names: set[str]) -> dict[str, dict[str, Any]]:
    combined: dict[str, dict[str, Any]] = {}
    for task_name in task_names:
        path = state_path(root, task_name)
        if path.exists():
            combined.update(read_json(path).get("jobs", {}))
    return combined


def save_states(root: Path, states: dict[str, dict[str, Any]]) -> None:
    with STATE_LOCK:
        grouped: dict[str, dict[str, Any]] = {}
        for key, value in states.items():
            value["status"] = _project_legacy_status(value)
            grouped.setdefault(value["task_name"], {})[key] = value
        for task_name, jobs in grouped.items():
            path = state_path(root, task_name)
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            document = {"jobs": jobs, "terminal_summary": terminal_summary(jobs)}
            temp.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            for attempt in range(10):
                try:
                    os.replace(temp, path)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.1 * (attempt + 1))


def append_failure(root: Path, job: dict[str, Any], issue: str) -> None:
    path = resolve_project_dir(root, "问题与改进log", create=True) / "问题建议.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    block = (
        f"\n## {datetime.now().astimezone().isoformat(timespec='seconds')} | {job['task_name']} | {job['input_task_id']} | v{job['variant']:02d}\n\n"
        f"- 剧本分类：{job['script_name']}\n- 输入 task_ID：{job['input_task_id']}\n"
        f"- 角色：{job['role']}\n- 台词：{job.get('line') or '未填写'}\n- 问题类型：接口失败\n"
        f"- 问题描述：{issue}\n- 改进建议：检查错误后只重做该版本\n"
        f"- 远端任务 ID：{job.get('api_id') or '未创建'}\n- 原视频：{job.get('output') or '未生成'}\n- 处理状态：待返工\n"
    )
    with STATE_LOCK, path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(block)


class _HandoffTrack(dict[str, Any]):
    """Read-only legacy lookup alias; JSON output contains only canonical v1 keys."""

    def __getitem__(self, key: str) -> Any:
        if key == "task_id":
            return dict.__getitem__(self, "provenance")["input_task_id"]
        return dict.__getitem__(self, key)


def build_handoff_manifest(
    project_name: str,
    jobs: dict[str, dict[str, Any]] | list[dict[str, Any]],
) -> dict[str, Any]:
    """Build canonical v1 metadata without copying media; use handoff exporter for bundles.

    The ``task_id`` lookup on returned track mappings remains available to older Python
    callers, but it is not serialized and is not part of the v1 contract.
    """
    project_id = "proj_" + hashlib.sha256(project_name.encode("utf-8")).hexdigest()[:16]
    manifest = build_voice_handoff_manifest(project_id, jobs)
    manifest["tracks"] = [_HandoffTrack(track) for track in manifest["tracks"]]
    return manifest


def write_handoff_manifest(destination: Path, manifest: dict[str, Any]) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_suffix(destination.suffix + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, destination)
    return destination

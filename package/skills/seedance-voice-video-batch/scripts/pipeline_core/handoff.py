"""Portable, relocatable voice-to-video handoff bundle export and validation."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .audio_qc import inspect_media_audio, rank_variants

CONTRACT = "media-production-voice-handoff.v1"
SCHEMA_VERSION = 1
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def _values(jobs: dict[str, dict[str, Any]] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    values = list(jobs.values()) if isinstance(jobs, dict) else list(jobs)
    return [job for job in values if isinstance(job, dict)]


def _line_id(job: dict[str, Any]) -> str:
    explicit = str(job.get("line_id") or "").strip()
    if explicit:
        return explicit
    task_name = str(job.get("task_name") or "").strip()
    input_task_id = str(job.get("input_task_id") or "").strip()
    return f"{task_name}::{input_task_id}" if task_name and input_task_id else ""


def _qc(job: dict[str, Any]) -> tuple[str, int]:
    verdicts: set[str] = set()
    score: Any = job.get("qc_score", 0)
    if job.get("qc_verdict"):
        verdicts.add(str(job["qc_verdict"]).strip().lower())
    trim = job.get("semantic_trim") if isinstance(job.get("semantic_trim"), dict) else {}
    for field in ("output_qc", "source_qc"):
        qc = trim.get(field)
        if isinstance(qc, dict):
            if qc.get("verdict"):
                verdicts.add(str(qc["verdict"]).strip().lower())
            if qc.get("score") is not None:
                score = qc["score"]
                break
    verdict = "fail" if "fail" in verdicts else ("warn" if "warn" in verdicts else ("pass" if "pass" in verdicts else ""))
    try:
        score_int = max(0, min(100, int(score or 0)))
    except (TypeError, ValueError):
        score_int = 0
    return verdict, score_int


def _approved(job: dict[str, Any]) -> bool:
    review_status = str(job.get("review_status") or "").strip().lower()
    if review_status:
        return review_status == "approved"
    return (
        job.get("approved_for_delivery") is True
        or str(job.get("delivery_status") or "").lower() == "approved_for_delivery"
    )


def _source_mp3(job: dict[str, Any]) -> Path | None:
    raw = job.get("mp3")
    if not raw:
        return None
    path = Path(str(raw))
    if path.suffix.lower() != ".mp3" or not path.is_file():
        return None
    return path


def _candidate_groups(jobs: dict[str, dict[str, Any]] | list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for job in _values(jobs):
        line_id = _line_id(job)
        if line_id:
            groups.setdefault(line_id, []).append(job)
    return groups


def _safe_audio_name(line_id: str, variant: Any) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", line_id).strip("._-")[:64] or "line"
    digest = hashlib.sha256(line_id.encode("utf-8")).hexdigest()[:10]
    try:
        variant_num = max(1, int(variant))
    except (TypeError, ValueError):
        variant_num = 1
    return f"{slug}_{digest}_v{variant_num:02d}.mp3"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _derive_run_id(project_id: str, groups: dict[str, list[dict[str, Any]]]) -> str:
    parts = [project_id]
    for line_id in sorted(groups):
        for job in rank_variants(groups[line_id]):
            source = _source_mp3(job)
            source_digest = _sha256(source) if source else "missing"
            parts.append(f"{line_id}\0{job.get('variant', 1)}\0{source_digest}")
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:20]
    return f"run_{digest}"


def _normalize_waivers(waived_lines: Any) -> list[dict[str, str]]:
    if waived_lines is None:
        return []
    records: list[dict[str, str]] = []
    if isinstance(waived_lines, dict):
        items = []
        for line_id, detail in waived_lines.items():
            if isinstance(detail, dict):
                items.append({**detail, "line_id": line_id})
            else:
                raise ValueError("waived_lines mapping values must contain reason and reviewer")
    elif isinstance(waived_lines, (list, tuple)):
        items = list(waived_lines)
    else:
        raise ValueError("waived_lines must be a mapping or list of waiver records")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("each waived line must be an object")
        line_id = str(item.get("line_id") or "").strip()
        reason = str(item.get("reason") or "").strip()
        reviewer = str(item.get("reviewer") or "").strip()
        if not line_id or not reason or not reviewer:
            raise ValueError("waiver records require line_id, reason, and reviewer")
        if line_id in seen:
            raise ValueError(f"duplicate waived line_id: {line_id}")
        seen.add(line_id)
        records.append({"line_id": line_id, "reason": reason, "reviewer": reviewer})
    return sorted(records, key=lambda record: record["line_id"])


def _base_manifest(
    project_id: str,
    jobs: dict[str, dict[str, Any]] | list[dict[str, Any]],
    required_line_ids: list[str] | set[str] | tuple[str, ...] | None,
    waived_lines: Any,
    include_captions: bool,
    run_id: str | None,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    if not str(project_id).strip():
        raise ValueError("project_id must be a non-empty stable ID")
    groups = _candidate_groups(jobs)
    waivers = _normalize_waivers(waived_lines)
    required = set(str(value).strip() for value in required_line_ids or () if str(value).strip())
    if required_line_ids is None:
        required = set(groups)
    required.update(record["line_id"] for record in waivers)
    normalized_run_id = str(run_id or "").strip() or _derive_run_id(str(project_id), groups)
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "contract": CONTRACT,
        "project_id": str(project_id),
        "run_id": normalized_run_id,
        "generated_at": _iso_now(),
        "include_captions": bool(include_captions),
        "required_line_ids": sorted(required),
        "missing_line_ids": [],
        "waived_line_ids": waivers,
        "track_count": 0,
        "tracks": [],
    }
    return manifest, groups


def _track_metadata(job: dict[str, Any], line_id: str, relpath: str, source: Path, duration: float, run_id: str, include_captions: bool) -> dict[str, Any]:
    verdict, score = _qc(job)
    variant = job.get("variant") or 1
    try:
        variant_number: int | str = int(variant)
    except (TypeError, ValueError):
        variant_number = str(variant)
    take_id = job.get("take_id")
    if not take_id:
        take_id = f"v{variant_number:02d}" if isinstance(variant_number, int) else variant_number
    track: dict[str, Any] = {
        "line_id": line_id,
        "take_id": str(take_id),
        "audio_relpath": relpath,
        "sha256": _sha256(source),
        "duration_sec": round(float(duration), 6),
        "format": "mp3",
        "qc_verdict": verdict,
        "qc_score": score,
        "review_status": "approved",
        "provenance": {
            "run_id": str(job.get("run_id") or run_id),
            "task_name": str(job.get("task_name") or "task"),
            "input_task_id": str(job.get("input_task_id") or line_id),
            "variant": variant_number,
        },
    }
    if include_captions:
        track["caption_text"] = str(job.get("line") or job.get("caption_text") or "")
    return track


def build_voice_handoff_manifest(
    project_id: str,
    jobs: dict[str, dict[str, Any]] | list[dict[str, Any]],
    required_line_ids: list[str] | set[str] | tuple[str, ...] | None = None,
    waived_lines: Any = None,
    include_captions: bool = False,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Build v1 manifest metadata from approved state without copying media."""
    manifest, groups = _base_manifest(project_id, jobs, required_line_ids, waived_lines, include_captions, run_id)
    waived = {record["line_id"] for record in manifest["waived_line_ids"]}
    tracks = []
    for line_id in sorted(groups):
        if line_id in waived:
            continue
        eligible = [
            job for job in groups[line_id]
            if _approved(job) and _qc(job)[0] in {"pass", "warn"} and _source_mp3(job) is not None
        ]
        if not eligible:
            continue
        best = rank_variants(eligible)[0]
        source = _source_mp3(best)
        assert source is not None
        qc = (best.get("semantic_trim") or {}).get("output_qc", {}) if isinstance(best.get("semantic_trim"), dict) else {}
        try:
            duration = float(qc.get("duration_sec") or best.get("duration_sec") or best.get("seconds") or 1.0)
        except (TypeError, ValueError):
            duration = 1.0
        if duration <= 0:
            duration = 1.0
        relpath = PurePosixPath("audio", _safe_audio_name(line_id, best.get("variant"))).as_posix()
        tracks.append(_track_metadata(best, line_id, relpath, source, duration, manifest["run_id"], include_captions))
    manifest["tracks"] = tracks
    manifest["track_count"] = len(tracks)
    track_ids = {track["line_id"] for track in tracks}
    waiver_ids = {record["line_id"] for record in manifest["waived_line_ids"]}
    manifest["missing_line_ids"] = sorted(set(manifest["required_line_ids"]) - track_ids - waiver_ids)
    return manifest


def _has_absolute_host_path(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_absolute_host_path(child) for child in value.values())
    if isinstance(value, list):
        return any(_has_absolute_host_path(child) for child in value)
    if isinstance(value, str):
        return value.startswith("/") or bool(_WINDOWS_ABSOLUTE.match(value))
    return False


def validate_handoff_manifest(manifest: dict[str, Any]) -> None:
    """Validate v1 schema invariants without touching audio bundle files."""
    if not isinstance(manifest, dict):
        raise ValueError("handoff manifest must be a JSON object")
    required_top = {
        "schema_version", "contract", "project_id", "run_id", "generated_at", "include_captions",
        "required_line_ids", "missing_line_ids", "waived_line_ids", "track_count", "tracks",
    }
    if set(manifest) - required_top:
        raise ValueError(f"unknown handoff manifest fields: {sorted(set(manifest) - required_top)}")
    missing_top = required_top - set(manifest)
    if missing_top:
        raise ValueError(f"missing handoff manifest fields: {sorted(missing_top)}")
    if manifest.get("schema_version") != SCHEMA_VERSION or isinstance(manifest.get("schema_version"), bool):
        raise ValueError("unsupported handoff schema_version")
    if manifest.get("contract") != CONTRACT:
        raise ValueError("unsupported handoff contract")
    if not isinstance(manifest.get("project_id"), str) or not manifest["project_id"].strip():
        raise ValueError("project_id must be a non-empty string")
    if not isinstance(manifest.get("run_id"), str) or not manifest["run_id"].strip():
        raise ValueError("run_id must be a non-empty string")
    if not isinstance(manifest.get("generated_at"), str) or not manifest["generated_at"].strip():
        raise ValueError("generated_at must be a non-empty date-time string")
    try:
        timestamp = datetime.fromisoformat(manifest["generated_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("generated_at must be an ISO 8601 date-time") from exc
    if timestamp.tzinfo is None:
        raise ValueError("generated_at must include a timezone")
    if not isinstance(manifest.get("include_captions"), bool):
        raise ValueError("include_captions must be a boolean")
    for field in ("required_line_ids", "missing_line_ids"):
        values = manifest.get(field)
        if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
            raise ValueError(f"{field} must be an array of non-empty strings")
        if len(set(values)) != len(values):
            raise ValueError(f"{field} must not contain duplicates")
    waivers = manifest.get("waived_line_ids")
    if not isinstance(waivers, list):
        raise ValueError("waived_line_ids must be an array")
    waiver_ids: set[str] = set()
    for waiver in waivers:
        if not isinstance(waiver, dict) or set(waiver) != {"line_id", "reason", "reviewer"}:
            raise ValueError("each waived_line_ids entry requires line_id, reason, reviewer")
        line_id = waiver.get("line_id")
        if not all(isinstance(waiver.get(key), str) and waiver[key].strip() for key in ("line_id", "reason", "reviewer")):
            raise ValueError("waiver line_id, reason, and reviewer must be non-empty strings")
        if line_id in waiver_ids:
            raise ValueError(f"duplicate waived line_id: {line_id}")
        waiver_ids.add(line_id)
    tracks = manifest.get("tracks")
    if not isinstance(tracks, list):
        raise ValueError("tracks must be an array")
    if isinstance(manifest.get("track_count"), bool) or manifest.get("track_count") != len(tracks):
        raise ValueError("track_count does not match tracks array")
    track_ids: set[str] = set()
    required_track_fields = {
        "line_id", "take_id", "audio_relpath", "sha256", "duration_sec", "format", "qc_verdict",
        "qc_score", "review_status", "provenance",
    }
    for track in tracks:
        if not isinstance(track, dict):
            raise ValueError("each track must be an object")
        allowed = required_track_fields | {"caption_text"}
        if set(track) - allowed:
            raise ValueError(f"unknown track fields: {sorted(set(track) - allowed)}")
        if required_track_fields - set(track):
            raise ValueError(f"track missing fields: {sorted(required_track_fields - set(track))}")
        line_id = track.get("line_id")
        if not isinstance(line_id, str) or not line_id:
            raise ValueError("track line_id must be a non-empty string")
        if line_id in track_ids:
            raise ValueError(f"duplicate line_id: {line_id}")
        track_ids.add(line_id)
        if not isinstance(track.get("take_id"), str) or not track["take_id"]:
            raise ValueError(f"track {line_id} has invalid take_id")
        relpath = track.get("audio_relpath")
        if not isinstance(relpath, str) or not relpath or "\\" in relpath or ":" in relpath:
            raise ValueError(f"track {line_id} audio_relpath must be a relative POSIX path")
        posix_path = PurePosixPath(relpath)
        if posix_path.is_absolute() or any(part in {"", ".", ".."} for part in relpath.split("/")):
            raise ValueError(f"track {line_id} audio_relpath escapes bundle")
        if posix_path.suffix.lower() != ".mp3":
            raise ValueError(f"track {line_id} audio_relpath must end in .mp3")
        if not isinstance(track.get("sha256"), str) or not _HEX_SHA256.fullmatch(track["sha256"]):
            raise ValueError(f"track {line_id} has invalid sha256")
        duration = track.get("duration_sec")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration <= 0:
            raise ValueError(f"track {line_id} duration_sec must be greater than zero")
        if track.get("format") != "mp3":
            raise ValueError(f"track {line_id} format must be mp3")
        if track.get("qc_verdict") not in {"pass", "warn"}:
            raise ValueError(f"track {line_id} has an unacceptable QC verdict")
        score = track.get("qc_score")
        if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
            raise ValueError(f"track {line_id} qc_score must be an integer from 0 to 100")
        if track.get("review_status") != "approved":
            raise ValueError(f"track {line_id} must be approved")
        provenance = track.get("provenance")
        provenance_fields = {"run_id", "task_name", "input_task_id", "variant"}
        if not isinstance(provenance, dict) or set(provenance) != provenance_fields:
            raise ValueError(f"track {line_id} provenance fields are invalid")
        if any(not isinstance(provenance.get(key), str) or not provenance[key] for key in ("run_id", "task_name", "input_task_id")):
            raise ValueError(f"track {line_id} provenance IDs must be non-empty strings")
        variant_value = provenance.get("variant")
        if isinstance(variant_value, bool) or not isinstance(variant_value, (int, str)):
            raise ValueError(f"track {line_id} provenance variant is invalid")
        if (isinstance(variant_value, int) and variant_value < 1) or (isinstance(variant_value, str) and not variant_value):
            raise ValueError(f"track {line_id} provenance variant must be positive/non-empty")
        if "caption_text" in track and not isinstance(track["caption_text"], str):
            raise ValueError(f"track {line_id} caption_text must be a string")
        if not manifest["include_captions"] and "caption_text" in track:
            raise ValueError("caption_text is forbidden unless include_captions is true")
    if track_ids & waiver_ids:
        raise ValueError("a line cannot be both tracked and waived")
    if _has_absolute_host_path(manifest):
        raise ValueError("handoff manifest must not contain absolute host paths")
    if not set(manifest["missing_line_ids"]).issubset(set(manifest["required_line_ids"])):
        raise ValueError("missing_line_ids must be included in required_line_ids")


def _manifest_location(bundle_dir: Path, manifest_path: Path | None) -> tuple[Path, Path]:
    root = bundle_dir.resolve()
    destination = manifest_path or (bundle_dir / "voice-handoff.v1.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.parent.resolve() != root:
        raise ValueError("manifest_path must be directly inside the bundle directory")
    return root, destination


def export_voice_handoff_bundle(
    bundle_dir: Path,
    project_id: str,
    jobs: dict[str, dict[str, Any]] | list[dict[str, Any]],
    required_line_ids: list[str] | set[str] | tuple[str, ...] | None = None,
    waived_lines: Any = None,
    include_captions: bool = False,
    run_id: str | None = None,
    *,
    manifest_path: Path | None = None,
) -> Path:
    """Copy approved MP3 takes into a portable bundle and atomically write its manifest."""
    bundle_dir.mkdir(parents=True, exist_ok=True)
    root, destination = _manifest_location(bundle_dir, manifest_path)
    for stale in root.glob(f"{destination.name}.*.tmp"):
        if stale.is_file() or stale.is_symlink():
            stale.unlink()
    canonical_tmp = destination.with_name(destination.name + ".tmp")
    if canonical_tmp.exists() or canonical_tmp.is_symlink():
        canonical_tmp.unlink()
    audio_dir = root / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    try:
        audio_dir.resolve().relative_to(root)
    except ValueError as exc:
        raise ValueError("audio directory escapes bundle directory") from exc
    for stale in audio_dir.glob("*.tmp"):
        if stale.is_file() or stale.is_symlink():
            stale.unlink()

    manifest, groups = _base_manifest(project_id, jobs, required_line_ids, waived_lines, include_captions, run_id)
    waived_ids = {record["line_id"] for record in manifest["waived_line_ids"]}
    selected: dict[str, tuple[dict[str, Any], str, Path, float]] = {}
    for line_id in sorted(groups):
        if line_id in waived_ids:
            continue
        eligible = [
            job for job in groups[line_id]
            if _approved(job) and _qc(job)[0] in {"pass", "warn"} and _source_mp3(job) is not None
        ]
        for job in rank_variants(eligible):
            source = _source_mp3(job)
            assert source is not None
            relpath = PurePosixPath("audio", _safe_audio_name(line_id, job.get("variant"))).as_posix()
            target = root.joinpath(*PurePosixPath(relpath).parts)
            temp_target = target.with_name(target.name + ".tmp")
            try:
                shutil.copyfile(source, temp_target)
                measured = inspect_media_audio(temp_target)
                duration = float(measured.get("duration_sec") or 0)
                if duration <= 0:
                    raise ValueError("could not measure positive MP3 duration")
                digest = _sha256(temp_target)
                os.replace(temp_target, target)
                # Build from the copied bytes so the manifest always hashes the bundled artifact.
                track = _track_metadata(job, line_id, relpath, target, duration, manifest["run_id"], include_captions)
                track["sha256"] = digest
                selected[line_id] = (job, relpath, target, duration)
                manifest["tracks"].append(track)
                break
            except Exception:
                if temp_target.exists() or temp_target.is_symlink():
                    temp_target.unlink()
                continue

    manifest["tracks"].sort(key=lambda track: track["line_id"])
    manifest["track_count"] = len(manifest["tracks"])
    kept_audio = {track["audio_relpath"] for track in manifest["tracks"]}
    for prior_audio in audio_dir.glob("*.mp3"):
        relpath = PurePosixPath("audio", prior_audio.name).as_posix()
        if relpath not in kept_audio and (prior_audio.is_file() or prior_audio.is_symlink()):
            prior_audio.unlink()
    present = {track["line_id"] for track in manifest["tracks"]}
    manifest["missing_line_ids"] = sorted(set(manifest["required_line_ids"]) - present - waived_ids)

    # Preserve the original timestamp when an identical export is repeated.
    if destination.is_file():
        try:
            previous = json.loads(destination.read_text(encoding="utf-8"))
            comparable_previous = dict(previous)
            comparable_current = dict(manifest)
            old_generated = comparable_previous.pop("generated_at", None)
            comparable_current.pop("generated_at", None)
            if comparable_previous == comparable_current and isinstance(old_generated, str):
                manifest["generated_at"] = old_generated
        except (OSError, json.JSONDecodeError):
            pass
    validate_handoff_manifest(manifest)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=root,
        prefix=destination.name + ".", suffix=".tmp", delete=False,
    ) as stream:
        temp_manifest = Path(stream.name)
        stream.write(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp_manifest, destination)
    return destination


def validate_handoff_bundle(bundle_dir: Path, manifest_path: Path | None = None) -> dict[str, Any]:
    """Verify manifest invariants, relative path containment, audio digests, and coverage."""
    root = bundle_dir.resolve()
    path = manifest_path or (bundle_dir / "voice-handoff.v1.json")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read handoff manifest: {exc}") from exc
    validate_handoff_manifest(manifest)
    for track in manifest["tracks"]:
        relpath = track["audio_relpath"]
        candidate = root.joinpath(*PurePosixPath(relpath).parts)
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"audio path escapes bundle directory: {relpath}") from exc
        if not resolved.is_file():
            raise ValueError(f"bundled audio is missing: {relpath}")
        if _sha256(resolved) != track["sha256"]:
            raise ValueError(f"SHA-256 mismatch for bundled audio: {relpath}")
    waived_ids = {record["line_id"] for record in manifest["waived_line_ids"]}
    covered = {track["line_id"] for track in manifest["tracks"]} | waived_ids
    uncovered = sorted(set(manifest["required_line_ids"]) - covered)
    if manifest["missing_line_ids"] != uncovered:
        raise ValueError("missing_line_ids does not accurately describe uncovered required lines")
    if uncovered:
        raise ValueError("required line coverage is incomplete: " + ", ".join(uncovered))
    return manifest


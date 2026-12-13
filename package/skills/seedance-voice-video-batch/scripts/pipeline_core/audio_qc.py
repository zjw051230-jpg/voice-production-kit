"""Deterministic cross-platform Audio QC, VAD boundary trimming, and MP3 export.

Implements the "音频检查 -> 自动裁剪与输出" stage cleanly with stdlib PCM analysis
plus FFmpeg, with optional Windows System.Speech semantic alignment when available.
"""
from __future__ import annotations

import difflib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unicodedata
import wave
from pathlib import Path
from typing import Any, Callable


def ffmpeg_exe() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise RuntimeError("未找到 FFmpeg；请安装 ffmpeg 或 imageio-ffmpeg") from exc


def run_ffmpeg(args: list[str]) -> None:
    process = subprocess.run(
        [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", *args],
        capture_output=True,
        text=True,
    )
    if process.returncode:
        raise RuntimeError(process.stderr.strip() or "FFmpeg 处理失败")


def spoken_text(text: str) -> str:
    return "".join(
        character for character in text.strip()
        if not character.isspace() and not unicodedata.category(character).startswith("P")
    )


def extract_wav_16k(media_path: Path, wav_path: Path) -> Path:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg([
        "-i", str(media_path),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(wav_path),
    ])
    return wav_path


def extract_reference_audio(video: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg(["-i", str(video), "-vn", "-ac", "1", "-ar", "44100", str(destination)])
    return destination


def extract_mp3(
    media: Path,
    destination: Path,
    start: float = 0.0,
    end: float | None = None,
    normalize_loudness: bool = False,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix(".part.mp3")
    args = ["-i", str(media), "-vn"]
    filters: list[str] = []
    if start > 0 or end is not None:
        trim = f"atrim=start={max(0.0, start):.3f}"
        if end is not None:
            trim += f":end={max(start + 0.02, end):.3f}"
        filters.append(trim)
        filters.append("asetpts=PTS-STARTPTS")
    if normalize_loudness:
        filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if filters:
        args.extend(["-af", ",".join(filters)])
    args.extend(["-codec:a", "libmp3lame", "-q:a", "2", str(temp)])
    run_ffmpeg(args)
    os.replace(temp, destination)


def inspect_wav_pcm(
    wav_path: Path,
    expected_seconds: float | None = None,
    frame_ms: int = 20,
) -> dict[str, Any]:
    """Analyze mono 16-bit PCM WAV for duration, loudness, clipping, and speech bounds."""
    with wave.open(str(wav_path), "rb") as wf:
        sample_rate = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        total_frames = wf.getnframes()
        raw = wf.readframes(total_frames)

    if sample_rate <= 0 or total_frames == 0 or sampwidth != 2:
        return {
            "duration_sec": 0.0,
            "rms_dbfs": -96.0,
            "peak_dbfs": -96.0,
            "clipping_ratio": 0.0,
            "silence_ratio": 1.0,
            "speech_start_sec": None,
            "speech_end_sec": None,
            "verdict": "fail",
            "score": 0,
            "issues": ["empty_or_invalid_audio"],
        }

    total_samples = len(raw) // 2
    samples = struct.unpack(f"<{total_samples}h", raw)
    if channels > 1:
        samples = samples[::channels]
    duration_sec = len(samples) / float(sample_rate)

    sum_sq = 0.0
    peak_abs = 0
    clipped = 0
    clip_threshold = 32400  # ~ -0.1 dBFS
    for s in samples:
        a = abs(s)
        sum_sq += float(s) * float(s)
        if a > peak_abs:
            peak_abs = a
        if a >= clip_threshold:
            clipped += 1

    rms = math.sqrt(sum_sq / max(1, len(samples))) / 32768.0
    peak = peak_abs / 32768.0
    rms_dbfs = round(20.0 * math.log10(max(rms, 1e-6)), 2)
    peak_dbfs = round(20.0 * math.log10(max(peak, 1e-6)), 2)
    clipping_ratio = round(clipped / max(1, len(samples)), 5)

    # Frame-level energy VAD
    frame_size = max(1, int(sample_rate * frame_ms / 1000))
    frame_dbs: list[float] = []
    for offset in range(0, len(samples), frame_size):
        chunk = samples[offset : offset + frame_size]
        if not chunk:
            continue
        f_rms = math.sqrt(sum(float(x) * float(x) for x in chunk) / len(chunk)) / 32768.0
        frame_dbs.append(20.0 * math.log10(max(f_rms, 1e-6)))

    active_threshold_db = max(-42.0, rms_dbfs - 14.0)
    active_indices = [i for i, db in enumerate(frame_dbs) if db >= active_threshold_db]
    frame_sec = frame_size / float(sample_rate)
    if active_indices:
        speech_start = round(active_indices[0] * frame_sec, 3)
        speech_end = round(min(duration_sec, (active_indices[-1] + 1) * frame_sec), 3)
        silence_ratio = round(1.0 - (len(active_indices) / max(1, len(frame_dbs))), 3)
    else:
        speech_start = None
        speech_end = None
        silence_ratio = 1.0

    issues: list[str] = []
    score = 100
    if rms_dbfs < -45.0 or speech_start is None:
        issues.append("silent_or_inaudible")
        score -= 70
    if duration_sec < 0.35:
        issues.append("duration_too_short")
        score -= 40
    if clipping_ratio > 0.005:
        issues.append("audio_clipping")
        score -= 25
    if silence_ratio > 0.78 and duration_sec >= 1.0:
        issues.append("excessive_silence")
        score -= 15
    if speech_start is not None and speech_start > 0.45:
        issues.append("leading_silence")
        score -= 5
    if speech_end is not None and (duration_sec - speech_end) > 0.45:
        issues.append("trailing_silence")
        score -= 5
    if expected_seconds and expected_seconds > 0:
        ratio = duration_sec / expected_seconds
        if ratio < 0.25:
            issues.append("much_shorter_than_target")
            score -= 20
        elif ratio > 2.2:
            issues.append("much_longer_than_target")
            score -= 10

    score = max(0, min(100, score))
    if "silent_or_inaudible" in issues or "duration_too_short" in issues:
        verdict = "fail"
    elif issues:
        verdict = "warn"
    else:
        verdict = "pass"

    return {
        "duration_sec": round(duration_sec, 3),
        "rms_dbfs": rms_dbfs,
        "peak_dbfs": peak_dbfs,
        "clipping_ratio": clipping_ratio,
        "silence_ratio": silence_ratio,
        "speech_start_sec": speech_start,
        "speech_end_sec": speech_end,
        "verdict": verdict,
        "score": score,
        "issues": issues,
    }


def inspect_media_audio(media_path: Path, expected_seconds: float | None = None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "inspect.wav"
        extract_wav_16k(media_path, wav_path)
        return inspect_wav_pcm(wav_path, expected_seconds=expected_seconds)


def recognize_wav(wav_path: Path, target: str = "") -> list[dict[str, Any]]:
    if os.name != "nt":
        raise RuntimeError("Windows System.Speech 语音识别仅在 Windows 可用")
    script = Path(__file__).resolve().parents[1] / "transcribe_windows.ps1"
    if not script.is_file():
        raise RuntimeError(f"缺少识别脚本：{script}")
    command = [
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
        "-InputWav", str(wav_path),
    ]
    if target:
        command.extend(["-TargetText", target])
    process = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if process.returncode:
        raise RuntimeError(process.stderr.strip() or "Windows 中文语音识别失败")
    try:
        return json.loads(process.stdout.strip())["results"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise RuntimeError(f"无法解析语音识别结果：{process.stdout[-500:]}") from exc


def align_target_speech(
    wav_path: Path,
    target_line: str,
    dictation: list[dict[str, Any]],
    recognizer: Callable[[Path, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    target = spoken_text(target_line)
    recognize = recognizer or recognize_wav
    exact = recognize(wav_path, target)
    viable = [result for result in exact if float(result.get("confidence") or 0.0) >= 0.15]
    if viable:
        chosen = max(viable, key=lambda result: float(result.get("confidence") or 0.0))
        return {
            "start": float(chosen["start"]),
            "end": float(chosen["end"]),
            "confidence": float(chosen["confidence"]),
            "method": "exact",
        }

    chunks = [spoken_text(part) for part in re.split(r"[，。！？；、,.!?;:：]+", target_line)]
    chunks = [chunk for chunk in chunks if chunk]
    if len(chunks) == 1 and len(chunks[0]) >= 5:
        midpoint = len(chunks[0]) // 2
        chunks = [chunks[0][:midpoint], chunks[0][midpoint:]]

    def align_chunk(chunk: str, minimum_start: float) -> list[dict[str, Any]]:
        results = recognize(wav_path, chunk)
        candidates = [
            result for result in results
            if float(result.get("confidence") or 0.0) >= 0.10
            and float(result["start"]) >= minimum_start - 0.25
        ]
        if candidates:
            return [max(candidates, key=lambda result: float(result.get("confidence") or 0.0))]
        if len(chunk) >= 4:
            midpoint = len(chunk) // 2
            left = align_chunk(chunk[:midpoint], minimum_start)
            right = align_chunk(chunk[midpoint:], float(left[-1]["end"]))
            return left + right
        raise RuntimeError(f"未识别到目标台词片段“{chunk}”：{target_line}")

    aligned = []
    previous_end = -1.0
    chunk_failed = False
    for chunk in chunks:
        try:
            chunk_results = align_chunk(chunk, previous_end)
        except RuntimeError:
            chunk_failed = True
            break
        aligned.extend(chunk_results)
        previous_end = float(chunk_results[-1]["end"])
    if not chunk_failed and aligned:
        return {
            "start": float(aligned[0]["start"]),
            "end": float(aligned[-1]["end"]),
            "confidence": min(float(result["confidence"]) for result in aligned),
            "method": "chunks",
            "chunks": chunks,
        }

    speech = [
        result for result in dictation
        if result.get("start") is not None and result.get("end") is not None
    ]
    recognized = spoken_text("".join(str(result.get("text") or "") for result in speech))
    similarity = difflib.SequenceMatcher(None, target, recognized).ratio() if recognized else 0.0
    length_ratio = len(recognized) / len(target) if target else 0.0
    if speech and similarity >= 0.40 and 0.60 <= length_ratio <= 1.40:
        return {
            "start": min(float(result["start"]) for result in speech),
            "end": max(float(result["end"]) for result in speech),
            "confidence": similarity,
            "method": "fuzzy_whole",
            "recognized": recognized,
        }
    raise RuntimeError(f"未能可靠对齐目标台词：{target_line}；识别为：{recognized or '空'}")


def semantic_trim_to_mp3(
    video: Path,
    destination: Path,
    target_line: str,
    expected_seconds: float | None = None,
    normalize_loudness: bool = False,
    pad_seconds: float = 0.08,
    backend: str = "auto",
    recognizer: Callable[[Path, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run PCM Audio QC and trim with deterministic VAD or optional semantic alignment."""
    if backend not in {"auto", "vad", "windows_asr"}:
        raise ValueError("backend must be 'auto', 'vad', or 'windows_asr'")
    target = spoken_text(target_line)
    if not target:
        raise ValueError("目标台词为空，无法语义裁剪")
    with tempfile.TemporaryDirectory() as temp_dir:
        wav_path = Path(temp_dir) / "audio.wav"
        extract_wav_16k(video, wav_path)
        source_qc = inspect_wav_pcm(wav_path, expected_seconds=expected_seconds)
        duration = float(source_qc["duration_sec"])

        cut_start = 0.0
        cut_end = duration
        method = "preserve_full"
        confidence = 0.0
        recognition_note = None
        target_start = source_qc["speech_start_sec"]
        target_end = source_qc["speech_end_sec"]
        extra_before = False
        extra_after = False

        use_asr = backend == "windows_asr" or (backend == "auto" and (os.name == "nt" or recognizer is not None))
        if use_asr:
            try:
                recognize = recognizer or recognize_wav
                dictation = recognize(wav_path, "")
                alignment = align_target_speech(wav_path, target_line, dictation, recognizer=recognizer)
                confidence = float(alignment["confidence"])
                target_start = float(alignment["start"])
                target_end = float(alignment["end"])
                speech = [
                    r for r in dictation
                    if r.get("start") is not None and r.get("end") is not None
                ]
                tolerance = 0.22
                extra_before = any(float(r["start"]) < target_start - tolerance for r in speech)
                extra_after = any(float(r["end"]) > target_end + tolerance for r in speech)
                cut_start = max(0.0, target_start - pad_seconds) if extra_before else 0.0
                cut_end = min(duration, target_end + pad_seconds) if extra_after else duration
                method = str(alignment["method"])
            except RuntimeError as exc:
                recognition_note = str(exc)

        # Cross-platform energy-VAD fallback trim when ASR did not run or failed
        if method == "preserve_full" and source_qc["verdict"] != "fail":
            s_start = source_qc["speech_start_sec"]
            s_end = source_qc["speech_end_sec"]
            if s_start is not None and s_end is not None:
                extra_before = s_start > 0.25
                extra_after = (duration - s_end) > 0.25
                if extra_before or extra_after:
                    cut_start = max(0.0, s_start - pad_seconds) if extra_before else 0.0
                    cut_end = min(duration, s_end + pad_seconds) if extra_after else duration
                    method = "vad_energy_trim"
                else:
                    method = "vad_verified_full"
        elif method == "preserve_full":
            method = "unrecognized_preserve_full"

        extract_mp3(
            video,
            destination,
            start=cut_start,
            end=cut_end if cut_end < duration else None,
            normalize_loudness=normalize_loudness,
        )
        output_qc = inspect_media_audio(destination, expected_seconds=expected_seconds)
        return {
            "target": target_line,
            "confidence": confidence,
            "method": method,
            "recognition_note": recognition_note,
            "target_start": target_start,
            "target_end": target_end,
            "extra_before": extra_before,
            "extra_after": extra_after,
            "output_start": round(cut_start, 3),
            "output_end": round(cut_end, 3),
            "source_duration": duration,
            "normalized_loudness": normalize_loudness,
            "source_qc": source_qc,
            "output_qc": output_qc,
        }


def rank_variants(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank completed variants by Audio QC verdict and score (highest first)."""
    verdict_weight = {"pass": 3, "warn": 2, "fail": 1}

    def sort_key(job: dict[str, Any]) -> tuple[int, int, int]:
        trim = job.get("semantic_trim") if isinstance(job.get("semantic_trim"), dict) else {}
        qc = trim.get("output_qc") or trim.get("source_qc") or {}
        verdict = str(qc.get("verdict") or "")
        score = int(qc.get("score") or 0)
        variant = int(job.get("variant") or 99)
        return (verdict_weight.get(verdict, 0), score, -variant)

    return sorted(jobs, key=sort_key, reverse=True)

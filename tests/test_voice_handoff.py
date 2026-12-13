from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
API_SCRIPTS = ROOT / "package" / "skills" / "seedance-voice-video-batch" / "scripts"
sys.path.insert(0, str(API_SCRIPTS))

from pipeline_core.audio_qc import run_ffmpeg
from pipeline_core.handoff import (
    export_voice_handoff_bundle,
    validate_handoff_bundle,
    validate_handoff_manifest,
)
import run_pipeline


CONTRACTS = ROOT / "package" / "skills" / "seedance-voice-video-batch" / "contracts"


class VoiceHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sources = self.root / "source"
        self.sources.mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def make_mp3(self, name: str = "take.mp3") -> Path:
        target = self.sources / name
        run_ffmpeg([
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1.1",
            "-codec:a", "libmp3lame", "-q:a", "4", str(target),
        ])
        return target

    def job(
        self,
        line_id: str = "line_001",
        *,
        source: Path | None = None,
        verdict: str = "pass",
        score: int = 96,
        variant: int = 1,
        approved: bool = True,
        line: str = "Synthetic dialogue",
    ) -> dict:
        return {
            "line_id": line_id,
            "task_name": "demo_task",
            "input_task_id": line_id,
            "line": line,
            "variant": variant,
            "mp3": str(source or self.make_mp3(f"{line_id}-v{variant}.mp3")),
            "qc_verdict": verdict,
            "qc_score": score,
            "approved_for_delivery": approved,
            "semantic_trim": {"output_qc": {"verdict": verdict, "score": score}},
        }

    def export(self, bundle: Path, jobs: list[dict], **kwargs) -> Path:
        return export_voice_handoff_bundle(bundle, "proj_demo_01", jobs, **kwargs)

    def test_golden_example_matches_v1_contract(self) -> None:
        schema = json.loads((CONTRACTS / "voice-handoff.v1.schema.json").read_text(encoding="utf-8"))
        fixture = json.loads((CONTRACTS / "voice-handoff.v1.example.json").read_text(encoding="utf-8"))
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            Draft202012Validator = None

        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        if Draft202012Validator is not None:
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema).validate(fixture)
        validate_handoff_manifest(fixture)
        self.assertEqual(fixture["contract"], "media-production-voice-handoff.v1")

    def test_bundle_relocates_with_relative_audio_paths(self) -> None:
        manifest_path = self.export(self.root / "bundle", [self.job()])
        document = validate_handoff_bundle(manifest_path.parent)
        relpath = document["tracks"][0]["audio_relpath"]
        self.assertFalse(Path(relpath).is_absolute())
        relocated = self.root / "relocated-bundle"
        shutil.move(str(manifest_path.parent), relocated)
        self.assertEqual(validate_handoff_bundle(relocated)["track_count"], 1)

    def test_sha256_drift_is_rejected(self) -> None:
        manifest_path = self.export(self.root / "bundle", [self.job()])
        track = json.loads(manifest_path.read_text(encoding="utf-8"))["tracks"][0]
        (manifest_path.parent / track["audio_relpath"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            validate_handoff_bundle(manifest_path.parent)

    def test_path_traversal_and_symlink_escape_are_rejected(self) -> None:
        manifest_path = self.export(self.root / "bundle", [self.job()])
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        document["tracks"][0]["audio_relpath"] = "../outside.mp3"
        manifest_path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "escapes bundle"):
            validate_handoff_bundle(manifest_path.parent)

        manifest_path = self.export(self.root / "bundle", [self.job()])
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        bundled_audio = manifest_path.parent / document["tracks"][0]["audio_relpath"]
        bundled_audio.unlink()
        outside = self.root / "outside.mp3"
        shutil.copyfile(self.make_mp3("outside.mp3"), outside)
        bundled_audio.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escapes bundle"):
            validate_handoff_bundle(manifest_path.parent)

    def test_duplicate_line_ids_are_rejected(self) -> None:
        manifest_path = self.export(self.root / "bundle", [self.job()])
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        document["tracks"].append(dict(document["tracks"][0]))
        document["track_count"] = 2
        manifest_path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate line_id"):
            validate_handoff_bundle(manifest_path.parent)

    def test_missing_required_line_fails_until_explicitly_waived(self) -> None:
        jobs = [self.job("line_001")]
        bundle = self.root / "bundle"
        manifest_path = self.export(bundle, jobs, required_line_ids={"line_001", "line_002"})
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(document["missing_line_ids"], ["line_002"])
        with self.assertRaisesRegex(ValueError, "coverage is incomplete"):
            validate_handoff_bundle(bundle)

        manifest_path = self.export(
            bundle,
            jobs,
            required_line_ids={"line_001", "line_002"},
            waived_lines=[{"line_id": "line_002", "reason": "not needed", "reviewer": "reviewer_demo"}],
        )
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(document["missing_line_ids"], [])
        self.assertEqual(document["waived_line_ids"][0]["line_id"], "line_002")
        self.assertEqual(validate_handoff_bundle(bundle)["track_count"], 1)

    def test_failed_unapproved_and_missing_mp3_jobs_are_excluded(self) -> None:
        good = self.job("line_good")
        failed = self.job("line_failed", verdict="fail")
        unapproved = self.job("line_unapproved", approved=False)
        missing = self.job("line_missing", source=self.sources / "absent.mp3")
        manifest_path = self.export(self.root / "bundle", [good, failed, unapproved, missing])
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual([track["line_id"] for track in document["tracks"]], ["line_good"])
        self.assertEqual(
            document["missing_line_ids"],
            ["line_failed", "line_missing", "line_unapproved"],
        )

    def test_caption_omission_opt_in_round_trip_and_cli_flag(self) -> None:
        source = self.make_mp3()
        default_path = self.export(self.root / "default", [self.job(source=source)])
        default_track = json.loads(default_path.read_text(encoding="utf-8"))["tracks"][0]
        self.assertNotIn("caption_text", default_track)

        included_path = self.export(self.root / "included", [self.job(source=source)], include_captions=True)
        included = validate_handoff_bundle(included_path.parent)
        self.assertEqual(included["tracks"][0]["caption_text"], "Synthetic dialogue")
        argv = ["run_pipeline.py", "--project-root", str(self.root), "--qc-only", "--include-captions"]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(run_pipeline, "run_qc_audit") as audit:
            self.assertEqual(run_pipeline.main(), 0)
        self.assertTrue(audit.call_args.args[3])

    def test_repeat_export_is_idempotent_and_cleans_temp_files(self) -> None:
        job = self.job()
        bundle = self.root / "bundle"
        manifest_path = self.export(bundle, [job])
        first_manifest = manifest_path.read_bytes()
        track = json.loads(first_manifest)["tracks"][0]
        first_audio = (bundle / track["audio_relpath"]).read_bytes()
        (bundle / "voice-handoff.v1.json.stale.tmp").write_text("stale", encoding="utf-8")
        (bundle / "audio" / "stale.tmp").write_text("stale", encoding="utf-8")
        manifest_path = self.export(bundle, [job])
        self.assertEqual(manifest_path.read_bytes(), first_manifest)
        self.assertEqual((bundle / track["audio_relpath"]).read_bytes(), first_audio)
        self.assertFalse((bundle / "voice-handoff.v1.json.stale.tmp").exists())
        self.assertFalse((bundle / "audio" / "stale.tmp").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

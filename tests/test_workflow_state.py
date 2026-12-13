from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_SCRIPTS = ROOT / "package" / "skills" / "manage-voice-production" / "scripts"
DASHBOARD_SCRIPTS = ROOT / "package" / "skills" / "repair-voice-dashboard" / "scripts"
sys.path.insert(0, str(WORKFLOW_SCRIPTS))
sys.path.insert(0, str(DASHBOARD_SCRIPTS))

from create_voice_project import create_project
from workflow_state import (
    atomic_write_json,
    load_json,
    lock_path,
    mutate_json,
    os_lock,
    reconcile_intent,
    record_submit_intent,
    record_submit_outcome,
    replay_submit_journal,
    routing_profile,
    write_json,
)

import repair_dashboard


WORKFLOW_CLI = WORKFLOW_SCRIPTS / "manage_chat_workflow.py"


def ready_project(root: Path, profile: dict | None = None) -> Path:
    project = create_project(root / "workspace", "Workflow State Test", None)
    if profile is not None:
        atomic_write_json(project / ".codex" / "routing_profile.json", profile)
    table = project / ".codex" / "03_codexchat对应表.json"

    def configure(data: dict) -> None:
        loaded_profile = load_json(project / ".codex" / "routing_profile.json") if profile is not None else {}
        for index, (name, chat) in enumerate(data["chats"].items(), 1):
            contract = loaded_profile.get(name, {})
            chat.update({
                "thread_id": f"thread-{index}",
                "full_access_verified": True,
                "actual_model": contract.get("model", chat["model"]),
                "actual_reasoning_effort": contract.get("reasoning_effort", chat["reasoning_effort"]),
                "model_verified": True,
            })

    mutate_json(table, configure)
    return project


class WorkflowStateTests(unittest.TestCase):
    def test_os_lock_serializes_competing_writers_and_survives_killed_holder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkpoint = root / "checkpoint.json"
            write_json(checkpoint, {"counter": 0})
            writer = (
                "from pathlib import Path; import sys; from workflow_state import mutate_json; "
                "p=Path(sys.argv[1]); n=int(sys.argv[2]); "
                "[mutate_json(p, lambda d: d.update(counter=d['counter']+1)) for _ in range(n)]"
            )
            env = dict(os.environ, PYTHONPATH=str(WORKFLOW_SCRIPTS), PYTHONDONTWRITEBYTECODE="1")
            processes = [
                subprocess.Popen([sys.executable, "-c", writer, str(checkpoint), "25"], env=env)
                for _ in range(4)
            ]
            self.assertEqual([process.wait(timeout=20) for process in processes], [0] * 4)
            state = load_json(checkpoint)
            self.assertEqual(state["counter"], 100)
            self.assertEqual(state["state_epoch"], 100)
            self.assertTrue(lock_path(checkpoint).exists())

            marker = root / "holder-ready"
            holder = (
                "from pathlib import Path\nimport sys, time\nfrom workflow_state import os_lock, lock_path\n"
                "p=Path(sys.argv[1]); marker=Path(sys.argv[2])\n"
                "with os_lock(lock_path(p)):\n    marker.write_text('locked')\n    time.sleep(60)\n"
            )
            lock_process = subprocess.Popen(
                [sys.executable, "-c", holder, str(checkpoint), str(marker)], env=env
            )
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "lock holder did not acquire the OS lock")
            lock_process.kill()
            lock_process.wait(timeout=10)
            mutate_json(checkpoint, lambda data: data.update(counter=data["counter"] + 1))
            self.assertEqual(load_json(checkpoint)["counter"], 101)
            self.assertTrue(lock_path(checkpoint).exists(), "lock file must persist after process exit")

    def test_submit_journal_replay_torn_line_and_corrupt_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "project"
            intent = record_submit_intent(
                project, stage="生成", task_id="task-1", input_revision="r1", artifact_digest="sha256:one"
            )
            replay = replay_submit_journal(project)
            self.assertEqual([item["intent_id"] for item in replay["needs_reconciliation"]], [intent["intent_id"]])
            record_submit_outcome(project, intent["intent_id"], "submitted")
            reconciled = record_submit_intent(project, stage="生成", task_id="task-2")
            reconcile_intent(project, reconciled["intent_id"], "not_submitted")
            self.assertEqual(len(replay_submit_journal(project)["needs_reconciliation"]), 0)
            journal = project / ".codex" / "submit-intents.jsonl"
            with journal.open("ab") as stream:
                stream.write(b'{"event":"intent","intent_id":"torn"')
                stream.flush()
                os.fsync(stream.fileno())
            replay = replay_submit_journal(project)
            self.assertTrue(replay["quarantined"])
            self.assertTrue(Path(replay["quarantined"]).is_file())
            self.assertEqual(replay["needs_reconciliation"], [])

            corrupt = Path(temporary) / "corrupt" / ".codex" / "submit-intents.jsonl"
            corrupt.parent.mkdir(parents=True)
            later = json.dumps({"event": "intent", "intent_id": "later"}).encode("utf-8") + b"\n"
            corrupt.write_bytes(b'{"event":"invalid"}\n' + later)
            with self.assertRaisesRegex(ValueError, "Corrupt submit journal prefix"):
                replay_submit_journal(corrupt)

    def test_revision_gates_busy_retry_lease_fences_and_routing_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            profile = {"提示词": {"model": "gpt-5.6-terra", "reasoning_effort": "medium"}}
            project = ready_project(Path(temporary), profile)
            profile_file = project / ".codex" / "routing_profile.json"
            self.assertLess(len(profile_file.read_text(encoding="utf-8").splitlines()), 40)
            _, revision = routing_profile(project, ("提示词", "生成"))

            def run(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(WORKFLOW_CLI), "--project-root", str(project), *args],
                    capture_output=True, text=True, encoding="utf-8",
                )

            request = run("request-approval", "--gate-id", "retry-gate", "--stage", "提示词审核",
                          "--summary", "review", "--input-revision", "r1",
                          "--artifact-digest", "sha256:one", "--batch-limit", "2")
            self.assertEqual(request.returncode, 0, request.stderr)
            approved = run("approve-gate", "--gate-id", "retry-gate", "--reviewer", "reviewer-1")
            self.assertEqual(approved.returncode, 0, approved.stderr)

            def occupy(data: dict) -> None:
                target = data["chats"]["提示词"]
                target["status"] = 1
                target["active_task"] = {"lease_id": "busy-lease", "lease_epoch": 1}

            mutate_json(project / ".codex" / "03_codexchat对应表.json", occupy)
            common = ("prepare-handoff", "--from-chat", "监控", "--to-chat", "提示词",
                      "--summary", "retry", "--require-approval", "retry-gate",
                      "--input-revision", "r1", "--artifact-digest", "sha256:one", "--batch-limit", "2")
            busy = run(*common)
            self.assertEqual(busy.returncode, 2)
            busy_result = json.loads(busy.stdout)
            retry_args = busy_result["retry_contract"]["arguments"]
            self.assertEqual(retry_args["require_approval"], ["retry-gate"])
            self.assertEqual(retry_args["input_revision"], "r1")
            self.assertEqual(retry_args["artifact_digest"], "sha256:one")
            self.assertEqual(retry_args["batch_limit"], 2)

            def release(data: dict) -> None:
                target = data["chats"]["提示词"]
                target["status"] = 0
                target["active_task"] = None

            mutate_json(project / ".codex" / "03_codexchat对应表.json", release)
            retried = run(*common)
            self.assertEqual(retried.returncode, 0, retried.stderr)
            dispatch = json.loads(retried.stdout)
            self.assertEqual(dispatch["model"], "gpt-5.6-terra")
            self.assertEqual(dispatch["routing_profile_revision"], revision)
            lease_id = dispatch["active_task"]["lease_id"]
            lease_epoch = dispatch["active_task"]["lease_epoch"]

            stale_epoch = run("complete", "--chat", "提示词", "--lease-id", lease_id,
                              "--expected-epoch", str(lease_epoch + 1))
            self.assertNotEqual(stale_epoch.returncode, 0)
            stale_reclaim = run("reclaim-lease", "--chat", "提示词", "--expected-lease-id", "stale",
                                "--reason", "stale request")
            self.assertNotEqual(stale_reclaim.returncode, 0)
            stale_epoch_reclaim = run("reclaim-lease", "--chat", "提示词", "--expected-lease-id", lease_id,
                                      "--expected-epoch", str(lease_epoch + 1), "--reason", "stale epoch")
            self.assertNotEqual(stale_epoch_reclaim.returncode, 0)
            reclaimed = run("reclaim-lease", "--chat", "提示词", "--expected-lease-id", lease_id,
                            "--expected-epoch", str(lease_epoch), "--reason", "test recovery")
            self.assertEqual(reclaimed.returncode, 0, reclaimed.stderr)

            invalid_request = run("request-approval", "--gate-id", "revision-gate", "--stage", "提示词审核",
                                  "--summary", "revision review", "--input-revision", "r1",
                                  "--artifact-digest", "sha256:one", "--batch-limit", "2")
            self.assertEqual(invalid_request.returncode, 0, invalid_request.stderr)
            self.assertEqual(run("approve-gate", "--gate-id", "revision-gate").returncode, 0)
            invalid = run("prepare-handoff", "--from-chat", "监控", "--to-chat", "提示词",
                          "--summary", "changed revision", "--require-approval", "revision-gate",
                          "--input-revision", "r2", "--artifact-digest", "sha256:one", "--batch-limit", "2")
            invalid_result = json.loads(invalid.stdout)
            self.assertEqual(invalid.returncode, 2)
            self.assertTrue(invalid_result["approval_invalidated"])
            self.assertEqual(load_json(project / ".codex" / "03_codexchat对应表.json")
                             ["approval_gates"]["revision-gate"]["status"], "invalidated")
            run("request-approval", "--gate-id", "batch-gate", "--stage", "提示词审核",
                "--summary", "batch review", "--input-revision", "r1",
                "--artifact-digest", "sha256:one", "--batch-limit", "2")
            run("approve-gate", "--gate-id", "batch-gate")
            over_limit = run("prepare-handoff", "--from-chat", "监控", "--to-chat", "提示词",
                             "--summary", "batch increase", "--require-approval", "batch-gate",
                             "--input-revision", "r1", "--artifact-digest", "sha256:one", "--batch-limit", "3")
            self.assertEqual(over_limit.returncode, 2)
            self.assertTrue(json.loads(over_limit.stdout)["approval_invalidated"])

            paid_missing = run("prepare-handoff", "--from-chat", "提示词", "--to-chat", "生成",
                               "--summary", "paid submit")
            self.assertEqual(paid_missing.returncode, 2)
            self.assertTrue(json.loads(paid_missing.stdout)["approval_required"])
            run("request-approval", "--gate-id", "paid-gate", "--stage", "生成提交审核",
                "--summary", "paid submit", "--input-revision", "r1", "--artifact-digest", "sha256:one",
                "--batch-limit", "2")
            run("approve-gate", "--gate-id", "paid-gate")
            paid = run("prepare-handoff", "--from-chat", "提示词", "--to-chat", "生成",
                       "--summary", "paid submit", "--require-approval", "paid-gate",
                       "--input-revision", "r1", "--artifact-digest", "sha256:one", "--batch-limit", "2")
            self.assertEqual(paid.returncode, 0, paid.stderr)
            intent_id = json.loads(paid.stdout)["active_task"]["submit_intent_id"]
            journal = replay_submit_journal(project)
            self.assertEqual(journal["needs_reconciliation"][0]["intent_id"], intent_id)

    def test_dashboard_repair_waits_for_checkpoint_os_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project = create_project(workspace, "Dashboard Lock Test", None)
            table = project / ".codex" / "03_codexchat对应表.json"
            mutate_json(table, lambda data: data["chats"]["提示词"].update(prompt_file="old-root/prompt.md"))
            atomic_write_json(workspace / "项目注册表.json", {"schema_version": 1, "projects": {
                project.name: {"project_root": str(project), "active": True}
            }})
            app = workspace / ".codex-dashboard" / "app"
            app.mkdir(parents=True)
            executable = app / "配音任务看板.exe"
            executable.write_bytes(b"test")
            atomic_write_json(app / "dashboard-config.json", {
                "schema_version": 2, "workspace_root": str(workspace),
                "app_mode": "desktop-exe", "copy_mode": "copy-only-no-overwrite",
            })
            wrapper = (
                "import sys; from pathlib import Path; import repair_dashboard as m; "
                "m.desktop_path=lambda: Path(sys.argv[1]); "
                "m.shortcut_target=lambda _: Path(sys.argv[2]); m.create_shortcut=lambda *a: None; "
                "sys.argv=['repair_dashboard.py','--workspace-root',sys.argv[3],'--repair',"
                "'--old-prefix','old-root','--new-prefix','new-root']; raise SystemExit(m.main())"
            )
            desktop = root / "desktop"
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(DASHBOARD_SCRIPTS), str(WORKFLOW_SCRIPTS))),
                       PYTHONDONTWRITEBYTECODE="1")
            with os_lock(lock_path(table)):
                repair = subprocess.Popen(
                    [sys.executable, "-c", wrapper, str(desktop), str(executable), str(workspace)],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                time.sleep(0.35)
                self.assertIsNone(repair.poll(), "dashboard repair should wait for the workflow lock")
                self.assertEqual(load_json(table)["chats"]["提示词"]["prompt_file"], "old-root/prompt.md")
            stdout, stderr = repair.communicate(timeout=15)
            self.assertEqual(repair.returncode, 0, stdout + stderr)
            updated = load_json(table)
            self.assertEqual(updated["chats"]["提示词"]["prompt_file"], "new-root/prompt.md")
            self.assertGreater(updated["state_epoch"], 1)


if __name__ == "__main__":
    unittest.main()

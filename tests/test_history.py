from __future__ import annotations

import os
import unittest

from tloom.adapter_main import run_worker
from tloom.errors import CoreError
from tests.helpers import drain, make_env, make_repo


class HistoryAndForkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)

    def test_retry_keeps_previous_attempt_files(self) -> None:
        task = self.core.submit_single(
            {
                "goal": "retry me",
                "worker": "mock",
                "repo": self.repo,
                "retry_policy": {"max_retries": 1},
            }
        )
        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], task["id"])
        first = self.core.prepare_dispatch(task["id"])
        first_dir = first["envelope"]["artifacts"]["dir"]
        self.core.apply_result(
            task["id"],
            {
                "status": "failed",
                "attempt": first["envelope"]["attempt"],
                "artifacts": first["envelope"]["artifacts"],
                "error": {"type": "agent-error", "message": "first failed"},
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")
        self.assertTrue(os.path.isfile(os.path.join(first_dir, "prompt.md")))
        drain(self.core, self.cfg)
        done = self.core.get_task(task["id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(done["attempts"]), 2)
        self.assertEqual(done["attempts"][0]["status"], "failed")
        self.assertEqual(done["attempts"][1]["status"], "completed")
        second_dir = done["attempts"][1]["artifact_dir"]
        self.assertNotEqual(first_dir, second_dir)
        self.assertTrue(os.path.isfile(os.path.join(first_dir, "log.txt")))
        self.assertTrue(os.path.isfile(os.path.join(second_dir, "log.txt")))
        self.assertEqual(done["artifacts"]["dir"], second_dir)
        first_attempt = self.core.get_attempt(task["id"], 1)
        second_attempt = self.core.get_attempt(task["id"], 2)
        self.assertIn("retry me", first_attempt["artifact_texts"]["prompt"])
        self.assertTrue(second_attempt["artifact_texts"]["log"])

    def test_fork_pins_source_commit_and_rejects_missing_commit(self) -> None:
        source = self.core.submit_single(
            {"goal": "source work", "worker": "mock", "repo": self.repo}
        )
        drain(self.core, self.cfg)
        finished = self.core.get_task(source["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertTrue(finished["output_commit"])
        forked = self.core.fork_task(source["id"], {"goal": "continue from source"})
        self.assertEqual(forked["forked_from_task_id"], source["id"])
        self.assertEqual(forked["forked_from_attempt"], finished["attempt"])
        self.assertEqual(forked["input_commit"], finished["output_commit"])
        self.assertEqual(forked["goal"], "continue from source")
        self.assertNotEqual(forked["id"], source["id"])
        source_after = self.core.get_task(source["id"])
        self.assertEqual(source_after["output_commit"], finished["output_commit"])
        self.assertEqual(source_after["artifacts"], finished["artifacts"])

        bare = self.core.submit_single({"goal": "no repo", "worker": "mock", "repo": ""})
        self.core.db.execute(
            "UPDATE tasks SET status='completed', output_commit=NULL WHERE id=?",
            (bare["id"],),
        )
        with self.assertRaises(CoreError):
            self.core.fork_task(bare["id"])

    def test_fork_requires_completed_source_and_named_attempt(self) -> None:
        source = self.core.submit_single(
            {
                "goal": "needs review",
                "worker": "mock",
                "repo": self.repo,
                "confirm_after": True,
                "confirm_before": True,
                "retry_policy": {"max_retries": 2},
            }
        )
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(source["id"])
        self.assertEqual(prepared["action"], "await")
        pending = self.core.list_approvals("pending")[0]
        self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "content_version": pending["content_version"],
            },
        )
        self.core.claim_one()
        envelope = self.core.prepare_dispatch(source["id"])["envelope"]
        result = run_worker("mock", envelope, self.cfg)
        result["attempt"] = envelope["attempt"]
        self.core.apply_result(source["id"], result)
        waiting = self.core.get_task(source["id"])
        self.assertEqual(waiting["status"], "awaiting-approval")
        self.assertEqual(waiting["attempts"][0]["status"], "awaiting-approval")
        with self.assertRaises(CoreError):
            self.core.fork_task(source["id"])
        review = next(item for item in waiting["approvals"] if item["status"] == "pending")
        self.core.decide_approval(
            review["approval_id"],
            {
                "decision": "rejected",
                "actor": "local-user",
                "content_version": review["content_version"],
            },
        )
        rejected = self.core.get_task(source["id"])
        self.assertEqual(rejected["status"], "cancelled")
        self.assertEqual(rejected["attempts"][0]["status"], "cancelled")
        with self.assertRaises(CoreError):
            self.core.fork_task(source["id"])

        done = self.core.submit_single(
            {
                "goal": "copy flags",
                "worker": "mock",
                "repo": self.repo,
                "confirm_after": True,
                "retry_policy": {"max_retries": 1},
            }
        )
        self.core.claim_one()
        envelope = self.core.prepare_dispatch(done["id"])["envelope"]
        result = run_worker("mock", envelope, self.cfg)
        result["attempt"] = envelope["attempt"]
        self.core.apply_result(done["id"], result)
        review = self.core.list_approvals("pending")[0]
        self.core.decide_approval(
            review["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "content_version": review["content_version"],
            },
        )
        finished = self.core.get_task(done["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["attempts"][0]["status"], "completed")
        with self.assertRaises(CoreError):
            self.core.fork_task(done["id"], {"attempt": 99})
        forked = self.core.fork_task(done["id"], {"attempt": finished["attempt"]})
        self.assertTrue(forked["confirm_after"])
        self.assertEqual(forked["retry_policy"], {"max_retries": 1})
        self.assertEqual(forked["forked_from_attempt"], finished["attempt"])

    def test_failed_check_marks_attempt_failed(self) -> None:
        task = self.core.submit_single(
            {
                "goal": "check fails",
                "worker": "mock",
                "repo": self.repo,
                "checks": ["false"],
            }
        )
        drain(self.core, self.cfg)
        failed = self.core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "check-failed")
        self.assertEqual(failed["attempts"][0]["status"], "failed")

    def test_during_approval_keeps_attempt_open(self) -> None:
        self.cfg["during_enabled_workers"] = ["mock"]
        task = self.core.submit_single({"goal": "during", "worker": "mock", "repo": self.repo})
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        self.core.apply_result(
            task["id"],
            {
                "status": "awaiting-approval",
                "attempt": 1,
                "approval_request": {"action": "permission", "summary": "need confirm"},
            },
        )
        waiting = self.core.get_task(task["id"])
        self.assertEqual(waiting["status"], "awaiting-approval")
        self.assertEqual(waiting["attempts"][0]["status"], "awaiting-approval")

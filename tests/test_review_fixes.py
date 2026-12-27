from __future__ import annotations

import os
import subprocess
import time
import unittest

from tloom.adapter_main import _resume_gated_action
from tloom.errors import CoreError
from tloom.worktree import git, prepare_worktree, worktree_paths
from tests.helpers import drain, make_env, make_repo


class ReviewFixTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)
        self.template = next(item for item in self.core.list_templates() if item["name"] == "软件开发")

    def _software_draft(self, mode: str = "per_step"):
        steps = []
        for step in self.template["steps"]:
            item = dict(step)
            item["worker"] = "mock"
            item["confirm_after"] = False
            item["acceptance"] = []
            item["checks"] = ["true"]
            steps.append(item)
        return self.core.create_draft(
            {
                "template_id": self.template["template_id"],
                "name": "review-run",
                "goal": "demo goal",
                "repo": self.repo,
                "base_ref": "main",
                "worktree_mode": mode,
                "steps": steps,
            }
        )

    def test_duplicate_id_is_core_error(self) -> None:
        self.core.submit_single({"id": "dup", "goal": "one", "worker": "mock"})
        with self.assertRaises(CoreError):
            self.core.submit_single({"id": "dup", "goal": "two", "worker": "mock"})

    def test_timeout_accepts_null_error(self) -> None:
        task = self.core.submit_single({"goal": "slow", "worker": "mock"})
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        self.core.apply_result(task["id"], {"status": "timeout", "error": None})
        self.assertEqual(self.core.get_task(task["id"])["status"], "timeout")

    def test_code_step_requires_output_commit(self) -> None:
        task = self.core.submit_single({"goal": "code", "worker": "mock", "repo": self.repo})
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        self.assertEqual(prepared["action"], "dispatch")
        self.core.apply_result(task["id"], {"status": "success", "output_commit": None})
        failed = self.core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "worktree-conflict")

    def test_expired_approval_is_reissued(self) -> None:
        task = self.core.submit_single(
            {"goal": "need confirm", "worker": "mock", "confirm_before": True, "repo": self.repo}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        first = self.core.list_approvals("pending")[0]
        self.core.db.execute(
            "UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
            (time.time() - 1, first["approval_id"]),
        )
        self.core.expire_approvals()
        waiting = self.core.get_task(task["id"])
        self.assertEqual(waiting["status"], "awaiting-approval")
        pending = self.core.list_approvals("pending")
        self.assertEqual(len(pending), 1)
        self.assertNotEqual(pending[0]["approval_id"], first["approval_id"])
        expired = self.core.get_task(task["id"])["approvals"]
        self.assertTrue(any(item["status"] == "expired" for item in expired))
        self.core.decide_approval(
            pending[0]["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": pending[0]["content_version"],
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")

    def test_after_approval_expiry_does_not_rerun(self) -> None:
        task = self.core.submit_single(
            {
                "goal": "review later",
                "worker": "mock",
                "confirm_after": True,
                "repo": "",
                "acceptance": [],
            }
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        self.core.apply_result(
            task["id"],
            {"status": "success", "output_commit": None, "acceptance_evidence": []},
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "awaiting-approval")
        first = self.core.list_approvals("pending")[0]
        self.assertEqual(first["timing"], "after")
        self.core.db.execute(
            "UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
            (time.time() - 1, first["approval_id"]),
        )
        self.core.expire_approvals()
        waiting = self.core.get_task(task["id"])
        self.assertEqual(waiting["status"], "awaiting-approval")
        pending = self.core.list_approvals("pending")[0]
        self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": pending["content_version"],
            },
        )
        done = self.core.get_task(task["id"])
        self.assertEqual(done["status"], "completed")

    def test_edit_keeps_non_code_steps(self) -> None:
        draft = self._software_draft()
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        analyze = next(task for task in run["tasks"] if task["step_key"] == "analyze")
        self.assertFalse(analyze["constraints"].get("code_step", True))
        steps = []
        for task in run["tasks"]:
            steps.append(
                {
                    "key": task["step_key"],
                    "name": task["step_name"],
                    "goal": "edited-review" if task["step_key"] == "review" else task["goal"],
                    "worker": "mock",
                    "confirm_before": task["confirm_before"],
                    "confirm_after": task["confirm_after"],
                    "code_step": task["constraints"].get("code_step", True),
                    "acceptance": [],
                    "checks": ["true"],
                }
            )
        edited = self.core.save_run(
            run["run_id"],
            {
                "revision": self.core.get_run(run["run_id"])["revision"],
                "goal": "changed goal",
                "steps": steps,
            },
        )
        analyze = next(task for task in edited["tasks"] if task["step_key"] == "analyze")
        design = next(task for task in edited["tasks"] if task["step_key"] == "design")
        review = next(task for task in edited["tasks"] if task["step_key"] == "review")
        self.assertFalse(analyze["constraints"].get("code_step", True))
        self.assertFalse(design["constraints"].get("code_step", True))
        self.assertIn("changed goal", review["goal"])
        self.assertEqual(review["goal"].count("本次目标："), 1)
        self.assertNotIn("本次目标：demo goal", review["goal"])

    def test_per_run_handoff_reuses_worktree(self) -> None:
        draft = self._software_draft("per_run")
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        drain(self.core, self.cfg)
        done = self.core.get_run(run["run_id"])
        self.assertEqual(done["status"], "completed")
        implement = next(task for task in done["tasks"] if task["step_key"] == "implement")
        review = next(task for task in done["tasks"] if task["step_key"] == "review")
        self.assertEqual(review["input_commit"], implement["output_commit"])
        win_wt, wsl_wt, branch = worktree_paths(
            self.cfg,
            {
                "repo": self.repo,
                "worktree_mode": "per_run",
                "parent": run["run_id"],
                "id": implement["id"],
            },
        )
        self.assertTrue(os.path.isdir(wsl_wt))
        self.assertEqual(branch, f"run/{run['run_id']}")
        self.assertEqual(git(wsl_wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), branch)
        self.assertTrue(win_wt.endswith(f"run-{run['run_id']}"))

    def test_worktree_refuses_silent_reset(self) -> None:
        start = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        envelope = {
            "id": "wt-1",
            "parent": "run-wt",
            "repo": self.repo,
            "worktree_mode": "per_run",
            "input_commit": start,
            "continued": False,
        }
        prepared = prepare_worktree(self.cfg, envelope)
        marker = os.path.join(prepared["wsl"], "extra.txt")
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("extra\n")
        subprocess.run(["git", "-C", prepared["wsl"], "add", "extra.txt"], check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-C",
                prepared["wsl"],
                "-c",
                "user.name=tloom",
                "-c",
                "user.email=tloom@local",
                "commit",
                "-m",
                "extra",
            ],
            check=True,
            capture_output=True,
        )
        with self.assertRaises(CoreError):
            prepare_worktree(self.cfg, envelope)
        resumed = prepare_worktree(self.cfg, {**envelope, "continued": True})
        self.assertNotEqual(resumed["head"], start)

    def test_unknown_resume_fails_closed(self) -> None:
        result = _resume_gated_action(
            {"id": "t-resume", "resume": {"action": "start"}, "input_commit": "abc"},
            None,
            os.path.join(self.root, "artifacts-resume"),
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["type"], "permission-denied")


if __name__ == "__main__":
    unittest.main()

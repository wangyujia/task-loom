from __future__ import annotations

import os
import subprocess
import time
import unittest
from unittest import mock

from tloom.adapter_main import run_worker
from tloom.dispatch import run_checks
from tloom.errors import CoreError
from tloom.scheduler import Scheduler
from tloom.worktree import git
from tests.helpers import drain, make_env, make_repo


def commit_file(repo: str, name: str, content: str, message: str) -> str:
    with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
        fh.write(content)
    git(repo, "add", name)
    git(repo, "-c", "user.name=tloom", "-c", "user.email=tloom@local", "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


class AcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)
        self.template = next(item for item in self.core.list_templates() if item["name"] == "软件开发")

    def _draft(self, acceptance=None, checks=None):
        steps = []
        for step in self.template["steps"]:
            item = dict(step)
            item["worker"] = "mock"
            item["confirm_after"] = False
            item["acceptance"] = [] if acceptance is None else list(acceptance)
            item["checks"] = ["true"] if checks is None else list(checks)
            steps.append(item)
        return self.core.create_draft(
            {
                "template_id": self.template["template_id"],
                "name": "acceptance-run",
                "goal": "demo goal",
                "repo": self.repo,
                "base_ref": "main",
                "steps": steps,
            }
        )

    # --- D1: 每步至少一条可判定验收项 ---

    def test_template_rejects_step_without_acceptance_or_checks(self) -> None:
        with self.assertRaises(CoreError):
            self.core.create_template(
                {
                    "name": "bad",
                    "steps": [
                        {"key": "s1", "name": "步骤", "goal": "g", "worker": "mock"}
                    ],
                }
            )
        with self.assertRaises(CoreError):
            self.core.create_template(
                {
                    "name": "blank",
                    "steps": [
                        {
                            "key": "s1",
                            "name": "步骤",
                            "goal": "g",
                            "worker": "mock",
                            "acceptance": ["  "],
                            "checks": ["  ", {"command": ""}],
                        }
                    ],
                }
            )
        with_checks = self.core.create_template(
            {
                "name": "with-checks",
                "steps": [
                    {
                        "key": "s1",
                        "name": "步骤",
                        "goal": "g",
                        "worker": "mock",
                        "checks": ["true"],
                    }
                ],
            }
        )
        self.assertEqual(with_checks["steps"][0]["checks"], ["true"])
        with_acceptance = self.core.create_template(
            {
                "name": "with-acceptance",
                "steps": [
                    {
                        "key": "s1",
                        "name": "步骤",
                        "goal": "g",
                        "worker": "mock",
                        "acceptance": ["产物可复查"],
                    }
                ],
            }
        )
        self.assertEqual(with_acceptance["steps"][0]["acceptance"], ["产物可复查"])

    def test_draft_and_save_reject_empty_acceptance(self) -> None:
        bad_steps = []
        for step in self.template["steps"]:
            item = dict(step)
            item["worker"] = "mock"
            item["acceptance"] = []
            item["checks"] = []
            bad_steps.append(item)
        with self.assertRaises(CoreError):
            self.core.create_draft(
                {
                    "template_id": self.template["template_id"],
                    "goal": "demo goal",
                    "repo": self.repo,
                    "base_ref": "main",
                    "steps": bad_steps,
                }
            )
        draft = self._draft()
        cleared = [{**step, "acceptance": [], "checks": []} for step in draft["steps"]]
        with self.assertRaises(CoreError):
            self.core.save_run(
                draft["run_id"],
                {"revision": draft["revision"], "goal": "demo goal", "steps": cleared},
            )
        kept = self.core.get_run(draft["run_id"])
        self.assertTrue(all(step["acceptance"] or step["checks"] for step in kept["steps"]))

    def test_started_run_edit_rejects_empty_acceptance(self) -> None:
        draft = self._draft()
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        self.core.claim_one()
        edited = []
        for task in run["tasks"]:
            step = {
                "key": task["step_key"],
                "name": task["step_name"],
                "goal": task["goal"],
                "worker": "mock",
                "confirm_before": task["confirm_before"],
                "confirm_after": task["confirm_after"],
                "code_step": task["constraints"].get("code_step", True),
                "acceptance": task["acceptance"],
                "checks": task["checks"],
            }
            if task["step_key"] == "verify":
                step["acceptance"] = []
                step["checks"] = []
            edited.append(step)
        with self.assertRaises(CoreError):
            self.core.save_run(
                run["run_id"],
                {
                    "revision": self.core.get_run(run["run_id"])["revision"],
                    "goal": run["goal"],
                    "steps": edited,
                },
            )

    # --- D1: checks 由核心在 output_commit 的干净检出上执行 ---

    def test_run_checks_uses_clean_checkout_of_output_commit(self) -> None:
        first = commit_file(self.repo, "a.txt", "one\n", "add a")
        commit_file(self.repo, "b.txt", "two\n", "add b")
        dirty = os.path.join(self.root, "dirty-worktree")
        os.makedirs(dirty)
        with open(os.path.join(dirty, "junk.txt"), "w", encoding="utf-8") as fh:
            fh.write("junk\n")
        with open(os.path.join(dirty, "b.txt"), "w", encoding="utf-8") as fh:
            fh.write("stale\n")
        command = "test -f a.txt && test ! -f b.txt && test ! -f junk.txt && test -z \"$(git status --porcelain)\""
        evidence = run_checks(
            {"checks": [command], "repo": self.repo},
            dirty,
            repo=self.repo,
            commit=first,
            timeout=30,
        )
        self.assertEqual(len(evidence), 1)
        self.assertTrue(evidence[0]["ok"], evidence[0]["output"])
        listed = subprocess.run(
            ["git", "-C", self.repo, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout
        self.assertNotIn("tloom-check-", listed)

    def test_run_checks_checkout_failure_fails_closed(self) -> None:
        evidence = run_checks(
            {"checks": ["true"], "repo": self.repo},
            None,
            repo=self.repo,
            commit="0" * 40,
            timeout=10,
        )
        self.assertEqual(len(evidence), 1)
        self.assertFalse(evidence[0]["ok"])
        self.assertIn("无法检出", evidence[0]["output"])

    def test_check_timeout_default_and_end_to_end(self) -> None:
        self.assertEqual(self.cfg["check_timeout_seconds"], 60)
        started = time.time()
        evidence = run_checks(
            {"checks": ["sleep 5"], "repo": self.repo},
            self.repo,
            timeout=0.3,
        )
        elapsed = time.time() - started
        self.assertFalse(evidence[0]["ok"])
        self.assertIn("检查超时", evidence[0]["output"])
        self.assertLess(elapsed, 3)

        self.cfg["check_timeout_seconds"] = 0.3
        task = self.core.submit_single(
            {"goal": "slow check", "worker": "mock", "repo": self.repo, "checks": ["sleep 5"]}
        )
        started = time.time()
        drain(self.core, self.cfg)
        elapsed = time.time() - started
        failed = self.core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "check-failed")
        self.assertLess(elapsed, 4)

    def test_scheduler_runs_checks_and_adapter_does_not_self_report(self) -> None:
        task = self.core.submit_single(
            {
                "id": "chk-pass",
                "goal": "check pass",
                "worker": "mock",
                "repo": self.repo,
                "checks": ["test -f .tloom-chk-pass.txt"],
            }
        )
        self.core.claim_one()
        envelope = self.core.prepare_dispatch(task["id"])["envelope"]
        adapter_result = run_worker("mock", envelope, self.cfg)
        self.assertEqual(adapter_result["acceptance_evidence"], [])
        self.assertTrue(adapter_result["output_commit"])
        self.core.apply_result(task["id"], {**adapter_result, "attempt": envelope["attempt"]})
        direct = self.core.get_task(task["id"])
        self.assertEqual(direct["status"], "failed")
        self.assertEqual(direct["error_type"], "check-failed")

        second = self.core.submit_single(
            {
                "id": "chk-pass-2",
                "goal": "check pass by scheduler",
                "worker": "mock",
                "repo": self.repo,
                "checks": ["test -f .tloom-chk-pass-2.txt"],
            }
        )
        drain(self.core, self.cfg)
        done = self.core.get_task(second["id"])
        self.assertEqual(done["status"], "completed")
        evidence = (done["result"] or {}).get("acceptance_evidence") or []
        self.assertEqual(len(evidence), 1)
        self.assertTrue(evidence[0]["ok"], evidence[0]["output"])

    def test_scheduler_ignores_forged_adapter_evidence(self) -> None:
        task = self.core.submit_single(
            {
                "id": "chk-forged",
                "goal": "forged evidence",
                "worker": "mock",
                "repo": self.repo,
                "checks": ["false"],
            }
        )
        self.core.claim_one()
        envelope = self.core.prepare_dispatch(task["id"])["envelope"]
        forged = {
            "status": "success",
            "exit_code": 0,
            "artifacts": {},
            "output_commit": envelope["input_commit"],
            "approval_request": None,
            "acceptance_evidence": [{"check": "false", "ok": True, "output": "fake"}],
            "error": None,
        }
        scheduler = Scheduler(self.core, self.cfg)
        try:
            with mock.patch("tloom.scheduler.dispatch", return_value=forged):
                scheduler._run_one(task["id"], envelope, 30)
        finally:
            scheduler._pool.shutdown(wait=True)
        failed = self.core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "check-failed")
        self.assertEqual(
            (failed["result"] or {})["acceptance_evidence"][0]["ok"], False
        )


if __name__ == "__main__":
    unittest.main()

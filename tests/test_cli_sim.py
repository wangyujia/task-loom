from __future__ import annotations

import os
import time
import unittest

from tloom.scheduler import Scheduler
from tloom.worktree import worktree_paths
from tests.helpers import drain, make_env, make_repo


class SimulatedCliTest(unittest.TestCase):
    def _env(self, **overrides):
        core, cfg, root = make_env(adapter_mode="cli", simulate_cli=True, **overrides)
        repo = make_repo(root)
        return core, cfg, root, repo

    def _wait_for(self, core, cfg, predicate, timeout: float = 25.0) -> None:
        scheduler = Scheduler(core, cfg)
        deadline = time.time() + timeout
        try:
            while True:
                scheduler.tick()
                if predicate():
                    return
                if time.time() > deadline:
                    raise AssertionError("scheduler condition not reached")
                time.sleep(0.05)
        finally:
            scheduler._pool.shutdown(wait=False)

    def test_simulated_workers_finish_code_step_with_expected_flags(self) -> None:
        for worker in ("grok", "agy", "codebuddy", "hermes"):
            with self.subTest(worker=worker):
                core, cfg, _root, repo = self._env()
                task = core.submit_single(
                    {
                        "goal": "sim:check-flags 完成任务",
                        "worker": worker,
                        "repo": repo,
                        "checks": [f"test -f sim_{worker}.txt"],
                        "acceptance": ["文件存在"],
                    }
                )
                drain(core, cfg)
                done = core.get_task(task["id"])
                self.assertEqual(done["status"], "completed", done.get("error_message"))
                self.assertIsNotNone(done["output_commit"])
                self.assertNotEqual(done["output_commit"], done["input_commit"])
                texts = core.get_attempt(task["id"], 1)["artifact_texts"]
                self.assertIn(f"模拟 {worker} 完成", texts["summary"])
                self.assertIn(f"sim_{worker}.txt", texts["diff"])
                if worker in {"grok", "codebuddy"}:
                    self.assertIn('"result"', texts["log"])
                    self.assertNotIn('"result"', texts["summary"])
                else:
                    self.assertNotIn('{"result"', texts["log"])

    def test_simulated_cli_error_classification(self) -> None:
        cases = [
            ("sim:auth 测试", "grok", "auth-failed"),
            ("sim:denied 测试", "grok", "permission-denied"),
            ("sim:fail 测试", "grok", "agent-error"),
            ("sim:auth 测试", "agy", "auth-failed"),
        ]
        for goal, worker, expected in cases:
            with self.subTest(goal=goal, worker=worker):
                core, cfg, _root, repo = self._env()
                task = core.submit_single(
                    {
                        "goal": goal,
                        "worker": worker,
                        "repo": repo,
                        "acceptance": ["不会完成"],
                    }
                )
                drain(core, cfg)
                failed = core.get_task(task["id"])
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["error_type"], expected)

    def test_during_approval_resume_context(self) -> None:
        core, cfg, _root, repo = self._env(during_enabled_workers=["grok"])
        task = core.submit_single(
            {
                "goal": "sim:during:install-deps 演练",
                "worker": "grok",
                "repo": repo,
                "checks": ["test -f sim_action_install-deps.txt"],
                "acceptance": ["安装完成"],
            }
        )
        self._wait_for(
            core, cfg, lambda: core.get_task(task["id"])["status"] == "awaiting-approval"
        )
        waiting = core.get_task(task["id"])
        self.assertEqual(waiting["attempts"][0]["status"], "awaiting-approval")
        approval = next(item for item in waiting["approvals"] if item["timing"] == "during")
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(approval["action"], "install-deps")
        self.assertIsNone(waiting["output_commit"])
        _, wt_wsl, _ = worktree_paths(
            cfg, {"repo": repo, "id": task["id"], "worktree_mode": "per_step"}
        )
        action_path = os.path.join(wt_wsl, "sim_action_install-deps.txt")
        self.assertFalse(os.path.exists(action_path))

        core.decide_approval(
            approval["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": approval["content_version"],
            },
        )
        self._wait_for(core, cfg, lambda: core.get_task(task["id"])["status"] == "completed")
        done = core.get_task(task["id"])
        self.assertEqual(done["attempt"], 2)
        prompt = core.get_attempt(task["id"], 2)["artifact_texts"]["prompt"]
        self.assertIn(approval["approval_id"], prompt)
        self.assertIn(approval["content_version"], prompt)
        self.assertIn("已批准动作: install-deps", prompt)
        self.assertIn("要求幂等", prompt)
        self.assertIn("上次进度", prompt)
        self.assertTrue(os.path.isfile(action_path))

    def test_during_requires_enabled_worker(self) -> None:
        core, cfg, _root, repo = self._env()
        task = core.submit_single(
            {
                "goal": "sim:during:install-deps 测试",
                "worker": "grok",
                "repo": repo,
                "acceptance": ["不会完成"],
            }
        )
        drain(core, cfg)
        failed = core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "permission-denied")
        self.assertIn("未对 grok 开启", failed["error_message"])
        self.assertEqual(failed["approvals"], [])

    def test_during_push_rejected_when_push_forbidden(self) -> None:
        core, cfg, _root, repo = self._env(during_enabled_workers=["grok"])
        task = core.submit_single(
            {
                "goal": "sim:during:push 测试",
                "worker": "grok",
                "repo": repo,
                "acceptance": ["不会完成"],
            }
        )
        drain(core, cfg)
        failed = core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "permission-denied")
        self.assertIn("forbidden", failed["error_message"])
        self.assertEqual(failed["approvals"], [])

    def test_push_resume_always_denied(self) -> None:
        core, cfg, _root, repo = self._env(during_enabled_workers=["grok"])
        task = core.submit_single(
            {
                "goal": "sim:during:push 测试",
                "worker": "grok",
                "repo": repo,
                "acceptance": ["不会完成"],
                "constraints": {"push": "approval-required", "timeout_minutes": 5},
            }
        )
        drain(core, cfg)
        failed = core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "permission-denied")
        self.assertIn("push", failed["error_message"])
        self.assertEqual(failed["attempt"], 2)
        self.assertEqual(len(failed["approvals"]), 1)
        self.assertEqual(failed["approvals"][0]["status"], "approved")


if __name__ == "__main__":
    unittest.main()

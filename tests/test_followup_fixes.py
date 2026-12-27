from __future__ import annotations

import os
import time
import unittest
from unittest.mock import patch

from tloom.adapter_main import _find_cli, build_prompt, run_worker
from tloom.errors import CoreError
from tloom.feishu import FeishuConnector
from tloom.scheduler import Scheduler
from tests.helpers import drain, make_env, make_repo


class FollowupFixTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)
        self.template = next(item for item in self.core.list_templates() if item["name"] == "软件开发")

    def test_start_rejects_missing_repo_invalid_mode_and_empty_goal(self) -> None:
        with self.assertRaises(CoreError):
            self.core.create_draft({"goal": "g", "repo": self.repo})
        with self.assertRaises(CoreError):
            self.core.create_draft(
                {
                    "template_id": self.template["template_id"],
                    "goal": "g",
                    "repo": self.repo,
                    "worktree_mode": "shared",
                }
            )
        missing = self.core.create_draft(
            {
                "template_id": self.template["template_id"],
                "goal": "g",
                "repo": os.path.join(self.root, "no-such-repo"),
            }
        )
        with self.assertRaises(CoreError):
            self.core.start_run(missing["run_id"], {"revision": missing["revision"]})
        empty = self.core.create_draft(
            {"template_id": self.template["template_id"], "repo": self.repo}
        )
        with self.assertRaises(CoreError):
            self.core.start_run(empty["run_id"], {"revision": empty["revision"]})
        draft = self.core.create_draft(
            {"template_id": self.template["template_id"], "goal": "g", "repo": self.repo}
        )
        with self.assertRaises(CoreError):
            self.core.start_run(draft["run_id"], {})

    def test_template_timeout_is_clamped(self) -> None:
        tpl = self.core.create_template(
            {
                "name": "wide",
                "steps": [
                    {
                        "key": "a",
                        "name": "a",
                        "goal": "a",
                        "worker": "mock",
                        "acceptance": ["可复查"],
                        "constraints": {"timeout_minutes": 999},
                    }
                ],
            }
        )
        self.assertEqual(tpl["steps"][0]["constraints"]["timeout_minutes"], 180)

    def test_expired_decide_commits_and_reissues(self) -> None:
        task = self.core.submit_single(
            {"goal": "c", "worker": "mock", "confirm_before": True, "repo": ""}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        first = self.core.list_approvals("pending")[0]
        self.core.db.execute(
            "UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
            (time.time() - 1, first["approval_id"]),
        )
        with self.assertRaises(CoreError):
            self.core.decide_approval(
                first["approval_id"],
                {
                    "decision": "approved",
                    "actor": "local-user",
                    "source": "client",
                    "content_version": first["content_version"],
                },
            )
        expired = self.core.get_approval(first["approval_id"])
        self.assertEqual(expired["status"], "expired")
        pending = self.core.list_approvals("pending")
        self.assertEqual(len(pending), 1)
        self.assertNotEqual(pending[0]["approval_id"], first["approval_id"])
        with self.assertRaises(CoreError):
            self.core.decide_approval(
                first["approval_id"],
                {
                    "decision": "approved",
                    "actor": "local-user",
                    "source": "client",
                    "content_version": first["content_version"],
                },
            )

    def test_decide_requires_content_version(self) -> None:
        task = self.core.submit_single(
            {"goal": "need", "worker": "mock", "confirm_before": True, "repo": ""}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        pending = self.core.list_approvals("pending")[0]
        with self.assertRaises(CoreError):
            self.core.decide_approval(
                pending["approval_id"],
                {"decision": "approved", "actor": "local-user", "source": "client"},
            )

    def test_stale_attempt_result_is_ignored(self) -> None:
        task = self.core.submit_single({"goal": "stale", "worker": "mock", "repo": ""})
        self.core.claim_one()
        first = self.core.prepare_dispatch(task["id"])
        old_attempt = first["envelope"]["attempt"]
        self.core.db.execute(
            "UPDATE tasks SET leased_until = ? WHERE id = ?",
            (time.time() - 1, task["id"]),
        )
        self.core.recover_leases()
        self.core.claim_one()
        second = self.core.prepare_dispatch(task["id"])
        self.assertGreater(second["envelope"]["attempt"], old_attempt)
        self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "attempt": old_attempt,
                "output_commit": None,
                "acceptance_evidence": [],
                "artifacts": {"log": "attempt-1"},
            },
        )
        current = self.core.get_task(task["id"])
        self.assertEqual(current["status"], "running")
        self.assertNotEqual((current.get("artifacts") or {}).get("log"), "attempt-1")

    def test_live_recover_skips_inflight(self) -> None:
        self.cfg["lease_seconds"] = 0.4
        self.core.cfg["lease_seconds"] = 0.4
        task = self.core.submit_single({"goal": "slow", "worker": "mock", "repo": ""})
        sched = Scheduler(self.core, self.cfg)
        calls = {"n": 0}

        def slow_dispatch(envelope, cfg, timeout_seconds, cancel_event=None):
            calls["n"] += 1
            time.sleep(1.0)
            return {
                "status": "success",
                "output_commit": None,
                "acceptance_evidence": [],
                "artifacts": {"n": calls["n"]},
            }

        with patch("tloom.scheduler.dispatch", side_effect=slow_dispatch):
            sched.tick()
            time.sleep(0.6)
            self.core.db.execute(
                "UPDATE tasks SET leased_until = ? WHERE id = ?",
                (time.time() - 1, task["id"]),
            )
            sched.tick()
            time.sleep(1.2)
            sched._reap()
        self.assertEqual(calls["n"], 1)
        self.assertEqual(self.core.get_task(task["id"])["status"], "completed")
        sched._pool.shutdown(wait=True)

    def test_started_acceptance_edit_is_rejected(self) -> None:
        steps = []
        for step in self.template["steps"]:
            item = dict(step)
            item["worker"] = "mock"
            steps.append(item)
        draft = self.core.create_draft(
            {
                "template_id": self.template["template_id"],
                "goal": "g",
                "repo": self.repo,
                "steps": steps,
            }
        )
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        self.core.claim_one()
        edited = []
        for task in run["tasks"]:
            edited.append(
                {
                    "key": task["step_key"],
                    "name": task["step_name"],
                    "goal": task["goal"],
                    "worker": "mock",
                    "confirm_before": task["confirm_before"],
                    "confirm_after": task["confirm_after"],
                    "code_step": task["constraints"].get("code_step", True),
                    "acceptance": ["changed-acceptance"]
                    if task["step_key"] == "analyze"
                    else task["acceptance"],
                }
            )
        with self.assertRaises(CoreError):
            self.core.save_run(
                run["run_id"],
                {
                    "revision": self.core.get_run(run["run_id"])["revision"],
                    "goal": run["goal"],
                    "steps": edited,
                },
            )

    def test_non_code_prompt_mentions_repo(self) -> None:
        prompt = build_prompt(
            {
                "id": "a1",
                "goal": "阅读仓库",
                "repo": self.repo,
                "input_commit": "abc",
                "acceptance": [],
            },
            None,
        )
        self.assertIn(self.repo, prompt)

    def test_mock_resume_fails_closed(self) -> None:
        result = run_worker(
            "mock",
            {
                "id": "resume-mock",
                "goal": "g",
                "repo": self.repo,
                "worker": "mock",
                "constraints": {"code_step": False, "timeout_minutes": 1},
                "resume": {"action": "permission", "approval_id": "appr_x"},
                "input_commit": None,
                "parent": None,
            },
            self.cfg,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["type"], "permission-denied")

    def test_missing_cli_is_cli_unavailable(self) -> None:
        found = _find_cli("grok")
        self.assertIsNone(found)
        result = run_worker(
            "grok",
            {
                "id": "no-cli",
                "goal": "g",
                "repo": self.repo,
                "worker": "grok",
                "constraints": {"code_step": False, "timeout_minutes": 1},
                "input_commit": None,
                "parent": None,
            },
            self.cfg,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["type"], "cli-unavailable")

    def test_feishu_failed_decide_can_retry(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        task = self.core.submit_single(
            {"goal": "need", "worker": "mock", "confirm_before": True, "repo": ""}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        pending = self.core.list_approvals("pending")[0]
        self.core.db.execute(
            "UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
            (time.time() - 1, pending["approval_id"]),
        )
        payload = {
            "message_id": "m-exp",
            "text": "同意 " + pending["approval_id"],
            "sender": "u1",
            "session_id": "s1",
        }
        with self.assertRaises(CoreError):
            feishu.handle_event(payload)
        self.core.expire_approvals()
        fresh = self.core.list_approvals("pending")[0]
        retry = feishu.handle_event(
            {
                "message_id": "m-exp",
                "text": "同意 " + fresh["approval_id"] + " " + fresh["content_version"],
                "sender": "u1",
                "session_id": "s1",
            }
        )
        self.assertTrue(retry["ok"])
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")

    def test_feishu_approve_binds_content_version(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        task = self.core.submit_single(
            {"goal": "need2", "worker": "mock", "confirm_before": True, "repo": ""}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        pending = self.core.list_approvals("pending")[0]
        result = feishu.handle_event(
            {
                "message_id": "m-ok",
                "text": "同意 " + pending["approval_id"],
                "sender": "u1",
                "session_id": "s1",
            }
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["approval"]["content_version"], pending["content_version"])
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")

    def test_list_single_tasks(self) -> None:
        task = self.core.submit_single({"goal": "solo", "worker": "mock", "repo": ""})
        singles = self.core.list_tasks(singles_only=True)
        self.assertEqual(singles[0]["id"], task["id"])

    def test_software_run_still_completes(self) -> None:
        steps = []
        for step in self.template["steps"]:
            item = dict(step)
            item["worker"] = "mock"
            item["confirm_after"] = False
            item["acceptance"] = []
            item["checks"] = ["true"]
            steps.append(item)
        draft = self.core.create_draft(
            {
                "template_id": self.template["template_id"],
                "goal": "demo goal",
                "repo": self.repo,
                "base_ref": "main",
                "steps": steps,
            }
        )
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        drain(self.core, self.cfg)
        done = self.core.get_run(run["run_id"])
        self.assertEqual(done["status"], "completed")


if __name__ == "__main__":
    unittest.main()

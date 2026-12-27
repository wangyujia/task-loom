from __future__ import annotations

import unittest

from tloom.errors import CoreError
from tests.helpers import drain, make_env, make_repo


class WorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)
        self.template = next(item for item in self.core.list_templates() if item["name"] == "软件开发")

    def _draft(self, name: str = "run-a"):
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
                "name": name,
                "goal": "demo goal",
                "repo": self.repo,
                "base_ref": "main",
                "steps": steps,
            }
        )

    def test_draft_isolation_and_start_once(self) -> None:
        a = self._draft("a")
        b = self._draft("b")
        self.core.save_run(
            a["run_id"],
            {
                "revision": a["revision"],
                "goal": "changed",
                "steps": a["steps"],
            },
        )
        fresh_b = self.core.get_run(b["run_id"])
        self.assertEqual(fresh_b["goal"], "demo goal")
        started = self.core.start_run(a["run_id"], {"revision": self.core.get_run(a["run_id"])["revision"]})
        again = self.core.start_run(a["run_id"])
        self.assertEqual(len(started["tasks"]), 5)
        self.assertEqual(len(again["tasks"]), 5)
        self.assertEqual(started["status"], "running")

    def test_edit_lock_after_claim(self) -> None:
        draft = self._draft()
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        claimed = self.core.claim_one()
        self.assertIsNotNone(claimed)
        steps = []
        for task in run["tasks"]:
            steps.append(
                {
                    "key": task["step_key"],
                    "name": task["step_name"],
                    "goal": "edited" if task["step_key"] == "review" else task["goal"],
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
            {"revision": self.core.get_run(run["run_id"])["revision"], "steps": steps, "goal": run["goal"]},
        )
        review = next(task for task in edited["tasks"] if task["step_key"] == "review")
        self.assertIn("edited", review["goal"])
        first = edited["tasks"][0]
        steps[0]["goal"] = "cannot"
        with self.assertRaises(CoreError):
            self.core.save_run(
                run["run_id"],
                {
                    "revision": edited["revision"],
                    "steps": steps,
                    "goal": run["goal"],
                },
            )
        self.assertEqual(first["first_claimed_at"] is not None or claimed["id"] == first["id"], True)

    def test_software_run_and_handoff(self) -> None:
        draft = self._draft()
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        drain(self.core, self.cfg)
        done = self.core.get_run(run["run_id"])
        self.assertEqual(done["status"], "completed")
        implement = next(task for task in done["tasks"] if task["step_key"] == "implement")
        review = next(task for task in done["tasks"] if task["step_key"] == "review")
        self.assertTrue(implement["output_commit"])
        self.assertEqual(review["input_commit"], implement["output_commit"])
        self.assertNotEqual(implement["id"], review["id"])

    def test_approval_first_decision_wins(self) -> None:
        task = self.core.submit_single(
            {"goal": "need confirm", "worker": "mock", "confirm_before": True, "repo": self.repo}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        pending = self.core.list_approvals("pending")[0]
        first = self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": pending["content_version"],
            },
        )
        second = self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "rejected",
                "actor": "feishu-user",
                "source": "feishu",
                "content_version": pending["content_version"],
            },
        )
        self.assertEqual(first["status"], "approved")
        self.assertEqual(second["status"], "approved")
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")

    def test_feishu_dedup(self) -> None:
        from tloom.feishu import FeishuConnector

        feishu = FeishuConnector(self.core, self.cfg)
        payload = {"message_id": "m1", "text": "做一件事", "sender": "u1", "session_id": "s1"}
        first = feishu.handle_event(payload)
        second = feishu.handle_event(payload)
        self.assertTrue(first["ok"])
        self.assertTrue(second.get("deduped"))


if __name__ == "__main__":
    unittest.main()

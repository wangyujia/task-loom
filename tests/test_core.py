from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest

from task_loom.errors import CoreError
from tests.helpers import make_env


class CoreStateMachineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()

    def test_claim_once_and_lease_recovery(self) -> None:
        task = self.core.submit_single({"goal": "one", "worker": "mock", "repo": ""})
        first = self.core.claim_one()
        second = self.core.claim_one()
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(first["id"], task["id"])
        self.core.db.execute(
            "UPDATE tasks SET leased_until = ? WHERE id = ?",
            (time.time() - 1, task["id"]),
        )
        recovered = self.core.recover_leases()
        self.assertEqual(recovered, [task["id"]])
        again = self.core.get_task(task["id"])
        self.assertEqual(again["status"], "ready")
        self.assertIsNotNone(again["first_claimed_at"])

    def test_lease_exhausted_becomes_failed(self) -> None:
        task = self.core.submit_single({"goal": "crash", "worker": "mock"})
        self.cfg["lease_recovery_limit"] = 1
        self.core.claim_one()
        self.core.db.execute(
            "UPDATE tasks SET leased_until = ?, lease_recovery_count = 1 WHERE id = ?",
            (time.time() - 1, task["id"]),
        )
        self.core.recover_leases()
        self.assertEqual(self.core.get_task(task["id"])["status"], "failed")

    def test_max_concurrent_and_awaiting_does_not_count(self) -> None:
        self.cfg["max_concurrent"] = 1
        a = self.core.submit_single({"goal": "a", "worker": "mock", "confirm_before": True})
        b = self.core.submit_single({"goal": "b", "worker": "mock"})
        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], a["id"])
        self.core.prepare_dispatch(a["id"])
        self.assertEqual(self.core.get_task(a["id"])["status"], "awaiting-approval")
        nxt = self.core.claim_one()
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["id"], b["id"])

    def test_dependency_wait_cascade_and_insert_rules(self) -> None:
        first = self.core.submit_single({"id": "t1", "goal": "first", "worker": "mock"})
        second = self.core.submit_single(
            {"id": "t2", "goal": "second", "worker": "mock", "depends_on": ["t1"]}
        )
        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], first["id"])
        self.assertEqual(self.core.get_task(second["id"])["status"], "ready")
        self.core.prepare_dispatch(first["id"])
        self.core.apply_result(
            first["id"],
            {"status": "failed", "error": {"type": "agent-error", "message": "boom"}},
        )
        self.assertEqual(self.core.get_task(first["id"])["status"], "failed")
        failed = self.core.get_task(second["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "dependency-failed")

        late = self.core.submit_single(
            {"id": "t3", "goal": "late", "worker": "mock", "depends_on": ["t1"]}
        )
        self.assertEqual(late["status"], "failed")
        with self.assertRaises(CoreError):
            self.core.submit_single(
                {"id": "t4", "goal": "missing", "worker": "mock", "depends_on": ["nope"]}
            )
        self.core.submit_single({"id": "c1", "goal": "c1", "worker": "mock", "depends_on": []})
        self.core.submit_single({"id": "c2", "goal": "c2", "worker": "mock", "depends_on": ["c1"]})
        with self.assertRaises(CoreError):
            self.core.submit_single(
                {"id": "c1", "goal": "cycle", "worker": "mock", "depends_on": ["c2"]}
            )

    def test_retry_timeout_and_failed_are_distinct(self) -> None:
        retry = self.core.submit_single(
            {
                "goal": "retry",
                "worker": "mock",
                "retry_policy": {"max_retries": 1},
            }
        )
        self.core.claim_one()
        self.core.prepare_dispatch(retry["id"])
        self.core.apply_result(
            retry["id"],
            {"status": "timeout", "error": {"type": "timeout", "message": "slow"}},
        )
        again = self.core.get_task(retry["id"])
        self.assertEqual(again["status"], "ready")
        self.assertEqual(again["retry_remaining"], 0)
        self.core.claim_one()
        self.core.prepare_dispatch(retry["id"])
        self.core.apply_result(
            retry["id"],
            {"status": "timeout", "error": {"type": "timeout", "message": "slow"}},
        )
        self.assertEqual(self.core.get_task(retry["id"])["status"], "timeout")

        failed = self.core.submit_single({"goal": "fail", "worker": "mock"})
        self.core.claim_one()
        self.core.prepare_dispatch(failed["id"])
        self.core.apply_result(
            failed["id"],
            {"status": "failed", "error": {"type": "agent-error", "message": "no"}},
        )
        self.assertEqual(self.core.get_task(failed["id"])["status"], "failed")

    def test_second_process_cannot_take_lock(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "task_loom",
                "serve",
                "--db",
                self.cfg["db_path"],
                "--lock",
                self.cfg["lock_path"],
                "--port",
                "17420",
                "--adapter-mode",
                "mock",
            ],
            cwd=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.8)
            second = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "task_loom",
                    "serve",
                    "--db",
                    self.cfg["db_path"],
                    "--lock",
                    self.cfg["lock_path"],
                    "--port",
                    "17421",
                    "--adapter-mode",
                    "mock",
                ],
                cwd=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(second.returncode, 2)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()

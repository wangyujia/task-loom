from __future__ import annotations

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from tloom.api import make_handler
from tloom.errors import CoreError
from tloom.feishu import FeishuConnector
from tloom.scheduler import Scheduler
from tests.helpers import drain, make_env, make_repo


def http_json(url: str, payload: dict | None = None, method: str | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method or ("POST" if data is not None else "GET"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class ManualControlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)

    def _two_step_draft(self, goal: str = "取消测试"):
        template = self.core.create_template(
            {
                "name": "两步",
                "worktree_mode": "per_step",
                "steps": [
                    {
                        "key": "one",
                        "name": "第一步",
                        "goal": "先做一步",
                        "worker": "mock",
                        "acceptance": ["完成"],
                    },
                    {
                        "key": "two",
                        "name": "第二步",
                        "goal": "再做一步",
                        "worker": "mock",
                        "acceptance": ["完成"],
                    },
                ],
            }
        )
        draft = self.core.create_draft(
            {
                "template_id": template["template_id"],
                "goal": goal,
                "repo": self.repo,
                "base_ref": "main",
            }
        )
        return template, draft

    def test_cancel_ready_task_cascades_and_settles_messages(self) -> None:
        _, draft = self._two_step_draft()
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        task_id = run["tasks"][0]["id"]
        downstream = run["tasks"][1]["id"]
        msg = self.core.send_message({"task_id": task_id, "text": "派发前补充"})
        self.assertEqual(msg["effect"], "pending")

        cancelled = self.core.cancel_task(task_id, {"reason": "用户取消"})
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["error_type"], "cancelled")
        self.assertEqual(cancelled["error_message"], "用户取消")
        self.assertIsNone(cancelled["leased_until"])
        self.assertIn("cancel", [event["kind"] for event in cancelled["events"]])
        messages = self.core.list_messages(task_id=task_id)
        self.assertTrue(any(item["kind"] == "cancel" and "已取消" in item["content"] for item in messages))
        self.assertEqual(
            next(item for item in messages if item["role"] == "user")["effect"],
            "record-only",
        )

        down = self.core.get_task(downstream)
        self.assertEqual(down["status"], "failed")
        self.assertEqual(down["error_type"], "dependency-failed")
        self.assertEqual(self.core.get_run(run["run_id"])["status"], "cancelled")
        with self.assertRaises(CoreError) as ctx:
            self.core.cancel_task(task_id)
        self.assertEqual(ctx.exception.status, 409)

    def test_cancel_awaiting_approval_invalidates_request(self) -> None:
        task = self.core.submit_single(
            {"goal": "等确认", "worker": "mock", "repo": "", "confirm_before": True}
        )
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        self.assertEqual(prepared["action"], "await")
        pending = self.core.list_approvals("pending")[0]
        self.core.send_message({"task_id": task["id"], "text": "备注一下"})
        self.assertEqual(self.core.get_approval(pending["approval_id"])["note"], "备注一下")
        note = sum(
            1
            for row in self.core.db.query(
                "SELECT payload FROM notifications WHERE status = 'pending'"
            )
            if pending["approval_id"] in row["payload"]
        )
        self.assertEqual(note, 2)

        cancelled = self.core.cancel_task(task["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        approval = self.core.get_approval(pending["approval_id"])
        self.assertEqual(approval["status"], "cancelled")
        leftover = [
            row
            for row in self.core.db.query(
                "SELECT payload FROM notifications WHERE status = 'pending'"
            )
            if pending["approval_id"] in row["payload"]
        ]
        self.assertEqual(leftover, [])
        with self.assertRaises(CoreError) as ctx:
            self.core.decide_approval(
                pending["approval_id"],
                {
                    "decision": "approved",
                    "actor": "local-user",
                    "content_version": pending["content_version"],
                },
            )
        self.assertEqual(ctx.exception.code, "cancelled")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.core.get_task(task["id"])["status"], "cancelled")

        feishu = FeishuConnector(self.core, self.cfg)
        with self.assertRaises(CoreError):
            feishu.handle_event({"message_id": "m-cancel", "text": "同意 " + pending["approval_id"]})
        self.assertEqual(self.core.get_task(task["id"])["status"], "cancelled")

    def test_cancel_running_task_ignores_late_result(self) -> None:
        task = self.core.submit_single({"goal": "运行中取消", "worker": "mock", "repo": self.repo})
        self.core.claim_one()
        envelope = self.core.prepare_dispatch(task["id"])["envelope"]
        msg = self.core.send_message({"task_id": task["id"], "text": "运行中补充"})
        self.assertEqual(msg["effect"], "pending")

        cancelled = self.core.cancel_task(task["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNone(cancelled["leased_until"])
        self.assertEqual(cancelled["attempts"][0]["status"], "cancelled")
        self.assertEqual(self.core.list_messages(task_id=task["id"])[-1]["effect"], "record-only")

        late = self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "attempt": envelope["attempt"],
                "output_commit": envelope.get("input_commit"),
                "artifacts": envelope["artifacts"],
            },
        )
        self.assertEqual(late["status"], "cancelled")
        self.assertEqual(late["attempts"][0]["status"], "cancelled")
        self.assertEqual(self.core.claim_one(), None)

    def test_cancel_rejects_terminal_task_and_draft_run(self) -> None:
        _, draft = self._two_step_draft()
        with self.assertRaises(CoreError) as ctx:
            self.core.cancel_run(draft["run_id"])
        self.assertEqual(ctx.exception.status, 409)

        task = self.core.submit_single({"goal": "会完成", "worker": "mock", "repo": ""})
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_task(task["id"])["status"], "completed")
        with self.assertRaises(CoreError) as ctx:
            self.core.cancel_task(task["id"])
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(CoreError) as ctx:
            self.core.retry_task(task["id"])
        self.assertEqual(ctx.exception.status, 409)

    def test_cancel_run_marks_active_steps_cancelled(self) -> None:
        _, draft = self._two_step_draft(goal="整轮取消")
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        first, second = run["tasks"][0]["id"], run["tasks"][1]["id"]
        self.core.claim_one()
        self.core.prepare_dispatch(first)

        result = self.core.cancel_run(run["run_id"])
        self.assertEqual(sorted(result["cancelled"]), sorted([first, second]))
        self.assertEqual(result["run"]["status"], "cancelled")
        for task_id in (first, second):
            task = self.core.get_task(task_id)
            self.assertEqual(task["status"], "cancelled")
            self.assertEqual(task["error_type"], "cancelled")
            self.assertIsNone(task["leased_until"])
        self.assertEqual(self.core.claim_one(), None)

        retried = self.core.retry_task(first)
        self.assertEqual(retried["status"], "ready")
        self.assertEqual(self.core.get_run(run["run_id"])["status"], "running")
        with self.assertRaises(CoreError):
            self.core.retry_task(second)
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_task(first)["status"], "completed")
        second_retry = self.core.retry_task(second)
        self.assertEqual(second_retry["status"], "ready")
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_run(run["run_id"])["status"], "completed")

    def test_retry_failed_task_starts_new_attempt(self) -> None:
        task = self.core.submit_single({"goal": "失败后重试", "worker": "mock", "repo": self.repo})
        self.core.claim_one()
        envelope = self.core.prepare_dispatch(task["id"])["envelope"]
        self.core.apply_result(
            task["id"],
            {
                "status": "failed",
                "attempt": envelope["attempt"],
                "artifacts": envelope["artifacts"],
                "error": {"type": "agent-error", "message": "first failed"},
            },
        )
        failed = self.core.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_type"], "agent-error")

        retried = self.core.retry_task(task["id"])
        self.assertEqual(retried["status"], "ready")
        self.assertIsNone(retried["error_type"])
        self.assertIsNone(retried["leased_until"])
        self.assertIn("retry", [event["kind"] for event in retried["events"]])
        self.assertTrue(
            any(
                "手动重试" in item["content"]
                for item in self.core.list_messages(task_id=task["id"])
            )
        )

        drain(self.core, self.cfg)
        done = self.core.get_task(task["id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(done["attempts"]), 2)
        self.assertEqual(done["attempts"][0]["status"], "failed")
        self.assertEqual(done["attempts"][1]["status"], "completed")

    def test_manual_retry_dependency_failed_after_upstream_completes(self) -> None:
        _, draft = self._two_step_draft(goal="依赖恢复")
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        first, second = run["tasks"][0]["id"], run["tasks"][1]["id"]
        self.core.cancel_task(first)
        down = self.core.get_task(second)
        self.assertEqual(down["status"], "failed")
        self.assertEqual(down["error_type"], "dependency-failed")
        with self.assertRaises(CoreError) as ctx:
            self.core.retry_task(second)
        self.assertIn("前置", ctx.exception.message)

        self.assertEqual(self.core.retry_task(first)["status"], "ready")
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_task(first)["status"], "completed")
        self.assertEqual(self.core.get_task(second)["status"], "failed")
        self.assertEqual(self.core.get_run(run["run_id"])["status"], "failed")

        recovered = self.core.retry_task(second)
        self.assertEqual(recovered["status"], "ready")
        self.assertIsNone(recovered["error_type"])
        self.assertEqual(self.core.get_run(run["run_id"])["status"], "running")
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_task(second)["status"], "completed")
        self.assertEqual(self.core.get_run(run["run_id"])["status"], "completed")

    def test_retry_rejections_and_dependency_failed(self) -> None:
        _, draft = self._two_step_draft(goal="依赖重试")
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        first, second = run["tasks"][0]["id"], run["tasks"][1]["id"]
        with self.assertRaises(CoreError) as ctx:
            self.core.retry_task(first)
        self.assertEqual(ctx.exception.status, 409)

        self.core.cancel_task(first)
        blocker = self.core.get_task(second)
        self.assertEqual(blocker["error_type"], "dependency-failed")
        with self.assertRaises(CoreError) as ctx:
            self.core.retry_task(second)
        self.assertIn("前置", ctx.exception.message)

        waiting = self.core.submit_single(
            {"goal": "等确认不能重试", "worker": "mock", "repo": "", "confirm_before": True}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(waiting["id"])
        with self.assertRaises(CoreError) as ctx:
            self.core.retry_task(waiting["id"])
        self.assertEqual(ctx.exception.status, 409)

    def test_inflight_dispatch_blocks_claim_and_cancel_signals(self) -> None:
        task = self.core.submit_single(
            {"goal": "并发派发保护", "worker": "mock", "repo": self.repo}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        event = self.core.register_inflight(task["id"])
        self.assertFalse(event.is_set())
        with self.assertRaises(CoreError) as ctx:
            self.core.register_inflight(task["id"])
        self.assertEqual(ctx.exception.status, 409)

        self.core.cancel_task(task["id"])
        self.assertTrue(event.is_set())
        self.core.retry_task(task["id"])
        self.assertEqual(self.core.claim_one(), None)

        self.core.unregister_inflight(task["id"], event)
        claimed = self.core.claim_one()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], task["id"])

    def test_scheduler_does_not_redispatch_retried_task_while_old_run_alive(self) -> None:
        core, cfg, _root = make_env()
        task = core.submit_single({"goal": "旧派发未结束时重试", "worker": "mock", "repo": ""})
        scheduler = Scheduler(core, cfg)
        release = threading.Event()
        entered = threading.Event()
        lock = threading.Lock()
        calls: list[int | None] = []
        state = {"active": 0, "max_active": 0}

        def slow_dispatch(envelope, cfg_arg, timeout_seconds, cancel_event=None):
            with lock:
                calls.append(envelope.get("attempt"))
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            entered.set()
            release.wait(5)
            with lock:
                state["active"] -= 1
            return {
                "status": "success",
                "output_commit": None,
                "acceptance_evidence": [],
                "artifacts": {},
            }

        try:
            with mock.patch("tloom.scheduler.dispatch", side_effect=slow_dispatch):
                scheduler.tick()
                self.assertTrue(entered.wait(5))
                core.cancel_task(task["id"])
                self.assertEqual(core.retry_task(task["id"])["status"], "ready")
                scheduler.tick()
                self.assertEqual(core.get_task(task["id"])["status"], "ready")
                self.assertEqual(calls, [1])

                release.set()
                deadline = time.time() + 5
                while time.time() < deadline:
                    scheduler.tick()
                    if core.get_task(task["id"])["status"] == "completed":
                        break
                    time.sleep(0.02)
            done = core.get_task(task["id"])
            self.assertEqual(done["status"], "completed")
            self.assertEqual(calls, [1, 2])
            self.assertEqual(state["max_active"], 1)
            self.assertEqual(len(done["attempts"]), 2)
            self.assertEqual(done["attempts"][0]["status"], "cancelled")
            self.assertEqual(done["attempts"][1]["status"], "completed")
        finally:
            release.set()
            scheduler.stop()

    def test_scheduler_cancel_stops_running_adapter(self) -> None:
        core, cfg, root = make_env(adapter_mode="cli", simulate_cli=True, lease_seconds=30)
        repo = make_repo(root)
        task = core.submit_single(
            {
                "goal": "sim:sleep:8 取消运行中的步骤",
                "worker": "grok",
                "repo": repo,
                "acceptance": ["不会完成"],
            }
        )
        scheduler = Scheduler(core, cfg)
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                scheduler.tick()
                if (
                    core.get_task(task["id"])["status"] == "running"
                    and scheduler._inflight
                ):
                    break
                time.sleep(0.05)
            self.assertEqual(core.get_task(task["id"])["status"], "running")
            time.sleep(0.8)  # 让 adapter 进入模拟 CLI 的睡眠

            started = time.time()
            cancelled = core.cancel_task(task["id"])
            self.assertEqual(cancelled["status"], "cancelled")
            deadline = time.time() + 4
            while scheduler._inflight and time.time() < deadline:
                scheduler.tick()
                time.sleep(0.05)
            self.assertFalse(scheduler._inflight, "取消后旧 adapter 进程未及时结束")
            self.assertLess(time.time() - started, 4)
            final = core.get_task(task["id"])
            self.assertEqual(final["status"], "cancelled")
            self.assertEqual(final["attempts"][0]["status"], "cancelled")
            self.assertEqual(core.claim_one(), None)
        finally:
            scheduler.stop()

    def test_control_http_api(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, feishu))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            task = self.core.submit_single(
                {"goal": "接口取消", "worker": "mock", "repo": self.repo}
            )
            status, body = http_json(f"{base}/api/tasks/{task['id']}/cancel", {})
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "cancelled")
            status, body = http_json(f"{base}/api/tasks/{task['id']}/retry", {})
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "ready")
            status, body = http_json(f"{base}/api/tasks/{task['id']}/retry", {})
            self.assertEqual(status, 409)
            self.assertIn("error", body)

            _, draft = self._two_step_draft(goal="接口整轮取消")
            run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
            status, body = http_json(f"{base}/api/runs/{run['run_id']}/cancel", {})
            self.assertEqual(status, 200)
            self.assertEqual(body["run"]["status"], "cancelled")
            self.assertEqual(len(body["cancelled"]), 2)
            status, body = http_json(f"{base}/api/runs/{run['run_id']}/cancel", {})
            self.assertEqual(status, 409)
            status, _ = http_json(f"{base}/api/tasks/task_missing/cancel", {})
            self.assertEqual(status, 404)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

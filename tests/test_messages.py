from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from tloom.api import make_handler
from tloom.db import Database
from tloom.errors import CoreError
from tloom.feishu import FeishuConnector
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


class MessagesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)

    def _texts(self, **kwargs) -> list[str]:
        return [item["content"] for item in self.core.list_messages(**kwargs)]

    def test_messages_schema_migrates_legacy_db_idempotently(self) -> None:
        legacy = os.path.join(self.root, "legacy.db")
        seed = Database(legacy)
        seed.execute("DROP INDEX idx_messages_run")
        seed.execute("DROP INDEX idx_messages_task")
        seed.execute("DROP TABLE messages")
        seed.execute("INSERT INTO tasks(id, status, goal, worktree_mode, depends_on, inputs, worker, constraints_json, acceptance_json, checks_json, artifacts_json, revision, lease_recovery_count, attempt, confirm_before, confirm_after, created_at, updated_at) VALUES ('t1', 'ready', 'old', 'per_step', '[]', '[]', 'mock', '{}', '[]', '[]', '{}', 1, 0, 0, 0, 0, 1, 1)")
        seed.close()

        for _ in range(2):
            db = Database(legacy)
            names = {row[0] for row in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("messages", names)
            indexes = {row[0] for row in db.query("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_messages_run", indexes)
            self.assertIn("idx_messages_task", indexes)
            self.assertEqual(db.query("SELECT * FROM messages"), [])
            db.close()

    def test_events_and_messages_written_in_same_transaction(self) -> None:
        draft = self.core.create_draft(
            {"template_id": self.core.list_templates()[0]["template_id"], "goal": "写消息", "repo": self.repo}
        )
        self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        task = self.core.get_run(draft["run_id"])["tasks"][0]
        before_events = len(self.core.db.query("SELECT * FROM events"))
        before_msgs = len(self.core.db.query("SELECT * FROM messages"))
        self.assertEqual(before_msgs, before_events)

        bad_draft = self.core.create_draft(
            {"template_id": self.core.list_templates()[0]["template_id"], "goal": "坏仓库", "repo": "/nonexistent/repo"}
        )
        with self.assertRaises(CoreError):
            self.core.start_run(bad_draft["run_id"], {"revision": bad_draft["revision"]})
        self.assertEqual(len(self.core.db.query("SELECT * FROM events")), before_events)
        self.assertEqual(len(self.core.db.query("SELECT * FROM messages")), before_msgs)

        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], task["id"])
        self.assertEqual(len(self.core.db.query("SELECT * FROM events")), before_events + 1)
        self.assertEqual(len(self.core.db.query("SELECT * FROM messages")), before_msgs + 1)
        self.core.prepare_dispatch(task["id"])
        self.assertEqual(len(self.core.db.query("SELECT * FROM events")), before_events + 2)
        self.assertEqual(len(self.core.db.query("SELECT * FROM messages")), before_msgs + 3)

    def test_auto_messages_and_dispatch_instruction(self) -> None:
        draft = self.core.create_draft(
            {"template_id": self.core.list_templates()[0]["template_id"], "goal": "自动消息验证", "repo": self.repo}
        )
        self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        drain(self.core, self.cfg)
        texts = self._texts(run_id=draft["run_id"])
        self.assertTrue(any("已领取步骤「需求分析」" in text for text in texts))
        self.assertTrue(any("已派发步骤「需求分析」" in text for text in texts))
        self.assertTrue(any("等待确认" in text for text in texts))
        self.assertTrue(any("确认通过" in text for text in texts))
        self.assertTrue(any("已完成" in text for text in texts))
        self.assertTrue(any("【摘要】" in text and "【日志】" in text and "【差异】" in text for text in texts))
        self.assertFalse(any("确认被拒绝" in text for text in texts))

        dispatch = [
            item for item in self.core.list_messages(run_id=draft["run_id"])
            if item["role"] == "assistant" and item["kind"] == "dispatch"
        ]
        self.assertTrue(dispatch)
        instruction = dispatch[0]["content"]
        for field in ("步骤: 需求分析", "任务:", "Agent:", "确认点:", "验收:", "上游产物路径:", "输入提交:", "约束:"):
            self.assertIn(field, instruction)

        run = self.core.get_run(draft["run_id"])
        self.assertEqual(run["status"], "completed")
        downstream = self.core.list_messages(task_id=run["tasks"][1]["id"])
        self.assertTrue(any("上游产物路径:" in item["content"] and "summary:" in item["content"] for item in downstream if item["kind"] == "dispatch"))

    def test_failure_retry_timeout_and_fork_sentences(self) -> None:
        task = self.core.submit_single(
            {
                "goal": "retry sentence",
                "worker": "mock",
                "repo": self.repo,
                "retry_policy": {"max_retries": 1},
            }
        )
        first = self.core.claim_one()
        self.assertEqual(first["id"], task["id"])
        prepared = self.core.prepare_dispatch(task["id"])
        self.core.apply_result(
            task["id"],
            {
                "status": "failed",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "error": {"type": "agent-error", "message": "boom"},
            },
        )
        texts = self._texts(task_id=task["id"])
        self.assertTrue(any("重试" in text and "boom" in text for text in texts))

        drain(self.core, self.cfg)
        finished = self.core.get_task(task["id"])
        self.assertEqual(finished["status"], "completed")
        forked = self.core.fork_task(task["id"], {"goal": "fork sentence"})
        self.assertTrue(any("分出新任务" in text for text in self._texts(task_id=task["id"])))
        self.assertTrue(any("从 " + task["id"] + "#" in text for text in self._texts(task_id=forked["id"])))

    def test_timeout_sentence(self) -> None:
        timeout_task = self.core.submit_single({"goal": "timeout sentence", "worker": "mock", "repo": ""})
        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], timeout_task["id"])
        prepared = self.core.prepare_dispatch(timeout_task["id"])
        self.core.apply_result(
            timeout_task["id"],
            {
                "status": "timeout",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "error": {"type": "timeout", "message": "超时了"},
            },
        )
        self.assertTrue(any("超时" in text and "超时了" in text for text in self._texts(task_id=timeout_task["id"])))

    def test_draft_rejects_messages(self) -> None:
        draft = self.core.create_draft(
            {"template_id": self.core.list_templates()[0]["template_id"], "goal": "草稿", "repo": self.repo}
        )
        with self.assertRaises(CoreError):
            self.core.send_message({"run_id": draft["run_id"], "text": "先别动"})
        self.assertEqual(self.core.list_messages(run_id=draft["run_id"]), [])

    def test_ready_user_message_injected_into_dispatch_prompt(self) -> None:
        task = self.core.submit_single({"goal": "先排着", "worker": "mock", "repo": self.repo})
        msg = self.core.send_message({"task_id": task["id"], "text": "优先用默认分支"})
        self.assertEqual(msg["effect"], "pending")
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        with open(prepared["envelope"]["artifacts"]["prompt"], encoding="utf-8") as fh:
            prompt = fh.read()
        self.assertIn("用户干预消息：优先用默认分支", prompt)
        stored = self.core.list_messages(task_id=task["id"], after_id=msg["id"] - 1)
        user = next(item for item in stored if item["role"] == "user")
        self.assertEqual(user["effect"], "injected")
        self.assertEqual(user["injected_in_attempt"], 1)

    def test_running_user_message_joins_retry_prompt(self) -> None:
        task = self.core.submit_single(
            {
                "goal": "running intervention",
                "worker": "mock",
                "repo": self.repo,
                "retry_policy": {"max_retries": 1},
            }
        )
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        with open(prepared["envelope"]["artifacts"]["prompt"], encoding="utf-8") as fh:
            self.assertNotIn("运行中补充", fh.read())
        msg = self.core.send_message({"task_id": task["id"], "text": "运行中补充"})
        self.assertEqual(msg["effect"], "pending")
        self.core.apply_result(
            task["id"],
            {
                "status": "failed",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "error": {"type": "agent-error", "message": "retry please"},
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")
        self.core.claim_one()
        second = self.core.prepare_dispatch(task["id"])
        with open(second["envelope"]["artifacts"]["prompt"], encoding="utf-8") as fh:
            prompt = fh.read()
        self.assertIn("用户干预消息：运行中补充", prompt)
        user = next(item for item in self.core.list_messages(task_id=task["id"]) if item["role"] == "user")
        self.assertEqual(user["effect"], "injected")
        self.assertEqual(user["injected_in_attempt"], 2)
        second = self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "attempt": second["envelope"]["attempt"],
                "artifacts": second["envelope"]["artifacts"],
                "output_commit": self.core.get_task(task["id"])["input_commit"],
                "acceptance_evidence": [],
            },
        )
        for approval in self.core.list_approvals("pending"):
            self.core.decide_approval(
                approval["approval_id"],
                {
                    "decision": "approved",
                    "actor": "local-user",
                    "source": "client",
                    "content_version": approval["content_version"],
                },
            )
        self.assertEqual(second["status"], "completed")

    def test_awaiting_approval_free_text_never_decides(self) -> None:
        task = self.core.submit_single(
            {"goal": "approval gate", "worker": "mock", "repo": self.repo, "confirm_after": True}
        )
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "output_commit": self.core.get_task(task["id"])["input_commit"],
                "acceptance_evidence": [],
            },
        )
        waiting = self.core.get_task(task["id"])
        self.assertEqual(waiting["status"], "awaiting-approval")
        pending = self.core.list_approvals("pending")[0]
        for text in ("同意", "approved", f"同意 {pending['approval_id']} {pending['content_version']}"):
            msg = self.core.send_message({"task_id": task["id"], "text": text})
            self.assertEqual(msg["effect"], "record-only")
        self.assertEqual(self.core.get_task(task["id"])["status"], "awaiting-approval")
        self.assertEqual(self.core.get_approval(pending["approval_id"])["status"], "pending")
        self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": pending["content_version"],
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "completed")

    def test_terminal_state_messages_are_record_only(self) -> None:
        for status in ("completed", "failed", "timeout", "cancelled"):
            task = self.core.submit_single({"goal": f"terminal {status}", "worker": "mock", "repo": ""})
            self.core.db.execute(
                "UPDATE tasks SET status=? WHERE id=?", (status, task["id"])
            )
            msg = self.core.send_message({"task_id": task["id"], "text": f"note {status}"})
            self.assertEqual(msg["effect"], "record-only")
            self.assertEqual(self.core.get_task(task["id"])["status"], status)
            self.assertEqual(len(self.core.list_messages(task_id=task["id"], after_id=msg["id"])), 0)

    def test_run_message_targets_current_step(self) -> None:
        draft = self.core.create_draft(
            {"template_id": self.core.list_templates()[0]["template_id"], "goal": "当前步骤", "repo": self.repo}
        )
        self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        run = self.core.get_run(draft["run_id"])
        msg = self.core.send_message({"run_id": draft["run_id"], "text": "注意第一步"})
        self.assertEqual(msg["run_id"], draft["run_id"])
        self.assertEqual(msg["task_id"], run["tasks"][0]["id"])
        self.assertEqual(msg["effect"], "pending")
        drain(self.core, self.cfg)
        done = self.core.get_run(draft["run_id"])
        self.assertEqual(done["status"], "completed")
        late = self.core.send_message({"run_id": draft["run_id"], "text": "结束后补充"})
        self.assertIsNone(late["task_id"])
        self.assertEqual(late["effect"], "record-only")

    def test_approvals_note_columns_migrate_idempotently(self) -> None:
        legacy = os.path.join(self.root, "legacy_approvals.db")
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, parent TEXT)")
        conn.execute(
            """
            CREATE TABLE approvals (
              approval_id TEXT PRIMARY KEY,
              run_id TEXT,
              task_id TEXT NOT NULL,
              task_revision INTEGER NOT NULL,
              timing TEXT NOT NULL,
              action TEXT NOT NULL,
              content_version TEXT NOT NULL,
              summary TEXT NOT NULL,
              status TEXT NOT NULL,
              expires_at REAL,
              decided_by TEXT,
              decided_source TEXT,
              decided_at REAL,
              created_at REAL NOT NULL
            )
            """
        )
        conn.execute("INSERT INTO tasks VALUES ('t1', 'awaiting-approval', NULL)")
        conn.execute(
            """
            INSERT INTO approvals(approval_id, task_id, task_revision, timing, action,
              content_version, summary, status, created_at)
            VALUES ('appr_old', 't1', 1, 'after', 'review', 'v1', '旧确认', 'pending', 1)
            """
        )
        conn.commit()
        conn.close()

        for _ in range(2):
            db = Database(legacy)
            columns = {row[1] for row in db.query("PRAGMA table_info(approvals)")}
            self.assertIn("note", columns)
            self.assertIn("note_message_id", columns)
            row = db.query_one(
                "SELECT note, note_message_id FROM approvals WHERE approval_id = 'appr_old'"
            )
            self.assertIsNone(row["note"])
            self.assertIsNone(row["note_message_id"])
            db.close()

    def test_awaiting_approval_message_saved_as_approval_note(self) -> None:
        task = self.core.submit_single(
            {"goal": "approval note", "worker": "mock", "repo": self.repo, "confirm_after": True}
        )
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "output_commit": self.core.get_task(task["id"])["input_commit"],
                "acceptance_evidence": [],
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "awaiting-approval")
        pending = self.core.list_approvals("pending")[0]
        note = "改动只保留在任务分支，不要 push"
        msg = self.core.send_message({"task_id": task["id"], "text": note})
        self.assertEqual(msg["effect"], "record-only")
        self.assertEqual(msg["approval_id"], pending["approval_id"])

        stored = self.core.get_approval(pending["approval_id"])
        self.assertEqual(stored["status"], "pending")
        self.assertEqual(stored["note"], note)
        self.assertEqual(stored["note_message_id"], msg["id"])
        self.assertEqual(self.core.get_task(task["id"])["status"], "awaiting-approval")

        self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": pending["content_version"],
            },
        )
        decided = self.core.get_approval(pending["approval_id"])
        self.assertEqual(decided["status"], "approved")
        self.assertEqual(decided["note"], note)
        self.assertEqual(decided["note_message_id"], msg["id"])
        self.assertEqual(self.core.get_task(task["id"])["status"], "completed")

    def _user_message(self, task_id: str) -> dict:
        return next(
            item
            for item in self.core.list_messages(task_id=task_id)
            if item["role"] == "user"
        )

    def test_auto_messages_have_record_only_effect(self) -> None:
        task = self.core.submit_single({"goal": "自动消息效果", "worker": "mock", "repo": ""})
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "output_commit": None,
                "acceptance_evidence": [],
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "completed")
        auto = [
            item
            for item in self.core.list_messages(task_id=task["id"])
            if item["role"] != "user"
        ]
        self.assertTrue(any(item["kind"] == "complete" for item in auto))
        self.assertTrue(all(item["effect"] == "record-only" for item in auto))

    def test_terminal_state_settles_pending_user_messages(self) -> None:
        cases = [
            ("completed", {"status": "success"}),
            ("failed", {"status": "failed", "error": {"type": "agent-error", "message": "boom"}}),
            ("timeout", {"status": "timeout", "error": {"type": "timeout", "message": "超时"}}),
        ]
        for expected, result in cases:
            task = self.core.submit_single(
                {"goal": f"settle {expected}", "worker": "mock", "repo": ""}
            )
            self.core.claim_one()
            prepared = self.core.prepare_dispatch(task["id"])
            msg = self.core.send_message(
                {"task_id": task["id"], "text": f"运行中补充 {expected}"}
            )
            self.assertEqual(msg["effect"], "pending")
            payload = {
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "output_commit": None,
                "acceptance_evidence": [],
                **result,
            }
            self.core.apply_result(task["id"], payload)
            self.assertEqual(self.core.get_task(task["id"])["status"], expected)
            stored = self._user_message(task["id"])
            self.assertEqual(stored["effect"], "record-only")
            self.assertIsNone(stored["injected_in_attempt"])

    def test_rejected_approval_settles_pending_user_messages(self) -> None:
        task = self.core.submit_single(
            {"goal": "拒绝收敛", "worker": "mock", "repo": "", "confirm_after": True}
        )
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        msg = self.core.send_message({"task_id": task["id"], "text": "运行中补充"})
        self.assertEqual(msg["effect"], "pending")
        self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "output_commit": None,
                "acceptance_evidence": [],
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "awaiting-approval")
        pending = self.core.list_approvals("pending")[0]
        self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "rejected",
                "actor": "local-user",
                "source": "client",
                "content_version": pending["content_version"],
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "cancelled")
        self.assertEqual(self._user_message(task["id"])["effect"], "record-only")

    def test_cascade_failure_settles_dependent_pending_messages(self) -> None:
        draft = self.core.create_draft(
            {"template_id": self.core.list_templates()[0]["template_id"], "goal": "级联收敛", "repo": self.repo}
        )
        self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        run = self.core.get_run(draft["run_id"])
        first, second = run["tasks"][0], run["tasks"][1]
        msg = self.core.send_message({"task_id": second["id"], "text": "第二步排队补充"})
        self.assertEqual(msg["effect"], "pending")
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(first["id"])
        self.core.apply_result(
            first["id"],
            {
                "status": "failed",
                "attempt": prepared["envelope"]["attempt"],
                "artifacts": prepared["envelope"]["artifacts"],
                "error": {"type": "agent-error", "message": "first failed"},
            },
        )
        self.assertEqual(self.core.get_task(first["id"])["status"], "failed")
        self.assertEqual(self.core.get_task(second["id"])["status"], "failed")
        self.assertEqual(self._user_message(second["id"])["effect"], "record-only")

    def test_lease_exhaustion_settles_pending_user_messages(self) -> None:
        task = self.core.submit_single({"goal": "租约耗尽", "worker": "mock", "repo": ""})
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        msg = self.core.send_message({"task_id": task["id"], "text": "运行中补充"})
        self.assertEqual(msg["effect"], "pending")
        limit = int(self.cfg.get("lease_recovery_limit", 3))
        self.core.db.execute(
            "UPDATE tasks SET lease_recovery_count=?, leased_until=1 WHERE id=?",
            (limit, task["id"]),
        )
        self.core.recover_leases()
        self.assertEqual(self.core.get_task(task["id"])["status"], "failed")
        self.assertEqual(self._user_message(task["id"])["effect"], "record-only")

    def test_messages_http_api(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, feishu))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            draft = self.core.create_draft(
                {"template_id": self.core.list_templates()[0]["template_id"], "goal": "接口消息", "repo": self.repo}
            )
            self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
            self.core.claim_one()
            status, initial = http_json(f"{base}/api/messages?run_id={draft['run_id']}")
            self.assertEqual(status, 200)
            self.assertTrue(initial)
            after = initial[-1]["id"]

            status, created = http_json(
                f"{base}/api/messages",
                {"run_id": draft["run_id"], "text": "接口发来的干预"},
            )
            self.assertEqual(status, 201)
            self.assertEqual(created["role"], "user")
            status, delta = http_json(f"{base}/api/messages?run_id={draft['run_id']}&after_id={after}")
            self.assertEqual(status, 200)
            self.assertEqual([item["id"] for item in delta], [created["id"]])

            status, by_task = http_json(f"{base}/api/messages?task_id={created['task_id']}")
            self.assertEqual(status, 200)
            self.assertIn(created["id"], [item["id"] for item in by_task])

            status, bad = http_json(f"{base}/api/messages", {"text": "缺少目标"})
            self.assertEqual(status, 400)
            status, bad_get = http_json(f"{base}/api/messages")
            self.assertEqual(status, 400)
        finally:
            server.shutdown()
            server.server_close()


    def test_messages_http_api_validates_query_params(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, feishu))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            task = self.core.submit_single({"goal": "参数校验", "worker": "mock", "repo": ""})
            for text in ("第一条", "第二条"):
                self.core.send_message({"task_id": task["id"], "text": text})
            for bad in ("after_id=abc", "after_id=-1", "limit=abc", "limit=0", "limit=-3"):
                status, body = http_json(f"{base}/api/messages?task_id={task['id']}&{bad}")
                self.assertEqual(status, 400, bad)
                self.assertIn("error", body)

            status, everything = http_json(f"{base}/api/messages?task_id={task['id']}")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(len(everything), 2)
            status, first = http_json(f"{base}/api/messages?task_id={task['id']}&limit=1")
            self.assertEqual(status, 200)
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["id"], everything[0]["id"])
            status, rest = http_json(
                f"{base}/api/messages?task_id={task['id']}&after_id={first[0]['id']}"
            )
            self.assertEqual(status, 200)
            self.assertEqual([item["id"] for item in first + rest], [item["id"] for item in everything])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from tloom.errors import CoreError
from tloom.feishu import FeishuConnector
from tests.helpers import drain, make_env


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body
        self.status = 200

    def read(self) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeFeishuServer:
    def __init__(self, token: str = "tenant-token-1", fail_token: bool = False, fail_messages: bool = False):
        self.token = token
        self.fail_token = fail_token
        self.fail_messages = fail_messages
        self.calls: list[dict] = []

    def urlopen(self, req, timeout=None):
        body = req.data.decode("utf-8") if req.data else ""
        self.calls.append(
            {
                "url": req.full_url,
                "method": req.get_method(),
                "headers": {k.lower(): v for k, v in req.header_items()},
                "body": body,
            }
        )
        if req.full_url.endswith("/tenant_access_token/internal"):
            if self.fail_token:
                raise OSError("token endpoint down")
            if not self.token:
                return FakeResponse(b"{}")
            return FakeResponse(json.dumps({"tenant_access_token": self.token}).encode("utf-8"))
        if self.fail_messages:
            raise OSError("message endpoint down")
        return FakeResponse(b"{}")

    def calls_to(self, suffix: str) -> list[dict]:
        return [call for call in self.calls if suffix in call["url"]]


def feishu_overrides(**extra) -> dict:
    feishu = {
        "enabled": True,
        "app_id": "cli_test",
        "app_secret": "secret_test",
        "verification_token": "verify-me",
        "notify_chat_id": "oc_chat_1",
    }
    feishu.update(extra)
    return {"feishu": feishu}


class FeishuOfflineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env(**feishu_overrides())

    def test_disabled_without_credentials_does_not_send(self) -> None:
        self.cfg["feishu"] = {**self.cfg["feishu"], "enabled": False}
        feishu = FeishuConnector(self.core, self.cfg)
        self.assertFalse(feishu.enabled)
        server = FakeFeishuServer()
        with patch("tloom.feishu.urllib.request.urlopen", side_effect=server.urlopen):
            feishu.notify({"type": "task-created", "task_id": "t1", "goal": "g"})
        self.assertEqual(server.calls, [])
        partial = FeishuConnector(self.core, {**self.cfg, "feishu": {"enabled": True, "app_id": "a"}})
        self.assertFalse(partial.enabled)

    def test_tenant_token_cached_and_notice_body(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        server = FakeFeishuServer(token="tenant-abc")
        with patch("tloom.feishu.urllib.request.urlopen", side_effect=server.urlopen):
            feishu.notify(
                {
                    "type": "approval",
                    "approval_id": "appr_1",
                    "content_version": "v1",
                    "summary": "确认启动",
                }
            )
            feishu.notify({"type": "task-created", "task_id": "t1", "goal": "写文档"})
        token_calls = server.calls_to("/tenant_access_token/internal")
        self.assertEqual(len(token_calls), 1)
        token_body = json.loads(token_calls[0]["body"])
        self.assertEqual(token_body, {"app_id": "cli_test", "app_secret": "secret_test"})
        self.assertEqual(token_calls[0]["method"], "POST")

        message_calls = server.calls_to("/im/v1/messages")
        self.assertEqual(len(message_calls), 2)
        for call in message_calls:
            self.assertEqual(call["method"], "POST")
            self.assertEqual(call["headers"]["authorization"], "Bearer tenant-abc")
            self.assertEqual(call["headers"]["content-type"], "application/json")
        first = json.loads(message_calls[0]["body"])
        self.assertEqual(first["receive_id"], "oc_chat_1")
        self.assertEqual(first["msg_type"], "text")
        first_text = json.loads(first["content"])["text"]
        self.assertIn("待确认 appr_1", first_text)
        self.assertIn("同意 appr_1 v1", first_text)
        self.assertIn("拒绝 appr_1 v1", first_text)
        second_text = json.loads(json.loads(message_calls[1]["body"])["content"])["text"]
        self.assertIn("写文档", second_text)

    def test_missing_token_raises_and_is_not_cached(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        server = FakeFeishuServer(token="")
        with patch("tloom.feishu.urllib.request.urlopen", side_effect=server.urlopen):
            with self.assertRaises(RuntimeError):
                feishu.notify({"type": "task-created", "task_id": "t1", "goal": "g"})
            server.token = "tenant-2"
            feishu.notify({"type": "task-created", "task_id": "t1", "goal": "g"})
        self.assertEqual(len(server.calls_to("/tenant_access_token/internal")), 2)
        message_calls = server.calls_to("/im/v1/messages")
        self.assertEqual(len(message_calls), 1)
        self.assertEqual(message_calls[0]["headers"]["authorization"], "Bearer tenant-2")

    def test_drain_marks_client_and_retries_feishu_five_times(self) -> None:
        self.core.enqueue_notification("feishu", {"type": "task-created", "task_id": "t1", "goal": "g"})
        self.core.enqueue_notification("client", {"type": "task-created", "task_id": "t2", "goal": "g"})
        feishu = FeishuConnector(self.core, self.cfg)
        server = FakeFeishuServer(fail_messages=True)
        with patch("tloom.feishu.urllib.request.urlopen", side_effect=server.urlopen):
            for expected in range(1, 5):
                feishu.drain()
                rows = self.core.db.query("SELECT status, attempts FROM notifications WHERE channel='feishu'")
                self.assertEqual(rows[0]["status"], "pending")
                self.assertEqual(rows[0]["attempts"], expected)
            feishu.drain()
            rows = self.core.db.query("SELECT status, attempts FROM notifications WHERE channel='feishu'")
            self.assertEqual(rows[0]["status"], "failed")
            self.assertEqual(rows[0]["attempts"], 5)
            before = len(server.calls)
            feishu.drain()
            self.assertEqual(len(server.calls), before)
        client_row = self.core.db.query_one("SELECT status, attempts FROM notifications WHERE channel='client'")
        self.assertEqual(client_row["status"], "delivered")

    def test_drain_delivers_when_endpoint_recovers(self) -> None:
        self.core.enqueue_notification("feishu", {"type": "task-created", "task_id": "t1", "goal": "恢复"})
        feishu = FeishuConnector(self.core, self.cfg)
        server = FakeFeishuServer(fail_messages=True)
        with patch("tloom.feishu.urllib.request.urlopen", side_effect=server.urlopen):
            feishu.drain()
            row = self.core.db.query_one("SELECT status, attempts FROM notifications WHERE channel='feishu'")
            self.assertEqual((row["status"], row["attempts"]), ("pending", 1))
            server.fail_messages = False
            feishu.drain()
            row = self.core.db.query_one("SELECT status, attempts FROM notifications WHERE channel='feishu'")
            self.assertEqual((row["status"], row["attempts"]), ("delivered", 2))

    def test_url_verification_checks_token(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        ok = feishu.handle_event({"type": "url_verification", "token": "verify-me", "challenge": "abc"})
        self.assertEqual(ok, {"challenge": "abc"})
        bad = feishu.handle_event({"type": "url_verification", "token": "wrong", "challenge": "abc"})
        self.assertIn("error", bad)
        self.assertNotIn("challenge", bad)

        self.cfg["feishu"] = {**self.cfg["feishu"], "verification_token": ""}
        missing = FeishuConnector(self.core, self.cfg).handle_event(
            {"type": "url_verification", "challenge": "abc"}
        )
        self.assertIn("error", missing)

    def test_event_parses_decision_and_rejects_missing_id(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        result = feishu.handle_event({"text": "你好"})
        self.assertFalse(result["ok"])
        self.assertIn("message_id", result["error"])

        task = self.core.submit_single(
            {"goal": "需要确认", "worker": "mock", "repo": "", "confirm_before": True}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        pending = self.core.list_approvals("pending")[0]
        decided = feishu.handle_event(
            {
                "message_id": "m-approve",
                "text": f"同意 {pending['approval_id']} {pending['content_version']}",
                "sender": "u1",
                "session_id": "s1",
            }
        )
        self.assertTrue(decided["ok"])
        self.assertEqual(decided["approval"]["status"], "approved")
        self.assertEqual(decided["approval"]["decided_source"], "feishu")
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")

    def test_two_end_first_decision_wins_and_replay_is_inert(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        task = self.core.submit_single(
            {"goal": "双端确认", "worker": "mock", "repo": "", "confirm_before": True}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        pending = self.core.list_approvals("pending")[0]
        event = {
            "message_id": "m-first",
            "text": f"同意 {pending['approval_id']} {pending['content_version']}",
            "sender": "feishu-user",
            "session_id": "s1",
        }
        first = feishu.handle_event(event)
        self.assertEqual(first["approval"]["status"], "approved")

        replay = feishu.handle_event(event)
        self.assertTrue(replay.get("deduped"))

        late_reject = self.core.decide_approval(
            pending["approval_id"],
            {
                "decision": "rejected",
                "actor": "local-user",
                "source": "client",
                "content_version": pending["content_version"],
            },
        )
        self.assertEqual(late_reject["status"], "approved")
        self.assertEqual(late_reject["decided_by"], "feishu-user")
        self.assertEqual(self.core.get_task(task["id"])["status"], "ready")
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_task(task["id"])["status"], "completed")

        other = self.core.submit_single(
            {"goal": "反向双端", "worker": "mock", "repo": "", "confirm_before": True}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(other["id"])
        pending2 = self.core.list_approvals("pending")[0]
        client_first = self.core.decide_approval(
            pending2["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": pending2["content_version"],
            },
        )
        self.assertEqual(client_first["status"], "approved")
        late = feishu.handle_event(
            {
                "message_id": "m-late",
                "text": f"拒绝 {pending2['approval_id']} {pending2['content_version']}",
                "sender": "u1",
            }
        )
        self.assertEqual(late["approval"]["status"], "approved")
        self.assertEqual(self.core.get_task(other["id"])["status"], "ready")

    def test_cancelled_approval_cannot_be_approved_over_feishu(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        task = self.core.submit_single(
            {"goal": "取消后确认", "worker": "mock", "repo": "", "confirm_before": True}
        )
        self.core.claim_one()
        self.core.prepare_dispatch(task["id"])
        pending = self.core.list_approvals("pending")[0]
        self.core.cancel_task(task["id"])
        with self.assertRaises(CoreError) as ctx:
            feishu.handle_event(
                {
                    "message_id": "m-cancelled",
                    "text": f"同意 {pending['approval_id']} {pending['content_version']}",
                    "sender": "u1",
                }
            )
        self.assertEqual(ctx.exception.code, "cancelled")
        self.assertEqual(self.core.get_task(task["id"])["status"], "cancelled")
        inbound = self.core.db.query(
            "SELECT message_id FROM inbound WHERE message_id = ?", ("m-cancelled",)
        )
        self.assertEqual(inbound, [])

    def test_free_text_event_creates_task_and_notifies(self) -> None:
        feishu = FeishuConnector(self.core, self.cfg)
        server = FakeFeishuServer()
        with patch("tloom.feishu.urllib.request.urlopen", side_effect=server.urlopen):
            result = feishu.handle_event(
                {
                    "message_id": "m-text",
                    "text": "整理一下发布说明",
                    "sender": "u1",
                    "session_id": "s1",
                }
            )
        self.assertTrue(result["ok"])
        task = result["task"]
        self.assertEqual(task["goal"], "整理一下发布说明")
        self.assertEqual(task["worker"], "grok")
        message_calls = server.calls_to("/im/v1/messages")
        self.assertEqual(len(message_calls), 1)
        text = json.loads(json.loads(message_calls[0]["body"])["content"])["text"]
        self.assertIn("整理一下发布说明", text)


if __name__ == "__main__":
    unittest.main()

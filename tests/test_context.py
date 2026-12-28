from __future__ import annotations

import contextlib
import io
import json
import os
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from tloom.api import make_handler
from tloom.context_cli import main as context_main
from tloom.errors import CoreError
from tloom.feishu import FeishuConnector
from tloom.__main__ import main as tloom_main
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


class SharedContextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)

    def _start_default_run(self, goal: str = "上下文共享验证") -> dict:
        template = self.core.list_templates()[0]
        draft = self.core.create_draft(
            {"template_id": template["template_id"], "goal": goal, "repo": self.repo}
        )
        return self.core.start_run(draft["run_id"], {"revision": draft["revision"]})

    def _run_dir(self, run_id: str) -> str:
        return os.path.join(self.cfg["worktrees_root"], ".context", run_id)

    def test_dispatch_pack_prompt_and_brief(self) -> None:
        run = self._start_default_run()
        run_id = run["run_id"]
        self.core.send_message({"run_id": run_id, "text": "请特别关注 alpha-777 关键词"})
        drain(self.core, self.cfg)
        run = self.core.get_run(run_id)
        self.assertEqual(run["status"], "completed")
        run_dir = self._run_dir(run_id)
        for rel in ("brief.md", "tasks", "reports", "artifacts"):
            self.assertTrue(os.path.exists(os.path.join(run_dir, rel)), rel)
        first = run["tasks"][0]
        second = run["tasks"][1]
        task_file = os.path.join(run_dir, "tasks", f"{first['id']}.md")
        report_file = os.path.join(run_dir, "reports", f"{first['id']}.md")
        self.assertTrue(os.path.isfile(task_file))
        self.assertTrue(os.path.isfile(report_file))
        with open(report_file, encoding="utf-8") as fh:
            report = fh.read()
        self.assertIn("步骤报告", report)
        self.assertIn("mock ok", report)

        wrapper = os.path.join(self.cfg["worktrees_root"], "tloom-ctx.cmd")
        self.assertTrue(os.path.isfile(wrapper))
        with open(wrapper, encoding="utf-8") as fh:
            wrapper_text = fh.read()
        self.assertIn("tloom context", wrapper_text)
        self.assertIn("wsl.exe", wrapper_text)

        dispatches = [
            item
            for item in self.core.list_messages(task_id=second["id"])
            if item["role"] == "assistant" and item["kind"] == "dispatch"
        ]
        self.assertTrue(dispatches)
        prompt = dispatches[0]["content"]
        for field in (
            "上游产物路径:",
            "共享上下文:",
            "运行简报:",
            "当前任务说明:",
            "步骤报告目录:",
            "只读查询入口（Windows 可用）:",
            "运行上下文摘要:",
            f"tloom-ctx.cmd",
            f"search --run {run_id}",
        ):
            self.assertIn(field, prompt)
        expected_brief = os.path.join(run_dir, "brief.md")
        self.assertIn(expected_brief, prompt)
        upstream_copy = os.path.join(run_dir, "artifacts", first["id"], "attempt-1", "summary.md")
        self.assertTrue(os.path.isfile(upstream_copy))
        self.assertIn(f"summary: {upstream_copy}", prompt)
        self.assertIn("mock ok", prompt)
        self.assertIn("alpha-777", prompt)
        self.assertIn("用户干预消息", prompt)

        with open(expected_brief, encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("上下文共享验证", brief)
        self.assertIn("alpha-777", brief)
        self.assertIn("## 确认记录", brief)
        self.assertIn("[approved]", brief)
        self.assertIn("## 用户干预消息", brief)
        self.assertIn("injected", brief)

    def test_single_task_gets_own_context_key(self) -> None:
        task = self.core.submit_single({"goal": "单步上下文", "worker": "mock", "repo": ""})
        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], task["id"])
        prepared = self.core.prepare_dispatch(task["id"])
        envelope = prepared["envelope"]
        context = envelope.get("context") or {}
        self.assertEqual(context.get("run_key"), f"single-{task['id']}")
        self.assertTrue(os.path.isfile(context["brief"]))
        self.assertTrue(os.path.isfile(context["task"]))
        self.assertIn("单步上下文", envelope["goal"])
        self.core.apply_result(
            task["id"],
            {
                "status": "success",
                "output_commit": None,
                "acceptance_evidence": [],
                "artifacts": prepared["envelope"].get("artifacts") or {},
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "completed")
        with open(context["brief"], encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("单步任务", brief)
        self.assertIn("completed", brief)

    def test_readonly_cli_queries_and_scope_rules(self) -> None:
        run = self._start_default_run("只读查询验证")
        run_id = run["run_id"]
        task = run["tasks"][0]
        self.core.send_message({"run_id": run_id, "text": "搜索目标 beta-888 关键词"})
        drain(self.core, self.cfg)
        db_path = self.cfg["db_path"]
        before_messages = len(self.core.db.query("SELECT * FROM messages"))

        def run_cli(args: list[str]) -> tuple[int, str, str]:
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = context_main(["--db", db_path, *args])
            return code, out.getvalue(), err.getvalue()

        code, out, _ = run_cli(["brief", "--run", run_id])
        self.assertEqual(code, 0)
        self.assertIn("只读查询验证", out)
        self.assertIn("步骤总览", out)

        code, out, _ = run_cli(["show", "--task", task["id"], "--attempt", "1"])
        self.assertEqual(code, 0)
        self.assertIn(task["step_name"], out)
        self.assertIn("第 1 次尝试产物", out)

        code, out, _ = run_cli(["search", "--run", run_id, "--query", "beta-888"])
        self.assertEqual(code, 0)
        self.assertIn("beta-888", out)
        self.assertIn("结果数", out)

        code, _, err = run_cli(["search", "--query", "beta-888"])
        self.assertEqual(code, 2)
        self.assertIn("--run", err)

        code, out, _ = run_cli(["search", "--all", "--query", "beta-888", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["items"])

        code, out, _ = run_cli(["inbox", "--run", run_id, "--limit", "50"])
        self.assertEqual(code, 0)
        self.assertIn("上下文收件视图", out)
        self.assertIn("beta-888", out)

        code, out, _ = run_cli(["inbox", "--run", run_id, "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertIn("messages", data)
        self.assertIn("pending_approvals", data)
        self.assertEqual(data["pending_approvals"], [])

        code, _, _ = run_cli(["brief", "--run", "run_missing"])
        self.assertNotEqual(code, 0)

        after_messages = len(self.core.db.query("SELECT * FROM messages"))
        self.assertEqual(before_messages, after_messages)

    def test_context_http_api(self) -> None:
        run = self._start_default_run("接口上下文验证")
        run_id = run["run_id"]
        task = run["tasks"][0]
        drain(self.core, self.cfg)
        feishu = FeishuConnector(self.core, self.cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, feishu))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            status, payload = http_json(f"{base}/api/context?run_id={run_id}")
            self.assertEqual(status, 200)
            self.assertEqual(payload["mode"], "brief")
            self.assertIn("接口上下文验证", payload["markdown"])

            status, payload = http_json(f"{base}/api/context?task_id={task['id']}&attempt=1")
            self.assertEqual(status, 200)
            self.assertEqual(payload["mode"], "task")
            self.assertIn(task["step_name"], payload["markdown"])

            query = urllib.parse.quote("接口上下文验证")
            status, payload = http_json(f"{base}/api/context?run_id={run_id}&q={query}")
            self.assertEqual(status, 200)
            self.assertEqual(payload["mode"], "search")
            self.assertTrue(payload["items"])

            status, payload = http_json(f"{base}/api/context?run_id={run_id}&inbox=1")
            self.assertEqual(status, 200)
            self.assertEqual(payload["mode"], "inbox")
            self.assertIn("messages", payload["data"])

            status, payload = http_json(f"{base}/api/context")
            self.assertEqual(status, 400)
            self.assertIn("error", payload)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_brief_refreshes_when_user_message_arrives(self) -> None:
        run = self._start_default_run("刷新验证")
        run_id = run["run_id"]
        brief_path = os.path.join(self._run_dir(run_id), "brief.md")
        with open(brief_path, encoding="utf-8") as fh:
            before = fh.read()
        self.assertNotIn("gamma-999", before)
        self.core.send_message({"run_id": run_id, "text": "补充 gamma-999 要求"})
        with open(brief_path, encoding="utf-8") as fh:
            after = fh.read()
        self.assertIn("gamma-999", after)
        self.assertIn("pending", after)

    def _run_cli(self, args: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = context_main(["--db", self.cfg["db_path"], *args])
        return code, out.getvalue(), err.getvalue()

    def test_single_task_prompt_uses_task_scope(self) -> None:
        task = self.core.submit_single({"goal": "单步范围验证", "worker": "mock", "repo": ""})
        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], task["id"])
        prepared = self.core.prepare_dispatch(task["id"])
        self.assertEqual(prepared["action"], "dispatch")
        dispatches = [
            item
            for item in self.core.list_messages(task_id=task["id"])
            if item["role"] == "assistant" and item["kind"] == "dispatch"
        ]
        self.assertTrue(dispatches)
        prompt = dispatches[0]["content"]
        self.assertIn(f"show --task {task['id']}", prompt)
        self.assertIn(f"search --task {task['id']}", prompt)
        self.assertIn(f"inbox --task {task['id']}", prompt)
        self.assertNotIn("--run single-", prompt)

        code, out, _ = self._run_cli(["show", "--task", task["id"]])
        self.assertEqual(code, 0)
        self.assertIn("单步范围验证", out)
        code, out, _ = self._run_cli(["show", "--run", f"single-{task['id']}"])
        self.assertEqual(code, 0)
        self.assertIn("单步范围验证", out)
        code, out, _ = self._run_cli(["brief", "--run", f"single-{task['id']}"])
        self.assertEqual(code, 0)
        self.assertIn("单步任务", out)
        code, out, _ = self._run_cli(["search", "--task", task["id"], "--query", "单步范围"])
        self.assertEqual(code, 0)
        self.assertIn("结果数", out)
        code, out, _ = self._run_cli(["inbox", "--task", task["id"]])
        self.assertEqual(code, 0)
        self.assertIn("上下文收件视图", out)

    def test_terminal_failure_refreshes_brief_immediately(self) -> None:
        task = self.core.submit_single({"goal": "失败终态", "worker": "mock", "repo": ""})
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        self.core.apply_result(
            task["id"],
            {
                "status": "failed",
                "error": {"type": "agent-error", "message": "boom"},
                "artifacts": prepared["envelope"].get("artifacts") or {},
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "failed")
        brief_path = os.path.join(
            self.cfg["worktrees_root"], ".context", f"single-{task['id']}", "brief.md"
        )
        with open(brief_path, encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("- 状态: failed", brief)
        task_doc = os.path.join(
            self.cfg["worktrees_root"], ".context", f"single-{task['id']}", "tasks", f"{task['id']}.md"
        )
        with open(task_doc, encoding="utf-8") as fh:
            self.assertIn("- 状态: failed", fh.read())

    def test_rejected_approval_and_note_refresh_brief(self) -> None:
        task = self.core.submit_single(
            {"goal": "等待确认上下文", "worker": "mock", "repo": "", "confirm_before": True}
        )
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(task["id"])
        self.assertEqual(prepared["action"], "await")
        approvals = self.core.list_approvals("pending")
        self.assertEqual(len(approvals), 1)
        self.core.send_message({"task_id": task["id"], "text": "备注-xyz 请先看"})
        brief_path = os.path.join(
            self.cfg["worktrees_root"], ".context", f"single-{task['id']}", "brief.md"
        )
        with open(brief_path, encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("备注: 备注-xyz 请先看", brief)
        self.core.decide_approval(
            approvals[0]["approval_id"],
            {
                "decision": "rejected",
                "actor": "local-user",
                "source": "client",
                "content_version": approvals[0]["content_version"],
            },
        )
        self.assertEqual(self.core.get_task(task["id"])["status"], "cancelled")
        with open(brief_path, encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("- 状态: cancelled", brief)

    def test_completed_run_user_message_refreshes_brief(self) -> None:
        run = self._start_default_run("完成后补充")
        run_id = run["run_id"]
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_run(run_id)["status"], "completed")
        self.core.send_message({"run_id": run_id, "text": "补充 omega-321 要求"})
        with open(os.path.join(self._run_dir(run_id), "brief.md"), encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("omega-321", brief)

    def test_inbox_task_scope_and_missing_scope_errors(self) -> None:
        template = self.core.create_template(
            {
                "name": "确认范围",
                "worktree_mode": "per_step",
                "steps": [
                    {
                        "key": "a",
                        "name": "甲",
                        "goal": "甲目标",
                        "worker": "mock",
                        "confirm_before": True,
                        "code_step": False,
                        "acceptance": ["甲完成"],
                    },
                    {
                        "key": "b",
                        "name": "乙",
                        "goal": "乙目标",
                        "worker": "mock",
                        "confirm_before": True,
                        "code_step": False,
                        "acceptance": ["乙完成"],
                    },
                ],
            }
        )
        draft = self.core.create_draft(
            {"template_id": template["template_id"], "goal": "确认范围运行", "repo": self.repo}
        )
        run = self.core.start_run(draft["run_id"], {"revision": draft["revision"]})
        first = next(task for task in run["tasks"] if task["step_key"] == "a")
        second = next(task for task in run["tasks"] if task["step_key"] == "b")
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(first["id"])
        self.assertEqual(prepared["action"], "await")

        code, out, _ = self._run_cli(["inbox", "--task", first["id"], "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(len(data["pending_approvals"]), 1)
        self.assertEqual(data["scope"]["task_id"], first["id"])

        code, out, _ = self._run_cli(["inbox", "--task", second["id"], "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["pending_approvals"], [])
        self.assertEqual([item["task_id"] for item in data["messages"]], [])

        code, out, _ = self._run_cli(["inbox", "--run", run["run_id"], "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["pending_approvals"]), 1)

        code, _, _ = self._run_cli(["inbox", "--run", "run_missing"])
        self.assertNotEqual(code, 0)
        code, _, _ = self._run_cli(["search", "--run", "run_missing", "--query", "x"])
        self.assertNotEqual(code, 0)
        code, _, _ = self._run_cli(["search", "--task", "task_missing", "--query", "x"])
        self.assertNotEqual(code, 0)

    def test_context_http_api_validation(self) -> None:
        run = self._start_default_run("参数校验")
        run_id = run["run_id"]
        drain(self.core, self.cfg)
        feishu = FeishuConnector(self.core, self.cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, feishu))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            status, payload = http_json(f"{base}/api/context?run_id={run_id}&q=x&limit=abc")
            self.assertEqual(status, 400)
            self.assertIn("error", payload)
            status, payload = http_json(f"{base}/api/context?run_id={run_id}&inbox=1&after_id=abc")
            self.assertEqual(status, 400)
            status, payload = http_json(f"{base}/api/context?run_id={run_id}&attempt=abc")
            self.assertEqual(status, 400)
            status, payload = http_json(f"{base}/api/context?run_id={run_id}&inbox=0")
            self.assertEqual(status, 200)
            self.assertEqual(payload["mode"], "brief")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_unsafe_ids_and_parent_are_rejected(self) -> None:
        with self.assertRaises(CoreError):
            self.core.submit_single({"id": "../evil", "goal": "越界", "worker": "mock", "repo": ""})
        with self.assertRaises(CoreError):
            self.core.submit_single(
                {"goal": "越界", "worker": "mock", "repo": "", "parent": "../../evil"}
            )
        with self.assertRaises(CoreError):
            self.core.submit_single(
                {"goal": "越界", "worker": "mock", "repo": "", "parent": "run_missing_safe"}
            )
        self.assertFalse(os.path.exists(os.path.join(self.cfg["worktrees_root"], "evil")))
        self.assertFalse(os.path.exists(os.path.join(self.cfg["artifacts_dir"], "..", "evil")))
        feishu = FeishuConnector(self.core, self.cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, feishu))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            status, payload = http_json(
                f"{base}/api/tasks",
                {"id": "../evil", "goal": "越界", "worker": "mock", "repo": ""},
            )
            self.assertEqual(status, 400)
            self.assertIn("error", payload)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_single_task_run_key_missing_run_keeps_brief(self) -> None:
        task = self.core.submit_single({"goal": "单步简报", "worker": "mock", "repo": ""})
        code, out, _ = self._run_cli(["brief", "--run", f"single-{task['id']}"])
        self.assertEqual(code, 0)
        self.assertIn("单步简报", out)
        code, out, _ = self._run_cli(["show", "--run", f"single-{task['id']}", "--json"])
        self.assertEqual(code, 0)
        self.assertIn("单步简报", json.loads(out)["markdown"])

    def test_run_inputs_carry_attempt_number(self) -> None:
        run = self._start_default_run("上游尝试号")
        drain(self.core, self.cfg)
        finished = self.core.get_run(run["run_id"])
        second = finished["tasks"][1]
        self.assertEqual(second["inputs"][0]["attempt"], 1)

    def test_context_command_accepts_global_flags_before_subcommand(self) -> None:
        run = self._start_default_run("全局参数后的上下文命令")
        run_id = run["run_id"]
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tloom_main(["--db", self.cfg["db_path"], "context", "brief", "--run", run_id])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("全局参数后的上下文命令", out.getvalue())
        self.assertNotIn("listening", out.getvalue())

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as raised:
                tloom_main(["--db", self.cfg["db_path"], "--port", "17421", "context"])
        self.assertNotEqual(raised.exception.code, 0)
        self.assertNotIn("listening", out.getvalue())

    def test_recent_user_messages_stay_in_brief_and_prompt(self) -> None:
        task = self.core.submit_single({"goal": "最近干预消息", "worker": "mock", "repo": ""})
        for index in range(55):
            self.core.send_message({"task_id": task["id"], "text": f"msg-{index:02d}"})
        brief_path = os.path.join(
            self.cfg["worktrees_root"], ".context", f"single-{task['id']}", "brief.md"
        )
        with open(brief_path, encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("msg-54", brief)
        self.assertIn("msg-35", brief)
        self.assertNotIn("msg-00", brief)
        claimed = self.core.claim_one()
        self.assertEqual(claimed["id"], task["id"])
        prepared = self.core.prepare_dispatch(task["id"])
        summary = ((prepared.get("envelope") or {}).get("context") or {}).get("summary") or ""
        self.assertIn("msg-54", summary)
        self.assertIn("msg-50", summary)
        self.assertNotIn("msg-49", summary)


if __name__ == "__main__":
    unittest.main()

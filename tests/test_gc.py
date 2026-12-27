from __future__ import annotations

import io
import os
import subprocess
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tloom.__main__ import main as tloom_main
from tloom.gc import apply_worktree_gc, plan_worktree_gc
from tloom.scheduler import Scheduler
from tloom.worktree import prepare_worktree, worktree_paths
from tests.helpers import drain, make_env, make_repo


class WorktreeGcTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)
        self.now = time.time()

    def _worktree(self, task_id: str) -> str:
        row = self.core.db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        envelope = {
            "repo": row["repo"],
            "id": row["id"],
            "parent": row["parent"],
            "worktree_mode": row["worktree_mode"],
        }
        return worktree_paths(self.cfg, envelope)[1]

    def _stamp(self, path: str, days: float = 30) -> None:
        stamp = self.now - days * 86400
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files:
                os.utime(os.path.join(root, name), (stamp, stamp))
            for name in dirs:
                os.utime(os.path.join(root, name), (stamp, stamp))
            os.utime(root, (stamp, stamp))

    def _stamp_dirs(self, path: str, days: float = 30) -> None:
        stamp = self.now - days * 86400
        for root, _dirs, _files in os.walk(path, topdown=False):
            os.utime(root, (stamp, stamp))

    def _backdate_db(self, task_id: str, days: float = 30) -> None:
        stamp = self.now - days * 86400
        self.core.db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (stamp, task_id))
        row = self.core.db.query_one("SELECT parent FROM tasks WHERE id = ?", (task_id,))
        if row and row["parent"]:
            self.core.db.execute(
                "UPDATE runs SET ended_at = ? WHERE run_id = ?", (stamp, row["parent"])
            )

    def _by_path(self, plan: list[dict]) -> dict[str, dict]:
        return {item["path"]: item for item in plan}

    def test_plan_protects_active_fork_source_recent_and_orphan(self) -> None:
        source = self.core.submit_single({"goal": "源任务", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        forked = self.core.fork_task(source["id"], {"goal": "fork 任务"})
        drain(self.core, self.cfg)
        source_wt = self._worktree(source["id"])
        forked_wt = self._worktree(forked["id"])
        self.assertTrue(os.path.isdir(source_wt))
        self.assertTrue(os.path.isdir(forked_wt))

        recent = self.core.submit_single({"goal": "刚完成", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        recent_wt = self._worktree(recent["id"])

        active = self.core.submit_single({"goal": "进行中", "worker": "mock", "repo": self.repo})
        self.core.claim_one()
        prepared = self.core.prepare_dispatch(active["id"])
        active_wt = prepare_worktree(self.cfg, prepared["envelope"])["wsl"]
        self.assertTrue(os.path.isdir(active_wt))

        orphan = os.path.join(os.path.dirname(active_wt), "task_ghost")
        os.makedirs(orphan)
        with open(os.path.join(orphan, ".git"), "w", encoding="utf-8") as fh:
            fh.write("gitdir: /tmp/nowhere\n")

        for path in (source_wt, forked_wt, active_wt, orphan):
            self._stamp(path)
        self._backdate_db(source["id"])
        self._backdate_db(forked["id"])
        # recent 的工作树内容已变旧，但数据库完成时间仍是刚完成
        self._stamp(recent_wt)

        plan = self._by_path(plan_worktree_gc(self.core, self.cfg, older_than_days=7, now=self.now))
        self.assertEqual(plan[source_wt]["action"], "keep")
        self.assertEqual(plan[source_wt]["reason"], "fork-source")
        self.assertEqual(plan[forked_wt]["action"], "delete")
        self.assertEqual(plan[forked_wt]["reason"], "terminal")
        self.assertEqual(plan[active_wt]["action"], "keep")
        self.assertEqual(plan[active_wt]["reason"], "active")
        self.assertEqual(plan[orphan]["action"], "keep")
        self.assertEqual(plan[orphan]["reason"], "orphan")
        self.assertEqual(plan[recent_wt]["action"], "keep")
        self.assertEqual(plan[recent_wt]["reason"], "recent")

        shorter = self._by_path(
            plan_worktree_gc(self.core, self.cfg, older_than_days=0, now=time.time() + 60)
        )
        self.assertEqual(shorter[recent_wt]["action"], "delete")
        self.assertEqual(shorter[active_wt]["reason"], "active")
        self.assertEqual(shorter[source_wt]["reason"], "fork-source")

    def test_plan_detects_recent_nested_content_after_backdated_completion(self) -> None:
        task = self.core.submit_single({"goal": "深层改动", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        worktree = self._worktree(task["id"])
        nested_dir = os.path.join(worktree, "nested")
        os.makedirs(nested_dir)
        nested_file = os.path.join(nested_dir, "recent.txt")
        with open(nested_file, "w", encoding="utf-8") as fh:
            fh.write("fresh\n")
        self._stamp_dirs(worktree)
        self._backdate_db(task["id"])
        self.assertLess(
            os.path.getmtime(worktree),
            self.now - 7 * 86400,
            "顶层目录应已被改旧",
        )
        plan = self._by_path(plan_worktree_gc(self.core, self.cfg, older_than_days=7, now=self.now))
        self.assertEqual(plan[worktree]["action"], "keep")
        self.assertEqual(plan[worktree]["reason"], "recent")

        self._stamp(worktree)
        plan = self._by_path(plan_worktree_gc(self.core, self.cfg, older_than_days=7, now=self.now))
        self.assertEqual(plan[worktree]["action"], "delete")

    def test_apply_removes_clean_terminal_worktree_and_keeps_branch(self) -> None:
        task = self.core.submit_single({"goal": "可清理", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        done = self.core.get_task(task["id"])
        worktree = self._worktree(task["id"])
        self.assertTrue(os.path.isdir(worktree))
        self._stamp(worktree)
        self._backdate_db(task["id"])

        plan = plan_worktree_gc(self.core, self.cfg, older_than_days=7, now=self.now)
        target = self._by_path(plan)[worktree]
        self.assertEqual(target["action"], "delete")

        results = apply_worktree_gc(
            plan, self.cfg, self.core, older_than_days=7, now=self.now
        )
        matched = [item for item in results if item["path"] == worktree]
        self.assertEqual(len(matched), 1)
        self.assertTrue(matched[0]["ok"], matched[0].get("error"))
        self.assertFalse(os.path.isdir(worktree))
        branch = f"task/{task['id']}"
        branches = subprocess.run(
            ["git", "-C", self.repo, "branch", "--list", branch],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn(branch, branches)
        self.assertTrue(os.path.isfile(done["artifacts"]["summary"]))
        self.assertTrue(os.path.isfile(done["attempts"][0]["artifacts"]["log"]))

    def test_apply_refuses_dirty_worktree(self) -> None:
        task = self.core.submit_single({"goal": "有未提交改动", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        worktree = self._worktree(task["id"])
        with open(os.path.join(worktree, "dirty.txt"), "w", encoding="utf-8") as fh:
            fh.write("uncommitted\n")
        self._stamp(worktree)
        self._backdate_db(task["id"])

        plan = plan_worktree_gc(self.core, self.cfg, older_than_days=7, now=self.now)
        self.assertEqual(self._by_path(plan)[worktree]["action"], "delete")
        results = apply_worktree_gc(
            plan, self.cfg, self.core, older_than_days=7, now=self.now
        )
        matched = [item for item in results if item["path"] == worktree]
        self.assertEqual(len(matched), 1)
        self.assertFalse(matched[0]["ok"])
        self.assertTrue(matched[0].get("error"))
        self.assertTrue(os.path.isdir(worktree))

    def test_apply_rechecks_task_state_and_fork_after_plan(self) -> None:
        failed = self.core.submit_single(
            {
                "goal": "计划后被重试",
                "worker": "mock",
                "repo": self.repo,
                "checks": ["false"],
            }
        )
        drain(self.core, self.cfg)
        self.assertEqual(self.core.get_task(failed["id"])["status"], "failed")
        failed_wt = self._worktree(failed["id"])
        self._stamp(failed_wt)
        self._backdate_db(failed["id"])

        source = self.core.submit_single({"goal": "计划后被 fork", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        source_wt = self._worktree(source["id"])
        self._stamp(source_wt)
        self._backdate_db(source["id"])

        plan = plan_worktree_gc(self.core, self.cfg, older_than_days=7, now=self.now)
        by_path = self._by_path(plan)
        self.assertEqual(by_path[failed_wt]["action"], "delete")
        self.assertEqual(by_path[source_wt]["action"], "delete")

        self.core.retry_task(failed["id"])
        self.core.fork_task(source["id"], {"goal": "计划后新建 fork"})

        results = {
            item["path"]: item
            for item in apply_worktree_gc(
                plan, self.cfg, self.core, older_than_days=7, now=self.now
            )
        }
        self.assertFalse(results[failed_wt]["ok"])
        self.assertIn("状态", results[failed_wt]["error"])
        self.assertTrue(os.path.isdir(failed_wt))
        self.assertFalse(results[source_wt]["ok"])
        self.assertIn("fork", results[source_wt]["error"])
        self.assertTrue(os.path.isdir(source_wt))

    def test_apply_refuses_path_outside_worktrees_root(self) -> None:
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        plan = [
            {
                "action": "delete",
                "path": outside,
                "repo": self.repo,
            }
        ]
        results = apply_worktree_gc(plan, self.cfg, self.core, now=self.now)
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["ok"])
        self.assertIn("worktrees_root", results[0]["error"])
        self.assertTrue(os.path.isdir(outside))

    def test_cli_apply_requires_lock_and_reports_failure_exit_code(self) -> None:
        clean = self.core.submit_single({"goal": "CLI 可清理", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        clean_wt = self._worktree(clean["id"])
        self._stamp(clean_wt)
        self._backdate_db(clean["id"])

        dirty = self.core.submit_single({"goal": "CLI 脏工作树", "worker": "mock", "repo": self.repo})
        drain(self.core, self.cfg)
        dirty_wt = self._worktree(dirty["id"])
        with open(os.path.join(dirty_wt, "dirty.txt"), "w", encoding="utf-8") as fh:
            fh.write("uncommitted\n")
        self._stamp(dirty_wt)
        self._backdate_db(dirty["id"])

        argv = [
            "gc",
            "--apply",
            "--days",
            "7",
            "--db",
            self.cfg["db_path"],
            "--lock",
            self.cfg["lock_path"],
        ]
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch("tloom.__main__.load_config", return_value=self.cfg):
            scheduler = Scheduler(self.core, self.cfg)
            scheduler.acquire_lock()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    code = tloom_main(argv)
            finally:
                scheduler.release_lock()
                scheduler.stop()
            self.assertEqual(code, 2)
            self.assertIn("持有锁", err.getvalue())
            self.assertTrue(os.path.isdir(clean_wt))
            self.assertTrue(os.path.isdir(dirty_wt))

            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = tloom_main(argv)
            self.assertEqual(code, 1)
            self.assertIn('"removed"', out.getvalue())
            self.assertFalse(os.path.isdir(clean_wt))
            self.assertTrue(os.path.isdir(dirty_wt))


if __name__ == "__main__":
    unittest.main()

"""Deterministic orchestrator core. State transitions do not call models."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import uuid
from typing import Any

from tloom.adapter_main import build_prompt
from tloom.context import (
    build_dispatch_context,
    is_safe_context_key,
    refresh_context_for_tasks,
)
from tloom.db import Database, dumps, loads, now, row_run, row_task, row_template
from tloom.dispatch import has_check_command
from tloom.errors import CoreError
from tloom.history import (
    attempt_dir,
    attempt_paths,
    ensure_attempt_files,
    files_exist,
    read_texts,
    row_attempt,
    write_json,
    write_text,
)
from tloom.intelligence import sanitize_proposal
from tloom.paths import as_wsl
from tloom.worktree import is_ancestor, resolve_commit


TERMINAL = {"completed", "failed", "timeout", "cancelled"}
ACTIVE_LEASE = {"claimed", "running"}
CANCELLABLE = {"ready", "claimed", "running", "awaiting-approval"}
RETRIABLE = {"failed", "timeout", "cancelled"}
WORKERS_DEFAULT = {"grok", "agy", "codebuddy", "hermes", "mock"}

STATUS_SENTENCES = {
    "claim": "已领取步骤「{step}」",
    "dispatch": "已派发步骤「{step}」第 {attempt} 次尝试，Agent：{worker}",
    "awaiting-approval": "等待确认：{detail}",
    "approval-approved": "确认通过：{detail}",
    "approval-rejected": "确认被拒绝：{detail}",
    "retry": "步骤「{step}」重试：{detail}",
    "fail": "步骤「{step}」失败：{detail}",
    "timeout": "步骤「{step}」超时：{detail}",
    "complete": "步骤「{step}」已完成",
    "cancel": "步骤「{step}」已取消：{detail}",
    "fork": "{detail}",
}

SOFTWARE_DEV_STEPS = [
    {
        "key": "analyze",
        "name": "需求分析",
        "goal": "阅读仓库与目标，写出需求分析",
        "worker": "grok",
        "confirm_before": False,
        "confirm_after": False,
        "code_step": False,
        "acceptance": ["需求分析覆盖目标与约束"],
    },
    {
        "key": "design",
        "name": "方案设计",
        "goal": "根据需求分析给出实现方案",
        "worker": "grok",
        "confirm_before": False,
        "confirm_after": True,
        "code_step": False,
        "acceptance": ["方案可执行且风险已列出"],
    },
    {
        "key": "implement",
        "name": "开发实现",
        "goal": "按已确认方案改代码并留下本地提交",
        "worker": "grok",
        "confirm_before": False,
        "confirm_after": False,
        "code_step": True,
        "acceptance": ["改动留在任务分支，未 push"],
    },
    {
        "key": "review",
        "name": "代码检视",
        "goal": "检视上游提交的代码改动",
        "worker": "grok",
        "confirm_before": False,
        "confirm_after": True,
        "code_step": True,
        "acceptance": ["检视意见已记录"],
    },
    {
        "key": "verify",
        "name": "测试验收",
        "goal": "按同一份代码版本做测试验收",
        "worker": "grok",
        "confirm_before": False,
        "confirm_after": True,
        "code_step": True,
        "acceptance": ["验收结论已记录"],
    },
]


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def content_version(*parts: Any) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class Core:
    def __init__(self, db: Database, cfg: dict[str, Any]):
        self.db = db
        self.cfg = cfg
        self._inflight_guard = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}
        self._local = threading.local()
        self.seed_defaults()

    def _mark_dirty(self, task_id: str | None) -> None:
        if not task_id:
            return
        dirty = getattr(self._local, "dirty", None)
        if dirty is None:
            try:
                refresh_context_for_tasks(self.db, self.cfg, [str(task_id)])
            except Exception:
                pass
            return
        dirty.add(str(task_id))

    def _immediate(self, fn):
        """Run a write transaction, then sync context packs once the commit succeeded."""
        if getattr(self._local, "dirty", None) is not None:
            return self.db.immediate(fn)
        dirty: set[str] = set()
        self._local.dirty = dirty
        try:
            result = self.db.immediate(fn)
        except Exception:
            self._local.dirty = None
            raise
        self._local.dirty = None
        if dirty:
            try:
                refresh_context_for_tasks(self.db, self.cfg, sorted(dirty))
            except Exception as exc:
                print(f"context refresh failed: {exc}", file=sys.stderr)
        return result

    def seed_defaults(self) -> None:
        existing = self.db.query_one("SELECT template_id FROM templates LIMIT 1")
        if existing:
            return
        self.create_template(
            {
                "name": "软件开发",
                "worktree_mode": "per_step",
                "steps": SOFTWARE_DEV_STEPS,
            }
        )
        self.create_template(
            {
                "name": "单步执行",
                "worktree_mode": "per_step",
                "steps": [
                    {
                        "key": "run",
                        "name": "执行",
                        "goal": "完成用户目标",
                        "worker": "grok",
                        "confirm_before": False,
                        "confirm_after": True,
                        "code_step": True,
                        "acceptance": ["目标已完成且产物可复查"],
                    }
                ],
            }
        )

    # --- templates ---

    def create_template(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise CoreError("模板名称不能为空")
        steps = self._normalize_steps(payload.get("steps") or [])
        mode = payload.get("worktree_mode") or "per_step"
        if mode not in {"per_step", "per_run"}:
            raise CoreError("工作树策略只能是 per_step 或 per_run")
        template_id = payload.get("template_id") or new_id("tpl")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT MAX(version) AS version FROM templates WHERE template_id = ?",
                (template_id,),
            ).fetchone()
            version = int(row["version"] or 0) + 1
            conn.execute(
                """
                INSERT INTO templates(template_id, version, name, worktree_mode, steps_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (template_id, version, name, mode, dumps(steps), now()),
            )
            return {"template_id": template_id, "version": version}

        created = self._immediate(write)
        return self.get_template(created["template_id"], created["version"])

    def list_templates(self) -> list[dict[str, Any]]:
        rows = self.db.query(
            """
            SELECT t.* FROM templates t
            JOIN (
              SELECT template_id, MAX(version) AS version
              FROM templates GROUP BY template_id
            ) latest
            ON t.template_id = latest.template_id AND t.version = latest.version
            ORDER BY t.created_at
            """
        )
        return [row_template(row) for row in rows]

    def get_template(self, template_id: str, version: int | None = None) -> dict[str, Any]:
        if version is None:
            row = self.db.query_one(
                "SELECT * FROM templates WHERE template_id = ? ORDER BY version DESC LIMIT 1",
                (template_id,),
            )
        else:
            row = self.db.query_one(
                "SELECT * FROM templates WHERE template_id = ? AND version = ?",
                (template_id, version),
            )
        if not row:
            raise CoreError("模板不存在", status=404)
        return row_template(row)

    # --- runs / drafts ---

    def create_draft(self, payload: dict[str, Any]) -> dict[str, Any]:
        template_id = payload.get("template_id")
        if not template_id:
            raise CoreError("缺少 template_id")
        template = self.get_template(str(template_id), payload.get("template_version"))
        steps = self._normalize_steps(payload.get("steps") or template["steps"])
        mode = payload.get("worktree_mode") or template["worktree_mode"]
        if mode not in {"per_step", "per_run"}:
            raise CoreError("工作树策略只能是 per_step 或 per_run")
        run_id = new_id("run")
        name = str(payload.get("name") or template["name"])

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO runs(
                  run_id, name, template_id, template_version, status, goal, repo, base_ref,
                  start_commit, worktree_mode, steps_json, revision, created_at
                ) VALUES (?, ?, ?, ?, 'draft', ?, ?, ?, NULL, ?, ?, 1, ?)
                """,
                (
                    run_id,
                    name,
                    template["template_id"],
                    template["version"],
                    payload.get("goal") or "",
                    payload.get("repo") or self.cfg.get("default_repo"),
                    payload.get("base_ref") or self.cfg.get("default_base_ref") or "HEAD",
                    mode,
                    dumps(steps),
                    now(),
                ),
            )

        self._immediate(write)
        return self.get_run(run_id)

    def list_runs(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM runs ORDER BY created_at DESC")
        return [self._run_view(row_run(row), include_steps=False) for row in rows]

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        if not row:
            raise CoreError("运行不存在", status=404)
        return self._run_view(row_run(row), include_steps=True)

    def save_run(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        def write(conn: sqlite3.Connection) -> None:
            run = self._require_run(conn, run_id)
            expected = payload.get("revision")
            if expected is None or int(expected) != int(run["revision"]):
                raise CoreError("版本冲突，请刷新后再改", code="conflict", status=409)
            if run["status"] == "draft":
                steps = self._normalize_steps(payload.get("steps") or loads(run["steps_json"], []))
                mode = payload.get("worktree_mode") or run["worktree_mode"]
                if mode not in {"per_step", "per_run"}:
                    raise CoreError("工作树策略只能是 per_step 或 per_run")
                conn.execute(
                    """
                    UPDATE runs SET name=?, goal=?, repo=?, base_ref=?, worktree_mode=?,
                      steps_json=?, revision=revision+1
                    WHERE run_id=?
                    """,
                    (
                        payload.get("name") or run["name"],
                        payload.get("goal") if payload.get("goal") is not None else run["goal"],
                        payload.get("repo") or run["repo"],
                        payload.get("base_ref") or run["base_ref"],
                        mode,
                        dumps(steps),
                        run_id,
                    ),
                )
                return
            if run["status"] not in {"running", "awaiting-approval"}:
                raise CoreError("当前运行不可修改")
            self._edit_unstarted(conn, run, payload)
            for row in conn.execute("SELECT id FROM tasks WHERE parent = ?", (run_id,)):
                self._mark_dirty(row["id"])

        self._immediate(write)
        return self.get_run(run_id)

    def start_run(self, run_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}

        def write(conn: sqlite3.Connection) -> None:
            run = self._require_run(conn, run_id)
            if run["status"] != "draft":
                existing = conn.execute(
                    "SELECT id FROM tasks WHERE parent = ? LIMIT 1", (run_id,)
                ).fetchone()
                if existing:
                    return
                raise CoreError("只有草稿可以启动")
            expected = payload.get("revision")
            if expected is None or int(expected) != int(run["revision"]):
                raise CoreError("版本冲突，请刷新后再启动", code="conflict", status=409)
            steps = self._normalize_steps(loads(run["steps_json"], []))
            if not steps:
                raise CoreError("至少需要一个步骤")
            if not str(run["goal"] or "").strip():
                raise CoreError("运行目标不能为空")
            if run["worktree_mode"] not in {"per_step", "per_run"}:
                raise CoreError("工作树策略只能是 per_step 或 per_run")
            repo = run["repo"]
            if not repo or not os.path.isdir(self._repo_wsl(repo)):
                raise CoreError("仓库不存在，无法启动")
            start_commit = self._resolve_start_commit(repo, run["base_ref"])
            if not start_commit:
                raise CoreError("无法解析起始提交，无法启动")
            created_ids: list[str] = []
            prev_id = None
            ts = now()
            for index, step in enumerate(steps):
                task_id = f"{run_id}-s{index + 1}"
                depends = [prev_id] if prev_id else []
                self._insert_task(
                    conn,
                    {
                        "id": task_id,
                        "parent": run_id,
                        "step_key": step["key"],
                        "step_index": index,
                        "step_name": step["name"],
                        "goal": self._step_goal(run["goal"], step),
                        "repo": repo,
                        "base_ref": run["base_ref"],
                        "worktree_mode": run["worktree_mode"],
                        "depends_on": depends,
                        "inputs": [],
                        "worker": step["worker"],
                        "model": step.get("model") or "auto",
                        "constraints": step.get("constraints")
                        or {
                            "allow_worktree_edit": True,
                            "push": "forbidden",
                            "timeout_minutes": self.cfg.get("default_timeout_minutes", 20),
                        },
                        "acceptance": step.get("acceptance") or [],
                        "checks": step.get("checks") or [],
                        "retry_policy": step.get("retry_policy"),
                        "confirm_before": step.get("confirm_before"),
                        "confirm_after": step.get("confirm_after"),
                        "code_step": step.get("code_step", True),
                        "input_commit": start_commit,
                    },
                    known_ids=set(created_ids),
                    ts=ts,
                )
                created_ids.append(task_id)
                prev_id = task_id
            conn.execute(
                """
                UPDATE runs SET status='running', start_commit=?, started_at=?, revision=revision+1
                WHERE run_id=?
                """,
                (start_commit, ts, run_id),
            )
            self._refresh_run(conn, run_id)

        self._immediate(write)
        return self.get_run(run_id)

    def submit_single(self, payload: dict[str, Any]) -> dict[str, Any]:
        proposal = sanitize_proposal(payload, self.cfg)
        if not proposal["goal"]:
            raise CoreError("任务目标不能为空")
        raw_id = payload.get("id")
        if raw_id not in (None, ""):
            task_id = str(raw_id).strip()
            if not is_safe_context_key(task_id):
                raise CoreError("任务 id 不合法", status=400)
        else:
            task_id = new_id("task")

        def write(conn: sqlite3.Connection) -> None:
            parent = proposal.get("parent")
            if parent not in (None, ""):
                parent = str(parent).strip()
                if not is_safe_context_key(parent):
                    raise CoreError("父运行标识不合法", status=400)
                if not conn.execute(
                    "SELECT 1 FROM runs WHERE run_id = ?", (parent,)
                ).fetchone():
                    raise CoreError("父运行不存在", status=404)
            else:
                parent = None
            self._insert_task(
                conn,
                {
                    **proposal,
                    "id": task_id,
                    "parent": parent,
                    "step_name": proposal.get("step_name") or "单步任务",
                    "code_step": True,
                },
            )

        self._immediate(write)
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not row:
            raise CoreError("任务不存在", status=404)
        task = row_task(row)
        task["approvals"] = [
            dict(item)
            for item in self.db.query(
                "SELECT * FROM approvals WHERE task_id = ? ORDER BY created_at",
                (task_id,),
            )
        ]
        task["attempts"] = self.list_attempts(task_id)
        task["events"] = self.list_events(task_id)
        return task

    def list_tasks(self, singles_only: bool = False) -> list[dict[str, Any]]:
        if singles_only:
            rows = self.db.query(
                "SELECT * FROM tasks WHERE parent IS NULL ORDER BY created_at DESC"
            )
        else:
            rows = self.db.query("SELECT * FROM tasks ORDER BY created_at DESC")
        return [row_task(row) for row in rows]

    def get_approval(self, approval_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,))
        if not row:
            raise CoreError("确认记录不存在", status=404)
        return dict(row)

    def list_approvals(self, status: str | None = "pending") -> list[dict[str, Any]]:
        if status:
            rows = self.db.query(
                "SELECT * FROM approvals WHERE status = ? ORDER BY created_at",
                (status,),
            )
        else:
            rows = self.db.query("SELECT * FROM approvals ORDER BY created_at DESC")
        return [dict(row) for row in rows]

    # --- manual control: cancel / retry ---

    def cancel_task(self, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        reason = str(payload.get("reason") or "").strip() or "用户取消"

        def write(conn: sqlite3.Connection) -> None:
            task = self._require_task(conn, task_id)
            if task["status"] not in CANCELLABLE:
                raise CoreError("步骤已结束，不能取消", code="conflict", status=409)
            self._cancel_task_row(conn, task, reason)

        self._immediate(write)
        self._signal_inflight([task_id])
        return self.get_task(task_id)

    def cancel_run(self, run_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        reason = str(payload.get("reason") or "").strip() or "用户取消运行"

        def write(conn: sqlite3.Connection) -> list[str]:
            run = self._require_run(conn, run_id)
            if run["status"] == "draft":
                raise CoreError("草稿尚未启动，不能取消", code="conflict", status=409)
            tasks = conn.execute(
                "SELECT * FROM tasks WHERE parent = ? ORDER BY step_index",
                (run_id,),
            ).fetchall()
            if not tasks:
                raise CoreError("运行没有步骤任务", code="conflict", status=409)
            cancelled: list[str] = []
            for task in tasks:
                if task["status"] in CANCELLABLE and self._cancel_task_row(conn, task, reason, cascade=False):
                    cancelled.append(task["id"])
            if not cancelled:
                raise CoreError("运行已结束，没有可取消的步骤", code="conflict", status=409)
            self._refresh_run(conn, run_id)
            for task_id in cancelled:
                self._mark_dirty(task_id)
            return cancelled

        cancelled = self._immediate(write)
        self._signal_inflight(cancelled)
        return {"run": self.get_run(run_id), "cancelled": cancelled}

    def retry_task(self, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        def write(conn: sqlite3.Connection) -> None:
            task = self._require_task(conn, task_id)
            status = task["status"]
            if status == "awaiting-approval":
                raise CoreError("等待确认的步骤不能重试，请先同意或拒绝", code="conflict", status=409)
            if status == "completed":
                raise CoreError("已完成的步骤不需要重试；如需继续请 fork", code="conflict", status=409)
            if status not in RETRIABLE:
                raise CoreError("步骤仍在排队或执行中，不能重试", code="conflict", status=409)
            if not self._deps_completed(conn, loads(task["depends_on"], [])):
                raise CoreError("前置尚未完成，不能重试该步骤", code="conflict", status=409)
            ts = now()
            conn.execute(
                """
                UPDATE tasks SET status='ready', leased_until=NULL, error_type=NULL,
                  error_message=NULL, updated_at=?
                WHERE id=? AND status=?
                """,
                (ts, task_id, status),
            )
            self._add_event(conn, task, "retry", "手动重试")
            if task["parent"]:
                self._refresh_run(conn, task["parent"])
            self._mark_dirty(task_id)

        self._immediate(write)
        return self.get_task(task_id)

    # --- scheduler primitives ---

    def register_inflight(self, task_id: str) -> threading.Event:
        """Track a dispatched execution so cancel can stop it and claims skip it."""
        event = threading.Event()
        with self._inflight_guard:
            existing = self._inflight.get(task_id)
            if existing is not None:
                raise CoreError("任务已有进行中的派发", code="conflict", status=409)
            self._inflight[task_id] = event
        row = self.db.query_one("SELECT status FROM tasks WHERE id = ?", (task_id,))
        if not row or row["status"] not in {"claimed", "running"}:
            event.set()
        return event

    def unregister_inflight(self, task_id: str, event: threading.Event | None = None) -> None:
        with self._inflight_guard:
            current = self._inflight.get(task_id)
            if current is None:
                return
            if event is not None and current is not event:
                return
            del self._inflight[task_id]

    def inflight_task_ids(self) -> set[str]:
        with self._inflight_guard:
            return set(self._inflight)

    def _signal_inflight(self, task_ids: list[str]) -> None:
        with self._inflight_guard:
            events = [self._inflight[task_id] for task_id in task_ids if task_id in self._inflight]
        for event in events:
            event.set()

    def recover_leases(self, skip_ids: set[str] | None = None) -> list[str]:
        recovered: list[str] = []
        skip_ids = skip_ids or set()

        def write(conn: sqlite3.Connection) -> None:
            ts = now()
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status IN ('claimed', 'running')
                  AND leased_until IS NOT NULL
                  AND leased_until < ?
                """,
                (ts,),
            ).fetchall()
            limit = int(self.cfg.get("lease_recovery_limit", 3))
            for row in rows:
                if row["id"] in skip_ids:
                    continue
                count = int(row["lease_recovery_count"] or 0) + 1
                if count > limit:
                    conn.execute(
                        """
                        UPDATE tasks SET status='failed', error_type='lease-exhausted',
                          error_message='租约收回次数超限', leased_until=NULL,
                          lease_recovery_count=?, updated_at=?
                        WHERE id=?
                        """,
                        (count, ts, row["id"]),
                    )
                    self._settle_pending_messages(conn, row["id"])
                    self._cascade(conn, row["id"])
                else:
                    conn.execute(
                        """
                        UPDATE tasks SET status='ready', leased_until=NULL,
                          lease_recovery_count=?, updated_at=?
                        WHERE id=?
                        """,
                        (count, ts, row["id"]),
                    )
                recovered.append(row["id"])
                self._mark_dirty(row["id"])
                self._close_attempt(
                    conn,
                    row,
                    "failed" if count > limit else "incomplete",
                    error_type="lease-exhausted" if count > limit else "lease-recovered",
                    error_message="租约收回次数超限" if count > limit else "租约到期，尝试未完成",
                )
                if row["parent"]:
                    self._refresh_run(conn, row["parent"])
            self._recover_open_attempts(conn)

        self._immediate(write)
        return recovered

    def claim_one(self, exclude_ids: set[str] | None = None) -> dict[str, Any] | None:
        def write(conn: sqlite3.Connection) -> dict[str, Any] | None:
            ts = now()
            leased_until = ts + float(self.cfg.get("lease_seconds", 120))
            max_concurrent = int(self.cfg.get("max_concurrent", 3))
            active = conn.execute(
                """
                SELECT COUNT(*) AS n FROM tasks
                WHERE status IN ('claimed', 'running')
                  AND leased_until IS NOT NULL
                  AND leased_until > ?
                """,
                (ts,),
            ).fetchone()["n"]
            if active >= max_concurrent:
                return None
            blocked = set(exclude_ids or ())
            blocked |= self.inflight_task_ids()
            candidates = conn.execute(
                "SELECT * FROM tasks WHERE status = 'ready' ORDER BY created_at, step_index"
            ).fetchall()
            chosen = None
            for row in candidates:
                if row["id"] in blocked:
                    continue
                if self._deps_completed(conn, loads(row["depends_on"], [])):
                    chosen = row
                    break
            if not chosen:
                return None
            conn.execute(
                """
                UPDATE tasks SET status='claimed', leased_until=?,
                  first_claimed_at=COALESCE(first_claimed_at, ?), updated_at=?
                WHERE id=? AND status='ready'
                """,
                (leased_until, ts, ts, chosen["id"]),
            )
            fresh = conn.execute("SELECT * FROM tasks WHERE id = ?", (chosen["id"],)).fetchone()
            if not fresh or fresh["status"] != "claimed":
                return None
            self._add_event(conn, fresh, "claim", "任务已领取")
            self._mark_dirty(fresh["id"])
            return row_task(fresh)

        return self._immediate(write)

    def renew_lease(self, task_id: str) -> None:
        def write(conn: sqlite3.Connection) -> None:
            ts = now()
            conn.execute(
                """
                UPDATE tasks SET leased_until=?, updated_at=?
                WHERE id=? AND status IN ('claimed', 'running')
                """,
                (ts + float(self.cfg.get("lease_seconds", 120)), ts, task_id),
            )

        self._immediate(write)

    def prepare_dispatch(self, task_id: str) -> dict[str, Any]:
        """After claim: maybe wait for before-approval, otherwise mark running."""

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            task = self._require_task(conn, task_id)
            if task["status"] != "claimed":
                raise CoreError("任务不在 claimed 状态")
            self._mark_dirty(task_id)
            if task["confirm_before"] and not self._approved(conn, task, "before", "start"):
                self._await_approval(
                    conn,
                    task,
                    timing="before",
                    action="start",
                    summary=f"确认启动步骤「{task['step_name'] or task['id']}」",
                )
                return {"action": "await", "task": row_task(self._require_task(conn, task_id))}
            try:
                input_commit = self._resolve_input_commit(conn, task)
            except CoreError as exc:
                self._fail_or_retry(conn, task, "failed", "worktree-conflict", exc.message)
                return {"action": "blocked", "task": row_task(self._require_task(conn, task_id))}
            constraints = loads(task["constraints_json"], {})
            if constraints.get("code_step", True) and task["repo"] and not input_commit:
                self._fail_or_retry(conn, task, "failed", "worktree-conflict", "缺少 input_commit，停止交接")
                return {"action": "blocked", "task": row_task(self._require_task(conn, task_id))}
            ts = now()
            conn.execute(
                """
                UPDATE tasks SET status='running', input_commit=?, attempt=attempt+1, updated_at=?
                WHERE id=?
                """,
                (input_commit, ts, task_id),
            )
            if task["parent"]:
                self._refresh_run(conn, task["parent"])
            fresh = row_task(self._require_task(conn, task_id))
            envelope = self._envelope(conn, fresh)
            self._open_attempt(conn, fresh, envelope)
            return {"action": "dispatch", "task": fresh, "envelope": envelope}

        return self._immediate(write)

    def apply_result(self, task_id: str, result: dict[str, Any]) -> dict[str, Any]:
        def write(conn: sqlite3.Connection) -> None:
            task = self._require_task(conn, task_id)
            if task["status"] not in {"claimed", "running"}:
                return
            incoming_attempt = result.get("attempt")
            if incoming_attempt is not None and int(incoming_attempt) != int(task["attempt"] or 0):
                return
            self._mark_dirty(task_id)
            status = result.get("status") or "failed"
            ts = now()
            conn.execute(
                "UPDATE tasks SET result_json=?, updated_at=? WHERE id=?",
                (dumps(result), ts, task_id),
            )
            task = self._require_task(conn, task_id)
            artifacts = self._finalize_attempt_files(task, result)
            self._record_role_reply(conn, task, artifacts)
            if status == "timeout":
                error = result.get("error") or {}
                self._fail_or_retry(conn, task, "timeout", "timeout", error.get("message") or "执行超时")
                self._sync_attempt_status(conn, task_id)
                return
            if status == "awaiting-approval":
                worker = str(task["worker"] or "")
                if worker not in (self.cfg.get("during_enabled_workers") or []):
                    self._fail_or_retry(
                        conn,
                        task,
                        "failed",
                        "permission-denied",
                        f"执行中确认未对 {worker} 开启（D2）",
                    )
                    self._sync_attempt_status(conn, task_id)
                    return
                request = result.get("approval_request") or {}
                action = str(request.get("action") or "permission")
                constraints = loads(task["constraints_json"], {})
                if action == "push" and str(constraints.get("push") or "forbidden") == "forbidden":
                    self._fail_or_retry(
                        conn,
                        task,
                        "failed",
                        "permission-denied",
                        "push 约束为 forbidden，不能申请执行中确认",
                    )
                    self._sync_attempt_status(conn, task_id)
                    return
                self._await_approval(
                    conn,
                    task,
                    timing="during",
                    action=action,
                    summary=str(request.get("summary") or "执行中需要确认"),
                    content=str(request.get("content_version") or content_version(request)),
                )
                self._sync_attempt_status(conn, task_id)
                return
            if status != "success":
                error = result.get("error") or {}
                self._fail_or_retry(
                    conn,
                    task,
                    "failed",
                    str(error.get("type") or "agent-error"),
                    str(error.get("message") or "执行失败"),
                )
                self._sync_attempt_status(conn, task_id)
                return
            output_commit = result.get("output_commit")
            artifacts = artifacts or result.get("artifacts") or {}
            constraints = loads(task["constraints_json"], {})
            if constraints.get("code_step", True) and task["repo"]:
                if not output_commit:
                    self._fail_or_retry(conn, task, "failed", "worktree-conflict", "缺少 output_commit，停止交接")
                    self._sync_attempt_status(conn, task_id)
                    return
                try:
                    resolve_commit(task["repo"], output_commit)
                    if task["input_commit"] and not is_ancestor(
                        as_wsl(task["repo"]), task["input_commit"], output_commit
                    ):
                        raise CoreError("output_commit 不是输入提交的后代，停止交接", code="worktree-conflict")
                except CoreError as exc:
                    self._fail_or_retry(conn, task, "failed", "worktree-conflict", exc.message)
                    self._sync_attempt_status(conn, task_id)
                    return
            conn.execute(
                """
                UPDATE tasks SET output_commit=?, artifacts_json=?, updated_at=?
                WHERE id=?
                """,
                (output_commit, dumps(artifacts or loads(task["artifacts_json"], {})), ts, task_id),
            )
            self._record_attempt_output(conn, task, output_commit, artifacts)
            task = self._require_task(conn, task_id)
            if task["confirm_after"] and not self._approved(conn, task, "after", "review"):
                self._await_approval(
                    conn,
                    task,
                    timing="after",
                    action="review",
                    summary=f"复核步骤「{task['step_name'] or task['id']}」的产物",
                )
                self._sync_attempt_status(conn, task_id)
                return
            self._accept_or_complete(conn, task, result)
            self._sync_attempt_status(conn, task_id)

        self._immediate(write)
        return self.get_task(task_id)

    def decide_approval(self, approval_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        decision = payload.get("decision")
        if decision not in {"approved", "rejected"}:
            raise CoreError("决定只能是 approved 或 rejected")
        actor = str(payload.get("actor") or "").strip()
        source = str(payload.get("source") or "client")
        if not actor:
            raise CoreError("缺少决策者")
        allowed = self.cfg.get("allowed_actors") or []
        if allowed and actor not in allowed:
            raise CoreError("决策者不在允许名单", code="forbidden", status=403)
        expired_error: CoreError | None = None

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            nonlocal expired_error
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if not row:
                raise CoreError("确认记录不存在", status=404)
            self._mark_dirty(row["task_id"])
            if row["status"] == "expired":
                raise CoreError("确认已过期", code="expired", status=409)
            if row["status"] == "cancelled":
                raise CoreError("确认已取消", code="cancelled", status=409)
            if row["status"] != "pending":
                return dict(row)
            ts = now()
            if row["expires_at"] and row["expires_at"] < ts:
                conn.execute(
                    "UPDATE approvals SET status='expired' WHERE approval_id=?",
                    (approval_id,),
                )
                task = self._require_task(conn, row["task_id"])
                self._reissue_if_waiting(conn, task)
                expired_error = CoreError("确认已过期", code="expired", status=409)
                return dict(
                    conn.execute(
                        "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
                    ).fetchone()
                )
            expected = payload.get("content_version")
            if not expected:
                raise CoreError("缺少确认内容版本", code="conflict", status=409)
            if expected != row["content_version"]:
                raise CoreError("确认内容已变化", code="conflict", status=409)
            task = self._require_task(conn, row["task_id"])
            if int(task["revision"]) != int(row["task_revision"]):
                conn.execute(
                    "UPDATE approvals SET status='expired' WHERE approval_id=?",
                    (approval_id,),
                )
                self._reissue_if_waiting(conn, task)
                expired_error = CoreError("步骤版本已变化", code="conflict", status=409)
                return dict(
                    conn.execute(
                        "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
                    ).fetchone()
                )
            conn.execute(
                """
                UPDATE approvals SET status=?, decided_by=?, decided_source=?, decided_at=?
                WHERE approval_id=? AND status='pending'
                """,
                (decision, actor, source, ts, approval_id),
            )
            self._add_event(
                conn,
                task,
                "approval",
                f"{row['timing']} {row['action']} {decision}",
                message_kind="approval-approved" if decision == "approved" else "approval-rejected",
                message_text=STATUS_SENTENCES[
                    "approval-approved" if decision == "approved" else "approval-rejected"
                ].format(detail=row["summary"]),
            )
            if decision == "rejected":
                conn.execute(
                    """
                    UPDATE tasks SET status='cancelled', leased_until=NULL,
                      error_type='approval-rejected', error_message=?, updated_at=?
                    WHERE id=?
                    """,
                    (f"确认被拒绝: {row['action']}", ts, task["id"]),
                )
                self._settle_pending_messages(conn, task["id"])
                self._cascade(conn, task["id"])
            else:
                if row["timing"] in {"before", "during"}:
                    conn.execute(
                        """
                        UPDATE tasks SET status='ready', leased_until=NULL, updated_at=?
                        WHERE id=?
                        """,
                        (ts, task["id"]),
                    )
                else:
                    result = loads(task["result_json"], {}) or {}
                    self._accept_or_complete(conn, self._require_task(conn, task["id"]), result)
            if task["parent"]:
                self._refresh_run(conn, task["parent"])
            self._sync_attempt_status(conn, task["id"])
            fresh = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return dict(fresh)

        decided = self._immediate(write)
        if expired_error:
            raise expired_error
        return decided

    def expire_approvals(self) -> None:
        def write(conn: sqlite3.Connection) -> None:
            ts = now()
            conn.execute(
                "UPDATE approvals SET status='expired' WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?",
                (ts,),
            )
            waiting = conn.execute(
                "SELECT * FROM tasks WHERE status = 'awaiting-approval'"
            ).fetchall()
            for task in waiting:
                self._mark_dirty(task["id"])
                self._reissue_if_waiting(conn, task)

        self._immediate(write)

    def remember_inbound(self, platform: str, message_id: str, session_id: str, sender: str, raw: str) -> bool:
        def write(conn: sqlite3.Connection) -> bool:
            try:
                conn.execute(
                    """
                    INSERT INTO inbound(platform, message_id, session_id, sender, raw, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (platform, message_id, session_id, sender, raw, now()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

        return self._immediate(write)

    def forget_inbound(self, platform: str, message_id: str) -> None:
        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM inbound WHERE platform = ? AND message_id = ?",
                (platform, message_id),
            )

        self._immediate(write)

    def enqueue_notification(self, channel: str, payload: dict[str, Any]) -> None:
        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO notifications(channel, payload, status, attempts, created_at)
                VALUES (?, ?, 'pending', 0, ?)
                """,
                (channel, dumps(payload), now()),
            )

        self._immediate(write)

    def pending_notifications(self) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM notifications WHERE status = 'pending' ORDER BY id"
        )
        return [dict(row) for row in rows]

    def mark_notification(self, notification_id: int, status: str) -> None:
        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE notifications SET status=?, attempts=attempts+1 WHERE id=?",
                (status, notification_id),
            )

        self._immediate(write)

    # --- internals ---

    def _normalize_steps(self, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(steps, list) or not steps:
            raise CoreError("步骤清单不能为空")
        allowed = set(self.cfg.get("allowed_workers") or WORKERS_DEFAULT)
        normalized = []
        seen = set()
        for index, step in enumerate(steps):
            worker = step.get("worker") or "grok"
            if worker not in allowed:
                raise CoreError(f"worker 不在名单内: {worker}")
            key = str(step.get("key") or f"step-{index + 1}")
            if key in seen:
                raise CoreError(f"步骤标识重复: {key}")
            seen.add(key)
            constraints = dict(step.get("constraints") or {})
            push = constraints.get("push") or "forbidden"
            if push == "allowed":
                push = "approval-required"
            if push not in {"forbidden", "approval-required"}:
                push = "forbidden"
            constraints["push"] = push
            constraints.setdefault("allow_worktree_edit", True)
            timeout = constraints.get("timeout_minutes", self.cfg.get("default_timeout_minutes", 20))
            try:
                timeout = int(timeout)
            except (TypeError, ValueError):
                timeout = int(self.cfg.get("default_timeout_minutes", 20))
            timeout = max(
                int(self.cfg.get("timeout_min", 1)),
                min(int(self.cfg.get("timeout_max", 180)), timeout),
            )
            constraints["timeout_minutes"] = timeout
            code_step = bool(step.get("code_step", constraints.get("code_step", True)))
            constraints["code_step"] = code_step
            acceptance = list(step.get("acceptance") or [])
            checks = list(step.get("checks") or [])
            if not any(str(item).strip() for item in acceptance) and not has_check_command(checks):
                step_label = str(step.get("name") or key)
                raise CoreError(
                    f"步骤「{step_label}」缺少可判定验收项：acceptance 与 checks 不能同时为空"
                )
            normalized.append(
                {
                    "key": key,
                    "name": str(step.get("name") or key),
                    "goal": str(step.get("goal") or step.get("instruction") or ""),
                    "worker": worker,
                    "model": step.get("model") or "auto",
                    "confirm_before": bool(step.get("confirm_before")),
                    "confirm_after": bool(step.get("confirm_after")),
                    "code_step": code_step,
                    "acceptance": acceptance,
                    "checks": checks,
                    "constraints": constraints,
                    "retry_policy": step.get("retry_policy"),
                    "inputs": list(step.get("inputs") or []),
                }
            )
        return normalized

    def _insert_task(
        self,
        conn: sqlite3.Connection,
        payload: dict[str, Any],
        known_ids: set[str] | None = None,
        ts: float | None = None,
    ) -> None:
        task_id = payload["id"]
        if conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone():
            raise CoreError(f"任务 id 已存在: {task_id}")
        depends = list(payload.get("depends_on") or [])
        if task_id in depends:
            raise CoreError("depends_on 成环")
        known_ids = set(known_ids or [])
        existing_ids = {
            row["id"] for row in conn.execute("SELECT id FROM tasks").fetchall()
        } | known_ids
        for dep in depends:
            if dep not in existing_ids:
                raise CoreError(f"depends_on 指向不存在的任务 id: {dep}")
        graph = {
            row["id"]: loads(row["depends_on"], [])
            for row in conn.execute("SELECT id, depends_on FROM tasks").fetchall()
        }
        graph[task_id] = depends
        if self._has_cycle(graph):
            raise CoreError("depends_on 成环")
        status = "ready"
        error_type = None
        error_message = None
        for dep in depends:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (dep,)).fetchone()
            if row and self._no_longer_completes(row):
                status = "failed"
                error_type = "dependency-failed"
                error_message = f"前置 {dep} 不再完成"
                break
        constraints = dict(payload.get("constraints") or {})
        constraints["code_step"] = bool(payload.get("code_step", constraints.get("code_step", True)))
        retry_policy = payload.get("retry_policy")
        remaining = None
        if retry_policy:
            remaining = int(retry_policy.get("max_retries") or retry_policy.get("remaining") or 0)
        ts = ts or now()
        artifacts = payload.get("artifacts") or {
            "diff": f"out/{task_id}.diff",
            "summary": f"out/{task_id}.md",
            "log": f"out/{task_id}.log",
        }
        conn.execute(
            """
            INSERT INTO tasks(
              id, parent, step_key, step_index, step_name, goal, repo, base_ref, worktree_mode,
              depends_on, inputs, worker, model, constraints_json, acceptance_json, checks_json,
              artifacts_json, retry_policy_json, retry_remaining, status, revision, first_claimed_at,
              leased_until, lease_recovery_count, input_commit, output_commit, confirm_before,
              confirm_after, error_type, error_message, result_json, forked_from_task_id,
              forked_from_attempt, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL, 0, ?, NULL, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
            """,
            (
                task_id,
                payload.get("parent"),
                payload.get("step_key"),
                payload.get("step_index"),
                payload.get("step_name"),
                payload.get("goal"),
                payload.get("repo"),
                payload.get("base_ref"),
                payload.get("worktree_mode") or "per_step",
                dumps(depends),
                dumps(payload.get("inputs") or []),
                payload.get("worker") or "grok",
                payload.get("model") or "auto",
                dumps(constraints),
                dumps(payload.get("acceptance") or []),
                dumps(payload.get("checks") or []),
                dumps(artifacts),
                dumps(retry_policy) if retry_policy else None,
                remaining,
                status,
                payload.get("input_commit"),
                1 if payload.get("confirm_before") else 0,
                1 if payload.get("confirm_after") else 0,
                error_type,
                error_message,
                payload.get("forked_from_task_id"),
                payload.get("forked_from_attempt"),
                ts,
                ts,
            ),
        )
        if payload.get("forked_from_task_id"):
            self._add_event(
                conn,
                {"id": task_id, "parent": payload.get("parent"), "attempt": 0},
                "fork",
                f"从 {payload.get('forked_from_task_id')}#{payload.get('forked_from_attempt')} 分出",
            )
        self._mark_dirty(task_id)

    def _edit_unstarted(self, conn: sqlite3.Connection, run: sqlite3.Row, payload: dict[str, Any]) -> None:
        incoming = payload.get("steps")
        if incoming is None:
            raise CoreError("缺少步骤配置")
        steps = self._normalize_steps(incoming)
        current_rows = conn.execute(
            "SELECT * FROM tasks WHERE parent = ? ORDER BY step_index",
            (run["run_id"],),
        ).fetchall()
        current = {row["step_key"]: row for row in current_rows}
        new_keys = [step["key"] for step in steps]
        old_keys = [row["step_key"] for row in current_rows]
        if sorted(new_keys) != sorted(old_keys):
            raise CoreError("运行开始后第一版不增删步骤，只能改未开始步骤的内容与顺序")
        started_keys = [row["step_key"] for row in current_rows if row["first_claimed_at"] is not None]
        if started_keys != new_keys[: len(started_keys)]:
            raise CoreError("不能改已启动步骤的顺序")
        for step in steps:
            row = current.get(step["key"])
            if not row:
                raise CoreError("运行开始后第一版不增删步骤")
            new_goal = self._step_goal(payload.get("goal") or run["goal"], step)
            changed = (
                row["goal"] != new_goal
                or row["step_name"] != step["name"]
                or row["worker"] != step["worker"]
                or (row["model"] or "auto") != (step.get("model") or "auto")
                or bool(row["confirm_before"]) != step["confirm_before"]
                or bool(row["confirm_after"]) != step["confirm_after"]
                or bool(loads(row["constraints_json"], {}).get("code_step", True)) != step["code_step"]
                or loads(row["acceptance_json"], []) != step["acceptance"]
                or loads(row["checks_json"], []) != step["checks"]
                or loads(row["constraints_json"], {}) != step["constraints"]
                or loads(row["retry_policy_json"], None) != step.get("retry_policy")
                or row["step_index"] != new_keys.index(step["key"])
            )
            if not changed:
                continue
            if row["status"] != "ready" or row["first_claimed_at"] is not None:
                raise CoreError("只能修改尚未领取的后续步骤", code="conflict", status=409)
            if payload.get("step_revisions") and step["key"] in payload["step_revisions"]:
                if int(payload["step_revisions"][step["key"]]) != int(row["revision"]):
                    raise CoreError("步骤版本冲突，请刷新", code="conflict", status=409)
        # Apply order and field updates.
        key_to_id = {row["step_key"]: row["id"] for row in current.values()}
        for index, step in enumerate(steps):
            row = current[step["key"]]
            prev_id = key_to_id[steps[index - 1]["key"]] if index else None
            depends = [prev_id] if prev_id else []
            if row["first_claimed_at"] is None and row["status"] == "ready":
                conn.execute(
                    """
                    UPDATE tasks SET step_index=?, step_name=?, goal=?, worker=?, model=?,
                      confirm_before=?, confirm_after=?, depends_on=?, constraints_json=?,
                      acceptance_json=?, checks_json=?, revision=revision+1, updated_at=?
                    WHERE id=? AND status='ready' AND first_claimed_at IS NULL
                    """,
                    (
                        index,
                        step["name"],
                        self._step_goal(payload.get("goal") or run["goal"], step),
                        step["worker"],
                        step.get("model") or "auto",
                        1 if step["confirm_before"] else 0,
                        1 if step["confirm_after"] else 0,
                        dumps(depends),
                        dumps(step["constraints"]),
                        dumps(step["acceptance"]),
                        dumps(step["checks"]),
                        now(),
                        row["id"],
                    ),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET step_index=? WHERE id=?",
                    (index, row["id"]),
                )
        conn.execute(
            """
            UPDATE runs SET name=?, goal=?, steps_json=?, revision=revision+1
            WHERE run_id=?
            """,
            (
                payload.get("name") or run["name"],
                payload.get("goal") if payload.get("goal") is not None else run["goal"],
                dumps(steps),
                run["run_id"],
            ),
        )

    def _accept_or_complete(self, conn: sqlite3.Connection, task: sqlite3.Row, result: dict[str, Any]) -> None:
        checks = loads(task["checks_json"], [])
        evidence = list(result.get("acceptance_evidence") or [])
        if checks:
            failed = [item for item in evidence if not item.get("ok")]
            if failed or len(evidence) < len(checks):
                self._fail_or_retry(conn, task, "failed", "check-failed", "脚本验收未通过")
                return
        elif loads(task["acceptance_json"], []) and not self._approved(conn, task, "after", "acceptance"):
            self._await_approval(
                conn,
                task,
                timing="after",
                action="acceptance",
                summary="人工验收：" + "；".join(loads(task["acceptance_json"], [])),
            )
            return
        ts = now()
        conn.execute(
            """
            UPDATE tasks SET status='completed', leased_until=NULL, error_type=NULL,
              error_message=NULL, updated_at=?
            WHERE id=?
            """,
            (ts, task["id"]),
        )
        self._settle_pending_messages(conn, task["id"])
        self._add_event(conn, task, "complete", "步骤已完成")
        self._publish_outputs(conn, task["id"])
        if task["parent"]:
            self._refresh_run(conn, task["parent"])

    def _publish_outputs(self, conn: sqlite3.Connection, task_id: str) -> None:
        task = self._require_task(conn, task_id)
        dependents = conn.execute("SELECT * FROM tasks WHERE status = 'ready'").fetchall()
        for row in dependents:
            depends = loads(row["depends_on"], [])
            if task_id not in depends:
                continue
            inputs = loads(row["inputs"], [])
            inputs.append(
                {
                    "task_id": task_id,
                    "attempt": int(task["attempt"] or 0) or 1,
                    "output_commit": task["output_commit"],
                    "artifacts": loads(task["artifacts_json"], {}),
                }
            )
            conn.execute(
                "UPDATE tasks SET inputs=?, input_commit=?, updated_at=? WHERE id=?",
                (dumps(inputs), task["output_commit"] or row["input_commit"], now(), row["id"]),
            )
            self._mark_dirty(row["id"])

    def _fail_or_retry(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row,
        terminal_status: str,
        error_type: str,
        message: str,
    ) -> None:
        remaining = task["retry_remaining"]
        ts = now()
        retrying = remaining is not None and int(remaining) > 0 and error_type != "dependency-failed"
        self._close_attempt(
            conn,
            task,
            terminal_status,
            error_type=error_type,
            error_message=message,
        )
        if terminal_status == "timeout":
            self._add_event(
                conn,
                task,
                "retry" if retrying else "timeout",
                message,
                message_kind="timeout",
            )
        elif retrying:
            self._add_event(conn, task, "retry", message)
        else:
            self._add_event(conn, task, "fail", message)
        if remaining is not None and int(remaining) > 0 and error_type != "dependency-failed":
            conn.execute(
                """
                UPDATE tasks SET status='ready', retry_remaining=?, leased_until=NULL,
                  error_type=?, error_message=?, updated_at=?
                WHERE id=?
                """,
                (int(remaining) - 1, error_type, message, ts, task["id"]),
            )
        else:
            conn.execute(
                """
                UPDATE tasks SET status=?, leased_until=NULL, error_type=?, error_message=?, updated_at=?
                WHERE id=?
                """,
                (terminal_status, error_type, message, ts, task["id"]),
            )
            self._settle_pending_messages(conn, task["id"])
            self._cascade(conn, task["id"])
        if task["parent"]:
            self._refresh_run(conn, task["parent"])

    def _cancel_task_row(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row | dict[str, Any],
        reason: str,
        cascade: bool = True,
    ) -> bool:
        ts = now()
        cursor = conn.execute(
            """
            UPDATE tasks SET status='cancelled', leased_until=NULL,
              error_type='cancelled', error_message=?, updated_at=?
            WHERE id=? AND status IN ('ready', 'claimed', 'running', 'awaiting-approval')
            """,
            (reason, ts, task["id"]),
        )
        if cursor.rowcount == 0:
            return False
        self._mark_dirty(task["id"])
        self._cancel_pending_approvals(conn, task["id"], ts)
        self._settle_pending_messages(conn, task["id"])
        self._close_attempt(
            conn,
            task,
            "cancelled",
            error_type="cancelled",
            error_message=reason,
        )
        self._add_event(conn, task, "cancel", reason)
        if cascade:
            self._cascade(conn, task["id"])
        if task["parent"]:
            self._refresh_run(conn, task["parent"])
        return True

    def _cancel_pending_approvals(self, conn: sqlite3.Connection, task_id: str, ts: float) -> None:
        rows = conn.execute(
            "SELECT approval_id FROM approvals WHERE task_id = ? AND status = 'pending'",
            (task_id,),
        ).fetchall()
        for row in rows:
            approval_id = row["approval_id"]
            conn.execute(
                "UPDATE approvals SET status='cancelled', decided_at=? WHERE approval_id=?",
                (ts, approval_id),
            )
            conn.execute(
                "UPDATE notifications SET status='cancelled' WHERE status='pending' AND payload LIKE ?",
                (f"%{approval_id}%",),
            )

    def _cascade(self, conn: sqlite3.Connection, task_id: str) -> None:
        pending = [task_id]
        seen = set()
        ts = now()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            rows = conn.execute("SELECT * FROM tasks WHERE status = 'ready'").fetchall()
            for row in rows:
                depends = loads(row["depends_on"], [])
                if current in depends:
                    reason = f"前置 {current} 不再完成"
                    conn.execute(
                        """
                        UPDATE tasks SET status='failed', error_type='dependency-failed',
                          error_message=?, leased_until=NULL, updated_at=?
                        WHERE id=? AND status='ready'
                        """,
                        (reason, ts, row["id"]),
                    )
                    self._settle_pending_messages(conn, row["id"])
                    self._add_event(conn, row, "fail", reason)
                    pending.append(row["id"])
                    if row["parent"]:
                        self._refresh_run(conn, row["parent"])

    def _await_approval(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row,
        timing: str,
        action: str,
        summary: str,
        content: str | None = None,
    ) -> None:
        ts = now()
        version = content or content_version(task["id"], task["revision"], timing, action, summary)
        approval_id = new_id("appr")
        conn.execute(
            """
            INSERT INTO approvals(
              approval_id, run_id, task_id, task_revision, timing, action, content_version,
              summary, status, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                approval_id,
                task["parent"],
                task["id"],
                task["revision"],
                timing,
                action,
                version,
                summary,
                ts + float(self.cfg.get("approval_ttl_seconds", 86400)),
                ts,
            ),
        )
        conn.execute(
            """
            UPDATE tasks SET status='awaiting-approval', leased_until=NULL, updated_at=?
            WHERE id=?
            """,
            (ts, task["id"]),
        )
        self._add_event(conn, task, "awaiting-approval", summary)
        payload = {
            "type": "approval",
            "approval_id": approval_id,
            "task_id": task["id"],
            "run_id": task["parent"],
            "summary": summary,
            "content_version": version,
        }
        conn.execute(
            "INSERT INTO notifications(channel, payload, status, attempts, created_at) VALUES ('client', ?, 'pending', 0, ?)",
            (dumps(payload), ts),
        )
        conn.execute(
            "INSERT INTO notifications(channel, payload, status, attempts, created_at) VALUES ('feishu', ?, 'pending', 0, ?)",
            (dumps(payload), ts),
        )
        if task["parent"]:
            self._refresh_run(conn, task["parent"])

    def _approved(self, conn: sqlite3.Connection, task: sqlite3.Row, timing: str, action: str) -> bool:
        row = conn.execute(
            """
            SELECT approval_id FROM approvals
            WHERE task_id=? AND task_revision=? AND timing=? AND action=? AND status='approved'
            ORDER BY decided_at DESC LIMIT 1
            """,
            (task["id"], task["revision"], timing, action),
        ).fetchone()
        return bool(row)

    def _resolve_input_commit(self, conn: sqlite3.Connection, task: sqlite3.Row) -> str | None:
        constraints = loads(task["constraints_json"], {})
        code_step = constraints.get("code_step", True)
        depends = loads(task["depends_on"], [])
        if depends:
            pred = conn.execute("SELECT * FROM tasks WHERE id = ?", (depends[0],)).fetchone()
            if not pred or pred["status"] != "completed":
                raise CoreError("前置尚未完成，不能交接")
            pred_constraints = loads(pred["constraints_json"], {})
            if pred_constraints.get("code_step", True) and not pred["output_commit"]:
                raise CoreError("上游缺少 output_commit，停止交接")
            if pred["output_commit"]:
                return pred["output_commit"]
        if task["input_commit"]:
            return task["input_commit"]
        if task["parent"]:
            run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (task["parent"],)).fetchone()
            if run and run["start_commit"]:
                return run["start_commit"]
        if not code_step:
            return task["input_commit"]
        if task["repo"]:
            return self._resolve_start_commit(task["repo"], task["base_ref"])
        return None

    def _resolve_start_commit(self, repo: str | None, base_ref: str | None) -> str | None:
        if not repo or not os.path.isdir(self._repo_wsl(repo)):
            return None
        for ref in (base_ref or "HEAD", "HEAD"):
            try:
                return resolve_commit(repo, ref)
            except CoreError:
                continue
        return None

    def _envelope(self, conn: sqlite3.Connection, task: dict[str, Any]) -> dict[str, Any]:
        constraints = dict(task.get("constraints") or {})
        return {
            "id": task["id"],
            "goal": task["goal"],
            "repo": task["repo"],
            "base_ref": task["base_ref"],
            "worktree_mode": task["worktree_mode"],
            "depends_on": task["depends_on"],
            "inputs": task["inputs"],
            "input_commit": task["input_commit"],
            "worker": task["worker"],
            "model": task["model"],
            "constraints": constraints,
            "acceptance": task["acceptance"],
            "checks": task["checks"],
            "artifacts": task["artifacts"],
            "parent": task["parent"],
            "step_name": task["step_name"],
            "resume": self._resume_token(conn, task),
            "attempt": int(task.get("attempt") or 0),
            "forked_from_task_id": task.get("forked_from_task_id"),
            "forked_from_attempt": task.get("forked_from_attempt"),
            "continued": bool(
                task.get("result")
                or task.get("lease_recovery_count")
                or task.get("error_message")
            ),
        }

    def _reissue_if_waiting(self, conn: sqlite3.Connection, task: sqlite3.Row) -> None:
        if task["status"] != "awaiting-approval":
            return
        pending = conn.execute(
            "SELECT approval_id FROM approvals WHERE task_id = ? AND status = 'pending' LIMIT 1",
            (task["id"],),
        ).fetchone()
        if pending:
            return
        last = conn.execute(
            """
            SELECT * FROM approvals
            WHERE task_id = ? AND status = 'expired'
            ORDER BY created_at DESC LIMIT 1
            """,
            (task["id"],),
        ).fetchone()
        if not last:
            return
        self._await_approval(
            conn,
            task,
            timing=last["timing"],
            action=last["action"],
            summary=last["summary"],
            content=last["content_version"],
        )

    def _resume_token(self, conn: sqlite3.Connection, task: dict[str, Any]) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT * FROM approvals
            WHERE task_id=? AND timing='during' AND status='approved'
            ORDER BY decided_at DESC LIMIT 1
            """,
            (task["id"],),
        ).fetchone()
        if not row:
            return None
        result = task.get("result") if isinstance(task, dict) else None
        progress = ""
        if isinstance(result, dict):
            progress = str(result.get("progress") or "")
            if not progress and isinstance(result.get("approval_request"), dict):
                progress = str(result["approval_request"].get("progress") or "")
        return {
            "approval_id": row["approval_id"],
            "action": row["action"],
            "summary": row["summary"],
            "content_version": row["content_version"],
            "decided_by": row["decided_by"],
            "decided_at": row["decided_at"],
            "progress": progress[:500],
        }

    def _deps_completed(self, conn: sqlite3.Connection, depends: list[str]) -> bool:
        for dep in depends:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (dep,)).fetchone()
            if not row or row["status"] != "completed":
                return False
        return True

    def _no_longer_completes(self, row: sqlite3.Row) -> bool:
        if row["status"] == "cancelled":
            return True
        if row["status"] in {"failed", "timeout"}:
            remaining = row["retry_remaining"]
            return remaining is None or int(remaining) <= 0
        return False

    def _has_cycle(self, graph: dict[str, list[str]]) -> bool:
        visiting = set()
        visited = set()

        def dfs(node: str) -> bool:
            if node in visiting:
                return True
            if node in visited:
                return False
            visiting.add(node)
            for dep in graph.get(node, []):
                if dfs(dep):
                    return True
            visiting.remove(node)
            visited.add(node)
            return False

        return any(dfs(node) for node in graph)

    def _refresh_run(self, conn: sqlite3.Connection, run_id: str) -> None:
        run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not run or run["status"] == "draft":
            return
        steps = conn.execute(
            "SELECT * FROM tasks WHERE parent = ? ORDER BY step_index", (run_id,)
        ).fetchall()
        if not steps:
            return
        status = "running"
        ended = None
        if all(step["status"] == "completed" for step in steps):
            status = "completed"
            ended = now()
        else:
            blocker = next((step for step in steps if step["status"] != "completed"), None)
            if blocker and blocker["status"] in {"failed", "timeout", "cancelled"}:
                status = blocker["status"]
                ended = now()
            elif any(step["status"] == "awaiting-approval" for step in steps):
                status = "awaiting-approval"
        conn.execute(
            "UPDATE runs SET status=?, ended_at=? WHERE run_id=?",
            (status, ended, run_id),
        )

    def _run_view(self, run: dict[str, Any], include_steps: bool) -> dict[str, Any]:
        tasks = [
            row_task(row)
            for row in self.db.query(
                "SELECT * FROM tasks WHERE parent = ? ORDER BY step_index",
                (run["run_id"],),
            )
        ]
        current = next((task for task in tasks if task["status"] != "completed"), None)
        view = {
            **run,
            "current_step": None
            if not current
            else {
                "id": current["id"],
                "name": current["step_name"],
                "status": current["status"],
                "worker": current["worker"] if current["status"] in {"claimed", "running"} else None,
                "queued_worker": current["worker"],
            },
            "progress": {
                "total": len(tasks) if tasks else len(run.get("steps") or []),
                "completed": sum(1 for task in tasks if task["status"] == "completed"),
            },
        }
        if include_steps:
            for task in tasks:
                task["attempts"] = self.list_attempts(task["id"])
                task["events"] = self.list_events(task["id"])
            view["tasks"] = tasks
            view["approvals"] = [
                dict(row)
                for row in self.db.query(
                    "SELECT * FROM approvals WHERE run_id = ? ORDER BY created_at",
                    (run["run_id"],),
                )
            ]
        return view

    def _require_run(self, conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            raise CoreError("运行不存在", status=404)
        return row

    def _require_task(self, conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            raise CoreError("任务不存在", status=404)
        return row

    def _step_goal(self, run_goal: str | None, step: dict[str, Any]) -> str:
        base = str(step.get("goal") or step.get("name") or "")
        base = re.sub(r"(?:\n\n)?本次目标：[\s\S]*\Z", "", base).rstrip()
        if run_goal:
            return f"{base}\n\n本次目标：{run_goal}" if base else f"本次目标：{run_goal}"
        return base

    def _repo_wsl(self, repo: str) -> str:
        from tloom.paths import as_wsl

        return as_wsl(repo)

    def list_attempts(self, task_id: str) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM attempts WHERE task_id = ? ORDER BY attempt",
            (task_id,),
        )
        return [row_attempt(row) for row in rows]

    def list_events(self, task_id: str) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM events WHERE task_id = ? ORDER BY created_at, id",
            (task_id,),
        )
        return [dict(row) for row in rows]

    def get_attempt(self, task_id: str, attempt: int) -> dict[str, Any]:
        self.get_task(task_id)
        row = self.db.query_one(
            "SELECT * FROM attempts WHERE task_id = ? AND attempt = ?",
            (task_id, int(attempt)),
        )
        if not row:
            raise CoreError("尝试记录不存在", status=404)
        item = row_attempt(row)
        item["artifact_texts"] = read_texts(item.get("artifacts") or {})
        return item

    def fork_task(self, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        source = self.get_task(task_id)
        if source["status"] != "completed":
            raise CoreError("只有已完成的步骤可以 fork")
        requested = payload.get("attempt")
        if requested is not None:
            attempt_no = int(requested)
            row = self.db.query_one(
                "SELECT * FROM attempts WHERE task_id = ? AND attempt = ?",
                (task_id, attempt_no),
            )
            if not row:
                raise CoreError("指定的尝试不存在")
            attempt = row_attempt(row)
            output_commit = attempt.get("output_commit")
            if not output_commit:
                raise CoreError("指定的尝试没有可交接提交，不能 fork")
            artifacts = attempt.get("artifacts") or {}
        else:
            attempt_no = int(source.get("attempt") or 0)
            attempt = None
            if attempt_no:
                row = self.db.query_one(
                    "SELECT * FROM attempts WHERE task_id = ? AND attempt = ?",
                    (task_id, attempt_no),
                )
                if row:
                    attempt = row_attempt(row)
            output_commit = (attempt or {}).get("output_commit") or source.get("output_commit")
            artifacts = (attempt or {}).get("artifacts") or source.get("artifacts") or {}
        if not output_commit:
            raise CoreError("源步骤没有可交接提交，不能 fork")
        proposal = sanitize_proposal(
            {
                "goal": payload.get("goal") or source["goal"],
                "repo": source.get("repo"),
                "base_ref": output_commit,
                "worker": payload.get("worker") or source.get("worker"),
                "model": source.get("model"),
                "constraints": source.get("constraints") or {},
                "acceptance": source.get("acceptance") or [],
                "checks": source.get("checks") or [],
                "inputs": [
                    {
                        "task_id": source["id"],
                        "attempt": attempt_no,
                        "output_commit": output_commit,
                        "artifacts": artifacts,
                    }
                ],
                "worktree_mode": "per_step",
                "confirm_before": source.get("confirm_before"),
                "confirm_after": source.get("confirm_after"),
                "retry_policy": source.get("retry_policy"),
            },
            self.cfg,
        )
        new_id_value = new_id("task")

        def write(conn: sqlite3.Connection) -> None:
            self._insert_task(
                conn,
                {
                    **proposal,
                    "id": new_id_value,
                    "parent": None,
                    "step_name": payload.get("step_name") or "fork 任务",
                    "code_step": (source.get("constraints") or {}).get("code_step", True),
                    "input_commit": output_commit,
                    "artifacts": artifacts,
                    "forked_from_task_id": source["id"],
                    "forked_from_attempt": attempt_no,
                },
            )
            self._add_event(conn, source, "fork", f"分出新任务 {new_id_value}")

        self._immediate(write)
        return self.get_task(new_id_value)

    def _open_attempt(
        self,
        conn: sqlite3.Connection,
        task: dict[str, Any],
        envelope: dict[str, Any],
    ) -> None:
        attempt = int(task.get("attempt") or 0)
        directory = attempt_dir(self.cfg, task, attempt)
        paths = attempt_paths(directory)
        pending = conn.execute(
            """
            SELECT id, content FROM messages
            WHERE task_id = ? AND role = 'user' AND effect = 'pending'
            ORDER BY id
            """,
            (task["id"],),
        ).fetchall()
        extra = [f"用户干预消息：{row['content']}" for row in pending]
        envelope["extra_prompt"] = extra
        envelope["context"] = build_dispatch_context(conn, self.cfg, task, attempt)
        instruction = build_prompt(envelope, None, extra=extra)
        write_text(paths["prompt"], instruction)
        if pending:
            conn.execute(
                """
                UPDATE messages SET effect = 'injected', injected_in_attempt = ?
                WHERE task_id = ? AND role = 'user' AND effect = 'pending'
                """,
                (attempt, task["id"]),
            )
        artifacts = {
            "prompt": paths["prompt"],
            "log": paths["log"],
            "summary": paths["summary"],
            "diff": paths["diff"],
            "meta": paths["meta"],
            "dir": directory,
        }
        conn.execute(
            """
            INSERT OR REPLACE INTO attempts(
              task_id, attempt, status, started_at, ended_at, error_type, error_message,
              input_commit, output_commit, artifact_dir, prompt_path, artifacts_json
            ) VALUES (?, ?, 'running', ?, NULL, NULL, NULL, ?, NULL, ?, ?, ?)
            """,
            (
                task["id"],
                attempt,
                now(),
                task.get("input_commit"),
                directory,
                paths["prompt"],
                dumps(artifacts),
            ),
        )
        conn.execute(
            "UPDATE tasks SET artifacts_json=?, updated_at=? WHERE id=?",
            (dumps(artifacts), now(), task["id"]),
        )
        task["artifacts"] = artifacts
        envelope["artifacts"] = artifacts
        self._add_event(conn, task, "dispatch", f"开始第 {attempt} 次尝试")
        self._add_message(
            conn,
            role="assistant",
            kind="dispatch",
            content=instruction,
            run_id=task.get("parent"),
            task_id=task["id"],
            attempt=attempt,
            effect="record-only",
        )

    def _finalize_attempt_files(self, task: sqlite3.Row, result: dict[str, Any]) -> dict[str, Any]:
        attempt = int(task["attempt"] or 0)
        if attempt <= 0:
            return result.get("artifacts") or {}
        directory = attempt_dir(self.cfg, task, attempt)
        error = result.get("error") or {}
        paths = ensure_attempt_files(directory, str(error.get("message") or ""))
        meta = {
            "task_id": task["id"],
            "attempt": attempt,
            "worker": task["worker"],
            "input_commit": task["input_commit"],
            "output_commit": result.get("output_commit"),
            "exit_code": result.get("exit_code"),
            "status": result.get("status"),
        }
        if not os.path.isfile(paths["meta"]) or os.path.getsize(paths["meta"]) <= 3:
            write_json(paths["meta"], meta)
        artifacts = {
            "prompt": paths["prompt"],
            "log": paths["log"],
            "summary": paths["summary"],
            "diff": paths["diff"],
            "meta": paths["meta"],
            "dir": directory,
        }
        result["artifacts"] = artifacts
        return artifacts

    def _record_role_reply(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row,
        artifacts: dict[str, Any] | None,
    ) -> None:
        texts = read_texts(artifacts or {})
        labels = (("summary", "摘要"), ("log", "日志"), ("diff", "差异"))
        sections = [
            f"【{label}】\n{texts[key].strip()}"
            for key, label in labels
            if texts.get(key, "").strip()
        ]
        if not sections:
            return
        self._add_message(
            conn,
            role="assistant",
            kind="reply",
            content="\n\n".join(sections),
            run_id=task["parent"],
            task_id=task["id"],
            attempt=int(task["attempt"] or 0),
            effect="record-only",
        )

    def _record_attempt_output(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row,
        output_commit: str | None,
        artifacts: dict[str, Any] | None,
    ) -> None:
        attempt = int(task["attempt"] or 0)
        if attempt <= 0:
            return
        row = conn.execute(
            "SELECT * FROM attempts WHERE task_id = ? AND attempt = ?",
            (task["id"], attempt),
        ).fetchone()
        if not row:
            return
        conn.execute(
            """
            UPDATE attempts SET output_commit=?, artifacts_json=?
            WHERE task_id=? AND attempt=?
            """,
            (
                output_commit or row["output_commit"],
                dumps(artifacts or loads(row["artifacts_json"], {})),
                task["id"],
                attempt,
            ),
        )

    def _sync_attempt_status(self, conn: sqlite3.Connection, task_id: str) -> None:
        task = self._require_task(conn, task_id)
        mapped = {
            "completed": "completed",
            "failed": "failed",
            "timeout": "timeout",
            "cancelled": "cancelled",
            "awaiting-approval": "awaiting-approval",
            "ready": None,
            "running": "running",
            "claimed": "running",
        }.get(task["status"])
        if not mapped:
            return
        self._close_attempt(
            conn,
            task,
            mapped,
            output_commit=task["output_commit"],
            artifacts=loads(task["artifacts_json"], {}),
            error_type=task["error_type"],
            error_message=task["error_message"],
            keep_open=mapped in {"running", "awaiting-approval"},
        )

    def _close_attempt(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row | dict[str, Any],
        status: str,
        output_commit: str | None = None,
        artifacts: dict[str, Any] | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
        keep_open: bool = False,
    ) -> None:
        attempt = int(task["attempt"] or 0)
        if attempt <= 0:
            return
        row = conn.execute(
            "SELECT * FROM attempts WHERE task_id = ? AND attempt = ?",
            (task["id"], attempt),
        ).fetchone()
        if not row or row["status"] not in {"running", "awaiting-approval"}:
            return
        directory = row["artifact_dir"] or attempt_dir(self.cfg, task, attempt)
        if status == "completed" and not files_exist(directory):
            ensure_attempt_files(directory)
        stored = artifacts or loads(row["artifacts_json"], {})
        conn.execute(
            """
            UPDATE attempts SET status=?, ended_at=?, error_type=?, error_message=?,
              output_commit=?, artifacts_json=?
            WHERE task_id=? AND attempt=?
            """,
            (
                status,
                None if keep_open else now(),
                error_type,
                error_message,
                output_commit or row["output_commit"],
                dumps(stored),
                task["id"],
                attempt,
            ),
        )

    def _recover_open_attempts(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT * FROM attempts WHERE status IN ('running', 'awaiting-approval')"
        ).fetchall()
        for row in rows:
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
            if task and task["status"] in {"claimed", "running"}:
                continue
            if task and task["status"] == "awaiting-approval":
                if row["status"] == "running":
                    conn.execute(
                        """
                        UPDATE attempts SET status='awaiting-approval'
                        WHERE task_id=? AND attempt=? AND status='running'
                        """,
                        (row["task_id"], row["attempt"]),
                    )
                    self._mark_dirty(row["task_id"])
                continue
            directory = row["artifact_dir"]
            status = "incomplete"
            if directory and files_exist(directory) and task and task["status"] == "completed":
                status = "completed"
            conn.execute(
                """
                UPDATE attempts SET status=?, ended_at=?, error_type=?, error_message=?
                WHERE task_id=? AND attempt=? AND status IN ('running', 'awaiting-approval')
                """,
                (
                    status,
                    now(),
                    None if status == "completed" else "incomplete",
                    None if status == "completed" else "重启后发现未完成尝试",
                    row["task_id"],
                    row["attempt"],
                ),
            )
            self._mark_dirty(row["task_id"])

    def _add_event(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row | dict[str, Any],
        kind: str,
        detail: str,
        message_kind: str | None = None,
        message_text: str | None = None,
    ) -> None:
        keys = task.keys()
        run_id = task["parent"] if "parent" in keys else None
        task_id = task["id"] if "id" in keys else None
        attempt = int(task["attempt"] or 0) if "attempt" in keys else 0
        ts = now()
        conn.execute(
            """
            INSERT INTO events(task_id, run_id, attempt, kind, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (task_id, run_id, attempt, kind, detail, ts),
        )
        self._mark_dirty(task_id)
        sentence_kind = message_kind or kind
        template = STATUS_SENTENCES.get(sentence_kind)
        if template is None and message_text is None:
            return
        step = (task["step_name"] if "step_name" in keys else None) or task_id or ""
        worker = task["worker"] if "worker" in keys else ""
        content = message_text or template.format(
            step=step,
            attempt=attempt,
            worker=worker,
            detail=detail or "",
        )
        self._add_message(
            conn,
            role="system",
            kind=sentence_kind,
            content=content,
            run_id=run_id,
            task_id=task_id,
            attempt=attempt,
            effect="record-only",
            created_at=ts,
        )

    def _add_message(
        self,
        conn: sqlite3.Connection,
        *,
        role: str,
        kind: str,
        content: str,
        run_id: str | None = None,
        task_id: str | None = None,
        attempt: int = 0,
        effect: str = "record-only",
        created_at: float | None = None,
    ) -> dict[str, Any]:
        ts = created_at or now()
        cursor = conn.execute(
            """
            INSERT INTO messages(run_id, task_id, attempt, role, kind, content, effect, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, task_id, int(attempt or 0), role, kind, content, effect, ts),
        )
        if task_id:
            self._mark_dirty(task_id)
        return {
            "id": int(cursor.lastrowid),
            "run_id": run_id,
            "task_id": task_id,
            "attempt": int(attempt or 0),
            "role": role,
            "kind": kind,
            "content": content,
            "effect": effect,
            "injected_in_attempt": None,
            "created_at": ts,
        }

    def _settle_pending_messages(self, conn: sqlite3.Connection, task_id: str) -> None:
        conn.execute(
            """
            UPDATE messages SET effect = 'record-only'
            WHERE task_id = ? AND role = 'user' AND effect = 'pending'
            """,
            (task_id,),
        )

    def list_messages(
        self,
        run_id: str | None = None,
        task_id: str | None = None,
        after_id: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if not clauses:
            raise CoreError("需要 run_id 或 task_id")
        after_id = int(after_id or 0)
        if after_id < 0:
            raise CoreError("after_id 不能为负数")
        clauses.append("id > ?")
        params.append(after_id)
        sql = "SELECT * FROM messages WHERE " + " AND ".join(clauses) + " ORDER BY id"
        if limit is not None:
            limit = int(limit)
            if limit <= 0:
                raise CoreError("limit 必须是正整数")
            sql += " LIMIT ?"
            params.append(limit)
        return [dict(row) for row in self.db.query(sql, params)]

    def send_message(self, payload: dict[str, Any]) -> dict[str, Any]:
        text = str(payload.get("text") or "").strip()
        if not text:
            raise CoreError("消息内容不能为空")
        run_id = payload.get("run_id")
        task_id = payload.get("task_id")
        if not run_id and not task_id:
            raise CoreError("需要 run_id 或 task_id")
        actor = str(payload.get("actor") or "local-user").strip() or "local-user"

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            target: sqlite3.Row | None = None
            effective_run: str | None = None
            if run_id:
                run = self._require_run(conn, str(run_id))
                if run["status"] == "draft":
                    raise CoreError("草稿阶段不允许发送干预消息，请保存草稿", status=400)
                effective_run = run["run_id"]
                steps = conn.execute(
                    "SELECT * FROM tasks WHERE parent = ? ORDER BY step_index",
                    (run["run_id"],),
                ).fetchall()
                target = next((row for row in steps if row["status"] != "completed"), None)
            else:
                target = self._require_task(conn, str(task_id))
                effective_run = target["parent"]
            if target is None:
                effect = "record-only"
                bound_task: str | None = None
                attempt = 0
            else:
                status = target["status"]
                if status in {"ready", "claimed", "running"}:
                    effect = "pending"
                else:
                    effect = "record-only"
                bound_task = target["id"]
                attempt = int(target["attempt"] or 0)
            message = self._add_message(
                conn,
                role="user",
                kind="user",
                content=text,
                run_id=effective_run,
                task_id=bound_task,
                attempt=attempt,
                effect=effect,
            )
            message["actor"] = actor
            message["approval_id"] = None
            if target is not None and target["status"] == "awaiting-approval":
                pending = conn.execute(
                    """
                    SELECT approval_id FROM approvals
                    WHERE task_id = ? AND status = 'pending'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (target["id"],),
                ).fetchone()
                if pending:
                    conn.execute(
                        "UPDATE approvals SET note = ?, note_message_id = ? WHERE approval_id = ?",
                        (text, message["id"], pending["approval_id"]),
                    )
                    message["approval_id"] = pending["approval_id"]
            if bound_task:
                self._mark_dirty(bound_task)
            elif effective_run:
                row = conn.execute(
                    "SELECT id FROM tasks WHERE parent = ? ORDER BY step_index LIMIT 1",
                    (effective_run,),
                ).fetchone()
                if row:
                    self._mark_dirty(row["id"])
            return message

        return self._immediate(write)

"""Conservative worktree garbage collection. Dry-run unless applied explicitly."""

from __future__ import annotations

import os
import time
from typing import Any

from tloom.db import row_task
from tloom.paths import as_wsl
from tloom.worktree import git


TERMINAL = {"completed", "failed", "timeout", "cancelled"}


def worktree_key(task: dict[str, Any]) -> str:
    if (task.get("worktree_mode") or "per_step") == "per_run":
        return f"run-{task.get('parent') or task['id']}"
    return str(task["id"])


def latest_worktree_mtime(path: str) -> float:
    """Newest mtime anywhere under the worktree, including nested files."""
    try:
        latest = os.lstat(path).st_mtime
    except OSError:
        return time.time()
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                mtime = os.lstat(os.path.join(root, name)).st_mtime
            except OSError:
                continue
            if mtime > latest:
                latest = mtime
    return latest


def _last_activity(
    tasks: list[dict[str, Any]],
    runs: dict[str, dict[str, Any]],
    path: str,
) -> float:
    stamps = [latest_worktree_mtime(path)]
    for task in tasks:
        updated = task.get("updated_at")
        if updated is not None:
            stamps.append(float(updated))
        parent = task.get("parent")
        if parent:
            run = runs.get(parent)
            if run and run.get("ended_at") is not None:
                stamps.append(float(run["ended_at"]))
    return max(stamps)


def plan_worktree_gc(
    core: Any,
    cfg: dict[str, Any],
    older_than_days: float = 7,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Classify worktrees under worktrees_root without touching disk."""
    ts = time.time() if now is None else float(now)
    rows = [row_task(row) for row in core.db.query("SELECT * FROM tasks")]
    runs = {row["run_id"]: dict(row) for row in core.db.query("SELECT * FROM runs")}
    by_key: dict[str, list[dict[str, Any]]] = {}
    for task in rows:
        by_key.setdefault(worktree_key(task), []).append(task)
    fork_sources = {
        task["forked_from_task_id"] for task in rows if task.get("forked_from_task_id")
    }
    root = as_wsl(str(cfg.get("worktrees_root") or ""))
    plan: list[dict[str, Any]] = []
    if not root or not os.path.isdir(root):
        return plan
    cutoff = ts - float(older_than_days) * 86400
    for repo_dir in sorted(os.listdir(root)):
        repo_path = os.path.join(root, repo_dir)
        if not os.path.isdir(repo_path):
            continue
        for leaf in sorted(os.listdir(repo_path)):
            path = os.path.join(repo_path, leaf)
            if not os.path.isdir(path) or not os.path.exists(os.path.join(path, ".git")):
                continue
            tasks = by_key.get(leaf, [])
            last_activity = _last_activity(tasks, runs, path)
            item: dict[str, Any] = {
                "path": path,
                "leaf": leaf,
                "age_days": round(max(0.0, (ts - last_activity) / 86400), 1),
                "last_activity_at": last_activity,
                "repo": tasks[0].get("repo") if tasks else "",
                "task_ids": [task["id"] for task in tasks],
                "statuses": [task["status"] for task in tasks],
                "action": "keep",
                "reason": "",
            }
            if not tasks:
                item["reason"] = "orphan"
            elif any(task["status"] not in TERMINAL for task in tasks):
                item["reason"] = "active"
            elif any(task["id"] in fork_sources for task in tasks):
                item["reason"] = "fork-source"
            elif last_activity > cutoff:
                item["reason"] = "recent"
            else:
                item["action"] = "delete"
                item["reason"] = "terminal"
            plan.append(item)
    return plan


def _verify_removable(
    core: Any,
    item: dict[str, Any],
    latest_content_mtime: float,
    cutoff: float,
) -> str | None:
    task_ids = list(item.get("task_ids") or [])
    if not task_ids:
        return "没有关联任务，不自动删除"

    def check(conn: Any) -> str | None:
        placeholders = ",".join("?" for _ in task_ids)
        rows = conn.execute(
            f"SELECT * FROM tasks WHERE id IN ({placeholders})", task_ids
        ).fetchall()
        if len(rows) != len(set(task_ids)):
            return "任务记录已变化"
        tasks = [row_task(row) for row in rows]
        if any(task["status"] not in TERMINAL for task in tasks):
            return "任务状态已变化"
        fork = conn.execute(
            f"SELECT id FROM tasks WHERE forked_from_task_id IN ({placeholders}) LIMIT 1",
            task_ids,
        ).fetchone()
        if fork:
            return "已成为 fork 来源"
        stamps = [latest_content_mtime]
        for task in tasks:
            stamps.append(float(task.get("updated_at") or 0))
            parent = task.get("parent")
            if parent:
                run = conn.execute(
                    "SELECT ended_at FROM runs WHERE run_id = ?", (parent,)
                ).fetchone()
                if run and run["ended_at"] is not None:
                    stamps.append(float(run["ended_at"]))
        if max(stamps) > cutoff:
            return "近期仍有活动"
        return None

    return core.db.immediate(check)


def apply_worktree_gc(
    plan: list[dict[str, Any]],
    cfg: dict[str, Any],
    core: Any,
    older_than_days: float = 7.0,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Remove only planned worktrees. Dirty worktrees are refused by git, never forced."""
    ts = time.time() if now is None else float(now)
    cutoff = ts - float(older_than_days) * 86400
    root = as_wsl(str(cfg.get("worktrees_root") or ""))
    root_real = os.path.realpath(root) if root else ""
    results: list[dict[str, Any]] = []
    repos: set[str] = set()
    for item in plan:
        if item.get("action") != "delete":
            continue
        path = str(item.get("path") or "")
        repo = str(item.get("repo") or "")
        entry: dict[str, Any] = {"path": path, "ok": False}
        path_real = os.path.realpath(path) if path else ""
        if not root_real or not path_real.startswith(root_real + os.sep):
            entry["error"] = "路径不在 worktrees_root 下"
            results.append(entry)
            continue
        if not os.path.isdir(path) or not os.path.exists(os.path.join(path, ".git")):
            entry["error"] = "工作树不存在或不是 worktree"
            results.append(entry)
            continue
        repo_wsl = as_wsl(repo) if repo else ""
        if not repo_wsl or not os.path.isdir(repo_wsl):
            entry["error"] = "找不到主仓库"
            results.append(entry)
            continue
        reason = _verify_removable(core, item, latest_worktree_mtime(path), cutoff)
        if reason:
            entry["error"] = reason
            results.append(entry)
            continue
        proc = git(repo_wsl, "worktree", "remove", path_real, check=False)
        if proc.returncode != 0:
            entry["error"] = (proc.stderr or proc.stdout).strip() or "git worktree remove 失败"
            results.append(entry)
            continue
        entry["ok"] = True
        results.append(entry)
        repos.add(repo_wsl)
    for repo_wsl in sorted(repos):
        git(repo_wsl, "worktree", "prune", check=False)
    return results

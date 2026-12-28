"""Shared run context for workers.

Two layers:
1. A Windows-readable context pack written under ``<worktrees_root>/.context/<run_key>/``.
2. Read-only queries over messages / tasks / approvals for CLI and local API.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Any

from tloom.db import loads, row_run, row_task
from tloom.errors import CoreError
from tloom.paths import as_win, as_wsl


ARTIFACT_FILES = (
    ("prompt", "prompt.md"),
    ("summary", "summary.md"),
    ("log", "log.txt"),
    ("diff", "diff.patch"),
    ("meta", "meta.json"),
)

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SINGLE_PREFIX = "single-"
_refresh_lock = threading.Lock()


def is_safe_context_key(key: Any) -> bool:
    text = str(key or "")
    return bool(_SAFE_KEY_RE.match(text)) and ".." not in text


def run_key_for(task: dict[str, Any]) -> str:
    parent = task.get("parent")
    if parent:
        return str(parent)
    return f"{_SINGLE_PREFIX}{task['id']}"


def _worktrees_root(cfg: dict[str, Any]) -> str:
    return as_wsl(str(cfg.get("worktrees_root") or r"C:\code\.worktrees"))


def context_root(cfg: dict[str, Any]) -> str:
    return os.path.join(_worktrees_root(cfg), ".context")


def context_dir(cfg: dict[str, Any], key: str) -> str:
    key_text = str(key or "")
    if not is_safe_context_key(key_text):
        raise CoreError("上下文标识不合法", status=400)
    root = os.path.abspath(context_root(cfg))
    target = os.path.abspath(os.path.join(root, key_text))
    if os.path.commonpath([root, target]) != root:
        raise CoreError("上下文标识不合法", status=400)
    return target


def wrapper_path(cfg: dict[str, Any]) -> str:
    return os.path.join(_worktrees_root(cfg), "tloom-ctx.cmd")


def _win(path: str) -> str:
    return as_win(path)


def _tail(path: str | None, limit: int) -> str:
    if not path or not os.path.isfile(path):
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > limit * 4:
                fh.seek(size - limit * 4)
            data = fh.read()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace").strip()
    if text.startswith("\ufffd"):
        text = text[1:]
    if len(text) > limit:
        text = text[-limit:]
    return text


def _atomic_write_text(path: str, content: str, *, newline: str = "") -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(content)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_if_changed(path: str, content: str) -> None:
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace", newline="") as fh:
                if fh.read() == content:
                    return
    except OSError:
        pass
    _atomic_write_text(path, content, newline="")


def _one_line(text: str, limit: int) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) > limit:
        return compact[: limit - 1] + "…"
    return compact


def _fmt_time(ts: Any) -> str:
    if ts is None:
        return "-"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (OSError, ValueError, TypeError):
        return str(ts)


def _task_row(db: Any, task_id: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    return row_task(row) if row else None


def _run_row(db: Any, run_id: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM runs WHERE run_id = ?", (run_id,))
    return row_run(row) if row else None


def _scope_tasks(db: Any, run_id: str | None = None, task_id: str | None = None) -> list[dict[str, Any]]:
    if task_id:
        task = _task_row(db, task_id)
        if not task:
            raise CoreError("任务不存在", status=404)
        if task.get("parent"):
            rows = db.query(
                "SELECT * FROM tasks WHERE parent = ? ORDER BY step_index, created_at",
                (task["parent"],),
            )
            return [row_task(row) for row in rows]
        return [task]
    if run_id:
        rows = db.query(
            "SELECT * FROM tasks WHERE parent = ? ORDER BY step_index, created_at",
            (run_id,),
        )
        return [row_task(row) for row in rows]
    return []


def _attempts(db: Any, task_id: str) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT * FROM attempts WHERE task_id = ? ORDER BY attempt", (task_id,)
    )
    items = []
    for row in rows:
        item = dict(row)
        item["artifacts"] = loads(item.pop("artifacts_json", None), {}) or {}
        items.append(item)
    return items


def _approvals_for(db: Any, task_ids: list[str]) -> list[dict[str, Any]]:
    if not task_ids:
        return []
    placeholders = ",".join("?" for _ in task_ids)
    rows = db.query(
        f"SELECT * FROM approvals WHERE task_id IN ({placeholders}) ORDER BY created_at",
        task_ids,
    )
    return [dict(row) for row in rows]


def _events_for(db: Any, run_id: str | None, task_ids: list[str]) -> list[dict[str, Any]]:
    conditions = []
    params: list[Any] = []
    if run_id:
        conditions.append("run_id = ?")
        params.append(run_id)
    if task_ids:
        placeholders = ",".join("?" for _ in task_ids)
        conditions.append(f"task_id IN ({placeholders})")
        params.extend(task_ids)
    if not conditions:
        return []
    rows = db.query(
        f"SELECT * FROM events WHERE {' OR '.join(conditions)} ORDER BY id DESC LIMIT 20",
        params,
    )
    return [dict(row) for row in reversed(rows)]


def _user_messages(db: Any, run_id: str | None, task_ids: list[str]) -> list[dict[str, Any]]:
    conditions = ["role = 'user'"]
    params: list[Any] = []
    if run_id:
        conditions.append("(run_id = ? OR task_id IN (SELECT id FROM tasks WHERE parent = ?))")
        params.extend([run_id, run_id])
    elif task_ids:
        placeholders = ",".join("?" for _ in task_ids)
        conditions.append(f"task_id IN ({placeholders})")
        params.extend(task_ids)
    rows = db.query(
        f"SELECT * FROM messages WHERE {' AND '.join(conditions)} ORDER BY id DESC LIMIT 50",
        params,
    )
    return [dict(row) for row in reversed(rows)]


def _run_meta(
    db: Any, run_id: str | None, task_id: str | None
) -> tuple[dict[str, Any] | None, str, str, str]:
    """Return (run_row, name, goal, status)."""
    run = _run_row(db, run_id) if run_id else None
    if run:
        return run, str(run.get("name") or ""), str(run.get("goal") or ""), str(run.get("status") or "")
    if task_id:
        task = _task_row(db, task_id)
        if task:
            return None, str(task.get("step_name") or task["id"]), str(task.get("goal") or ""), str(task.get("status") or "")
    return None, "", "", ""


def _artifact_paths(
    cfg: dict[str, Any], key: str, task_id: str, attempt: int, artifacts: dict[str, Any]
) -> dict[str, str]:
    """Map artifact keys to context-pack copies when present, else converted original paths."""
    base = os.path.join(context_dir(cfg, key), "artifacts", str(task_id), f"attempt-{int(attempt)}")
    result: dict[str, str] = {}
    for name, filename in ARTIFACT_FILES:
        copied = os.path.join(base, filename)
        original = artifacts.get(name)
        if os.path.isfile(copied):
            result[name] = _win(copied)
        elif original and os.path.isfile(str(original)):
            result[name] = _win(str(original))
    return result


def _expected_artifact_paths(
    cfg: dict[str, Any], key: str, task_id: str, attempt: int, artifacts: dict[str, Any]
) -> dict[str, str]:
    """Map artifact keys to the context-pack copy that will exist after refresh."""
    base = os.path.join(context_dir(cfg, key), "artifacts", str(task_id), f"attempt-{int(attempt)}")
    result: dict[str, str] = {}
    for name, filename in ARTIFACT_FILES:
        dest = os.path.join(base, filename)
        original = (artifacts or {}).get(name)
        if original and os.path.isfile(str(original)):
            result[name] = _win(dest)
        elif os.path.isfile(dest):
            result[name] = _win(dest)
    return result


def _copy_artifact_file(src: str | None, dest: str) -> bool:
    if not src or not os.path.isfile(src):
        return False
    directory = os.path.dirname(dest)
    os.makedirs(directory, exist_ok=True)
    try:
        if os.path.isfile(dest):
            src_stat = os.stat(src)
            dest_stat = os.stat(dest)
            if src_stat.st_size == dest_stat.st_size and int(src_stat.st_mtime) == int(dest_stat.st_mtime):
                return True
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
        os.close(fd)
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except OSError:
        return False


def copy_attempt_artifacts(
    cfg: dict[str, Any],
    key: str,
    task_id: str,
    attempt: int,
    artifacts: dict[str, Any] | None,
) -> dict[str, str]:
    """Copy one attempt's artifacts into the shared context dir, returning Windows paths."""
    dest_dir = os.path.join(context_dir(cfg, key), "artifacts", str(task_id), f"attempt-{int(attempt)}")
    files: dict[str, str] = {}
    for name, filename in ARTIFACT_FILES:
        dest = os.path.join(dest_dir, filename)
        src = (artifacts or {}).get(name)
        if _copy_artifact_file(src, dest):
            files[name] = _win(dest)
    return files


def ensure_wrapper(cfg: dict[str, Any]) -> str:
    """Create a Windows .cmd wrapper that forwards read-only context queries into WSL."""
    path = wrapper_path(cfg)
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    project_wsl = as_wsl(project_root)
    db_path = as_wsl(str(cfg.get("db_path") or ""))
    content = (
        "@echo off\r\n"
        "setlocal\r\n"
        "rem Read-only context query helper generated by task-loom.\r\n"
        f'wsl.exe -- env PYTHONPATH="{project_wsl}" python3 -m tloom context --db "{db_path}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )
    try:
        _write_if_changed(path, content)
    except OSError:
        pass
    return path


def _brief_markdown(
    db: Any,
    cfg: dict[str, Any],
    *,
    run_id: str | None = None,
    task_id: str | None = None,
    key: str | None = None,
) -> str:
    if task_id and not run_id:
        task = _task_row(db, task_id)
        if not task:
            raise CoreError("任务不存在", status=404)
        run_id = task.get("parent")
    if run_id and not _run_row(db, run_id):
        raise CoreError("运行不存在", status=404)
    tasks = _scope_tasks(db, run_id=run_id, task_id=None if run_id else task_id)
    run, name, goal, status = _run_meta(db, run_id, task_id)
    if key is None:
        key = run_id or (f"single-{task_id}" if task_id else "")
    ctx_base = context_dir(cfg, key) if key else ""
    lines = [
        f"# 运行简报：{name or key}",
        "",
        f"- 上下文标识: {key}",
        f"- 类型: {'模板运行' if run else '单步任务'}",
        f"- 状态: {status or '-'}",
        f"- 目标: {goal or '-'}",
    ]
    if run:
        lines.extend(
            [
                f"- 仓库: {run.get('repo') or '-'}",
                f"- 基础分支: {run.get('base_ref') or '-'}",
                f"- 起始提交: {run.get('start_commit') or '-'}",
                f"- 工作树策略: {run.get('worktree_mode') or '-'}",
                f"- 开始时间: {_fmt_time(run.get('started_at'))}",
                f"- 结束时间: {_fmt_time(run.get('ended_at'))}",
            ]
        )
    lines.append("")
    lines.append("## 步骤总览")
    lines.append("")
    lines.append("| 步骤 | 任务 | Agent | 状态 | 尝试 | 输出提交 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for task in tasks:
        lines.append(
            "| {step} | {tid} | {worker} | {status} | {attempt} | {commit} |".format(
                step=task.get("step_name") or task["id"],
                tid=task["id"],
                worker=task.get("worker") or "-",
                status=task.get("status") or "-",
                attempt=task.get("attempt") or 0,
                commit=task.get("output_commit") or "-",
            )
        )
    lines.append("")
    lines.append("## 步骤进展")
    for task in tasks:
        lines.append("")
        lines.append(f"### {task.get('step_name') or task['id']}（{task['id']}）")
        lines.append("")
        lines.append(f"- Agent: {task.get('worker') or '-'}")
        lines.append(f"- 状态: {task.get('status') or '-'}")
        if task.get("error_type"):
            lines.append(
                f"- 错误: {task['error_type']} — {_one_line(task.get('error_message') or '', 400)}"
            )
        if task.get("output_commit"):
            lines.append(f"- 输出提交: {task['output_commit']}")
        attempts = _attempts(db, task["id"])
        if attempts:
            last = attempts[-1]
            lines.append(
                f"- 最近尝试: 第 {last['attempt']} 次（{last.get('status') or '-'}）"
            )
            arts = last.get("artifacts") or task.get("artifacts") or {}
        else:
            arts = task.get("artifacts") or {}
        summary = _tail(arts.get("summary"), 800)
        if summary:
            lines.append("- 摘要:")
            lines.append("")
            lines.append("```text")
            lines.append(summary)
            lines.append("```")
        if ctx_base:
            map_paths = _artifact_paths(cfg, key, task["id"], task.get("attempt") or 1, arts)
            if map_paths:
                lines.append(
                    "- 产物: " + "，".join(f"{k}: {_win_ctx(ctx_base, v)}" for k, v in map_paths.items())
                )
            lines.append(f"- 报告: {_win(os.path.join(ctx_base, 'reports', task['id'] + '.md'))}")
    approvals = _approvals_for(db, [task["id"] for task in tasks])
    lines.append("")
    lines.append("## 确认记录")
    lines.append("")
    if approvals:
        for item in approvals[-20:]:
            note = f"，备注: {_one_line(item.get('note') or '', 200)}" if item.get("note") else ""
            lines.append(
                "- [{status}] {timing}/{action}：{summary}（任务 {task_id}，{by} {source}{note}）".format(
                    status=item.get("status"),
                    timing=item.get("timing"),
                    action=item.get("action"),
                    summary=_one_line(item.get("summary") or "", 300),
                    task_id=item.get("task_id"),
                    by=item.get("decided_by") or "未决定",
                    source=item.get("decided_source") or "",
                    note=note,
                )
            )
    else:
        lines.append("- 无")
    user_messages = _user_messages(db, run_id, [task["id"] for task in tasks] if not run_id else [])
    lines.append("")
    lines.append("## 用户干预消息")
    lines.append("")
    if user_messages:
        for item in user_messages[-20:]:
            lines.append(
                f"- （任务 {item.get('task_id') or '运行'}，{item.get('effect')}）{_one_line(item.get('content') or '', 400)}"
            )
    else:
        lines.append("- 无")
    events = _events_for(db, run_id, [task["id"] for task in tasks] if not run_id else [])
    lines.append("")
    lines.append("## 最近事件")
    lines.append("")
    if events:
        for item in events[-15:]:
            lines.append(
                f"- {_fmt_time(item.get('created_at'))} [{item.get('kind')}] {item.get('detail') or ''}"
            )
    else:
        lines.append("- 无")
    return "\n".join(lines) + "\n"


def _win_ctx(ctx_base: str, path: str) -> str:
    return _win(path)


def _task_markdown(
    db: Any,
    cfg: dict[str, Any],
    task_id: str,
    *,
    attempt: int | None = None,
) -> str:
    task = _task_row(db, task_id)
    if not task:
        raise CoreError("任务不存在", status=404)
    key = run_key_for(task)
    ctx_base = context_dir(cfg, key)
    lines = [
        f"# 步骤任务：{task.get('step_name') or task['id']}（{task['id']}）",
        "",
        f"- 上下文标识: {key}",
        f"- 步骤: {task.get('step_name') or '-'}",
        f"- Agent: {task.get('worker') or '-'}",
        f"- 状态: {task.get('status') or '-'}",
        f"- 尝试次数: {task.get('attempt') or 0}",
        f"- 目标: {task.get('goal') or '-'}",
        f"- 仓库: {task.get('repo') or '-'}",
        f"- 输入提交: {task.get('input_commit') or '-'}",
        f"- 输出提交: {task.get('output_commit') or '-'}",
        f"- 工作树策略: {task.get('worktree_mode') or '-'}",
    ]
    if task.get("error_type"):
        lines.append(
            f"- 错误: {task['error_type']} — {_one_line(task.get('error_message') or '', 500)}"
        )
    if task.get("depends_on"):
        lines.append(f"- 依赖: {', '.join(task['depends_on'])}")
    if task.get("acceptance"):
        lines.append("- 验收:")
        for item in task["acceptance"]:
            lines.append(f"  - {item}")
    if task.get("checks"):
        lines.append(f"- 检查脚本数: {len(task['checks'])}")
    constraints = task.get("constraints") or {}
    if constraints:
        lines.append("- 约束: " + json.dumps(constraints, ensure_ascii=False, sort_keys=True))
    lines.append("")
    lines.append("## 上游输入")
    lines.append("")
    inputs = task.get("inputs") or []
    if inputs:
        for inp in inputs:
            lines.append(
                f"- 任务 {inp.get('task_id')} 第 {inp.get('attempt')} 次尝试，输出提交 {inp.get('output_commit') or '-'}"
            )
            paths = _artifact_paths(
                cfg, key, str(inp.get("task_id")), int(inp.get("attempt") or 1), inp.get("artifacts") or {}
            )
            for name, path in paths.items():
                lines.append(f"  - {name}: {path}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 尝试历史")
    lines.append("")
    attempts = _attempts(db, task_id)
    if attempts:
        for item in attempts:
            lines.append(f"### 第 {item['attempt']} 次尝试")
            lines.append("")
            lines.append(
                f"- 状态: {item.get('status') or '-'}，开始: {_fmt_time(item.get('started_at'))}，结束: {_fmt_time(item.get('ended_at'))}"
            )
            if item.get("error_type"):
                lines.append(
                    f"- 错误: {item['error_type']} — {_one_line(item.get('error_message') or '', 400)}"
                )
            if item.get("output_commit"):
                lines.append(f"- 输出提交: {item['output_commit']}")
            paths = _artifact_paths(cfg, key, task_id, item["attempt"], item.get("artifacts") or {})
            for name, path in paths.items():
                lines.append(f"- {name}: {path}")
            summary = _tail((item.get("artifacts") or {}).get("summary"), 600)
            if summary:
                lines.append("")
                lines.append("```text")
                lines.append(summary)
                lines.append("```")
            lines.append("")
    else:
        lines.append("- 尚无尝试记录")
    if attempt is not None:
        found = next((item for item in attempts if int(item["attempt"]) == int(attempt)), None)
        if not found:
            raise CoreError("尝试不存在", status=404)
        lines.append("")
        lines.append(f"## 第 {attempt} 次尝试产物")
        lines.append("")
        texts = {}
        arts = found.get("artifacts") or {}
        for name in ("prompt", "summary", "log", "diff"):
            path = arts.get(name)
            if path and os.path.isfile(path):
                texts[name] = _tail(path, 4000)
        for name in ("prompt", "summary", "log", "diff"):
            if texts.get(name):
                lines.append(f"### {name}")
                lines.append("")
                lines.append("```text")
                lines.append(texts[name])
                lines.append("```")
                lines.append("")
    lines.append(f"- 共享目录: {_win(ctx_base)}")
    return "\n".join(lines) + "\n"


def _report_markdown(db: Any, cfg: dict[str, Any], task: dict[str, Any], key: str) -> str:
    task_id = task["id"]
    ctx_base = context_dir(cfg, key)
    attempts = _attempts(db, task_id)
    latest = attempts[-1] if attempts else None
    arts = (latest or {}).get("artifacts") or task.get("artifacts") or {}
    attempt_no = int((latest or {}).get("attempt") or task.get("attempt") or 1)
    paths = _artifact_paths(cfg, key, task_id, attempt_no, arts)
    lines = [
        f"# 步骤报告：{task.get('step_name') or task_id}（{task_id}）",
        "",
        f"- 上下文标识: {key}",
        f"- 状态: {task.get('status') or '-'}",
        f"- Agent: {task.get('worker') or '-'}",
        f"- 最近尝试: 第 {attempt_no} 次（{(latest or {}).get('status') or '-'}）",
        f"- 输入提交: {task.get('input_commit') or '-'}",
        f"- 输出提交: {task.get('output_commit') or '-'}",
    ]
    if task.get("error_type"):
        lines.append(
            f"- 错误: {task['error_type']} — {_one_line(task.get('error_message') or '', 500)}"
        )
    lines.append("")
    summary = _tail(arts.get("summary"), 2000)
    lines.append("## 摘要")
    lines.append("")
    if summary:
        lines.append("```text")
        lines.append(summary)
        lines.append("```")
    else:
        lines.append("- 暂无")
    lines.append("")
    lines.append("## 产物路径")
    lines.append("")
    if paths:
        for name, path in paths.items():
            lines.append(f"- {name}: {path}")
    else:
        lines.append("- 无")
    lines.append(f"- 共享目录: {_win(ctx_base)}")
    return "\n".join(lines) + "\n"


def _inline_summary(db: Any, cfg: dict[str, Any], task: dict[str, Any]) -> str:
    key = run_key_for(task)
    tasks = _scope_tasks(db, run_id=task.get("parent"), task_id=None if task.get("parent") else task["id"])
    run, name, goal, status = _run_meta(db, task.get("parent"), task["id"] if not task.get("parent") else None)
    lines = [
        f"- 运行: {name or key} | 状态: {status or '-'}",
        f"- 目标: {_one_line(goal, 300)}",
        "- 步骤进展:",
    ]
    for item in tasks:
        marker = "（当前步骤）" if item["id"] == task["id"] else ""
        line = f"  - {item.get('step_name') or item['id']}（{item.get('worker') or '-'}）: {item.get('status')}{marker}"
        if item.get("error_type"):
            line += f"；错误 {item['error_type']}: {_one_line(item.get('error_message') or '', 160)}"
        arts = item.get("artifacts") or {}
        if not arts:
            attempts = _attempts(db, item["id"])
            if attempts:
                arts = attempts[-1].get("artifacts") or {}
        summary = _tail(arts.get("summary"), 260)
        if summary:
            line += f"；摘要: {_one_line(summary, 260)}"
        lines.append(line)
    approvals = _approvals_for(db, [item["id"] for item in tasks])[-5:]
    if approvals:
        lines.append("- 近期确认:")
        for item in approvals:
            note = f"；备注: {_one_line(item.get('note') or '', 120)}" if item.get("note") else ""
            lines.append(
                f"  - [{item.get('status')}] {item.get('timing')}/{item.get('action')}: "
                f"{_one_line(item.get('summary') or '', 160)}（{item.get('decided_by') or '未决定'}{note}）"
            )
    user_messages = _user_messages(db, task.get("parent"), [task["id"]] if not task.get("parent") else [])[-5:]
    if user_messages:
        lines.append("- 用户干预消息:")
        for item in user_messages:
            lines.append(
                f"  - （{item.get('effect')}）{_one_line(item.get('content') or '', 260)}"
            )
    if task.get("error_type"):
        lines.append(
            f"- 当前步骤上次错误: {task['error_type']} — {_one_line(task.get('error_message') or '', 260)}"
        )
    return "\n".join(lines)


def _write_shared_files(db: Any, cfg: dict[str, Any], key: str, tasks: list[dict[str, Any]]) -> None:
    base = context_dir(cfg, key)
    os.makedirs(os.path.join(base, "tasks"), exist_ok=True)
    os.makedirs(os.path.join(base, "reports"), exist_ok=True)
    os.makedirs(os.path.join(base, "artifacts"), exist_ok=True)
    run_id = key if any(task.get("parent") == key for task in tasks) else None
    brief = _brief_markdown(db, cfg, run_id=run_id, task_id=None if run_id else tasks[0]["id"] if tasks else None, key=key)
    _write_if_changed(os.path.join(base, "brief.md"), brief)
    for task in tasks:
        _write_if_changed(
            os.path.join(base, "tasks", f"{task['id']}.md"),
            _task_markdown(db, cfg, task["id"]),
        )
        _write_if_changed(
            os.path.join(base, "reports", f"{task['id']}.md"),
            _report_markdown(db, cfg, task, key),
        )


def _copy_all_artifacts(db: Any, cfg: dict[str, Any], key: str, tasks: list[dict[str, Any]]) -> None:
    for task in tasks:
        attempts = _attempts(db, task["id"])
        for item in attempts:
            copy_attempt_artifacts(cfg, key, task["id"], item["attempt"], item.get("artifacts") or {})
        if not attempts and task.get("artifacts"):
            copy_attempt_artifacts(
                cfg, key, task["id"], int(task.get("attempt") or 1), task.get("artifacts") or {}
            )


def build_dispatch_context(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
) -> dict[str, Any]:
    """Compute prompt metadata for the shared context pack (pure reads; sync runs after commit)."""
    try:
        db = _ConnDB(conn)
        key = run_key_for(task)
        base = context_dir(cfg, key)
        upstream: dict[str, Any] = {}
        for inp in task.get("inputs") or []:
            upstream_task = str(inp.get("task_id"))
            inp_attempt = int(inp.get("attempt") or 1)
            files = _expected_artifact_paths(
                cfg, key, upstream_task, inp_attempt, inp.get("artifacts") or {}
            )
            upstream[f"{upstream_task}:{inp_attempt}"] = {"attempt": inp_attempt, "files": files}
        return {
            "dir": _win(base),
            "brief": _win(os.path.join(base, "brief.md")),
            "task": _win(os.path.join(base, "tasks", f"{task['id']}.md")),
            "reports": _win(os.path.join(base, "reports")),
            "artifacts": _win(os.path.join(base, "artifacts")),
            "wrapper": _win(wrapper_path(cfg)),
            "run_key": key,
            "run_id": task.get("parent") or None,
            "task_id": task["id"],
            "upstream": upstream,
            "summary": _inline_summary(db, cfg, task),
        }
    except (CoreError, OSError, ValueError, TypeError):
        return {}


def _refresh_task(db: Any, cfg: dict[str, Any], task_id: str) -> None:
    try:
        task = _task_row(db, task_id)
        if not task:
            return
        key = run_key_for(task)
        tasks = _scope_tasks(db, run_id=task.get("parent"), task_id=None if task.get("parent") else task["id"])
        _copy_all_artifacts(db, cfg, key, tasks)
        _write_shared_files(db, cfg, key, tasks)
        ensure_wrapper(cfg)
    except (OSError, CoreError):
        return


def refresh_context_for_task(conn: sqlite3.Connection, cfg: dict[str, Any], task_id: str) -> None:
    """Best-effort sync of brief/tasks/reports/files for one task's run or single pack."""
    with _refresh_lock:
        _refresh_task(_ConnDB(conn), cfg, task_id)


def refresh_context_for_tasks(db: Any, cfg: dict[str, Any], task_ids: list[str]) -> None:
    """Sync context packs for the given tasks after commit; one refresh per run key."""
    with _refresh_lock:
        seen: set[str] = set()
        for task_id in task_ids:
            task = _task_row(db, task_id)
            if not task:
                continue
            key = run_key_for(task)
            if key in seen:
                continue
            seen.add(key)
            _refresh_task(db, cfg, task_id)


class _ConnDB:
    """Minimal db-like adapter over an open sqlite3 connection (inside a transaction)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def query(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, tuple(params)))

    def query_one(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


# --- read-only queries for CLI / API ---


def _snippet(content: str, query: str, width: int = 300) -> str:
    text = " ".join(str(content or "").split())
    if len(text) <= width:
        return text
    lower = text.lower()
    pos = lower.find(query.lower())
    if pos < 0:
        return text[: width - 1] + "…"
    start = max(0, pos - width // 3)
    end = min(len(text), start + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end] + suffix


def _resolve_scope(
    db: Any, run_id: str | None, task_id: str | None
) -> tuple[str | None, str | None]:
    """Validate scope; accept a single-task run key (single-<task_id>) as --run."""
    run_text = str(run_id).strip() if run_id not in (None, "") else None
    task_text = str(task_id).strip() if task_id not in (None, "") else None
    if run_text and run_text.startswith(_SINGLE_PREFIX) and not _run_row(db, run_text):
        candidate = run_text[len(_SINGLE_PREFIX) :]
        if candidate and (not task_text or task_text == candidate):
            task_text = task_text or candidate
            run_text = None
    if run_text and not _run_row(db, run_text):
        raise CoreError("运行不存在", status=404)
    if task_text and not _task_row(db, task_text):
        raise CoreError("任务不存在", status=404)
    return run_text, task_text


def _as_int(value: Any, name: str, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise CoreError(f"{name} 必须是整数", status=400)


def _as_flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def search_items(
    db: Any,
    query: str,
    *,
    run_id: str | None = None,
    task_id: str | None = None,
    all_runs: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    query = str(query or "").strip()
    if not query:
        raise CoreError("搜索关键词不能为空", status=400)
    if not run_id and not task_id and not all_runs:
        raise CoreError("搜索需要指定 run_id、task_id 或 all", status=400)
    if run_id or task_id:
        run_id, task_id = _resolve_scope(db, run_id, task_id)
    limit = max(1, min(_as_int(limit, "limit", 20), 100))
    message_conditions = ["instr(lower(content), lower(?)) > 0"]
    message_params: list[Any] = [query]
    if run_id:
        message_conditions.append(
            "(run_id = ? OR task_id IN (SELECT id FROM tasks WHERE parent = ?))"
        )
        message_params.extend([run_id, run_id])
    if task_id:
        message_conditions.append("task_id = ?")
        message_params.append(task_id)
    message_rows = db.query(
        f"""
        SELECT id, run_id, task_id, attempt, role, kind, content, effect, created_at
        FROM messages WHERE {' AND '.join(message_conditions)}
        ORDER BY id DESC LIMIT ?
        """,
        [*message_params, limit],
    )
    items: list[dict[str, Any]] = []
    for row in message_rows:
        item = dict(row)
        items.append(
            {
                "source": "message",
                "message_id": item["id"],
                "run_id": item.get("run_id"),
                "task_id": item.get("task_id"),
                "attempt": item.get("attempt"),
                "role": item.get("role"),
                "kind": item.get("kind"),
                "snippet": _snippet(item.get("content") or "", query),
                "created_at": item.get("created_at"),
            }
        )
    task_conditions = [
        "(instr(lower(coalesce(goal,'')), lower(?)) > 0 OR instr(lower(coalesce(step_name,'')), lower(?)) > 0)"
    ]
    task_params: list[Any] = [query, query]
    if run_id:
        task_conditions.append("parent = ?")
        task_params.append(run_id)
    if task_id:
        task_conditions.append("id = ?")
        task_params.append(task_id)
    task_rows = db.query(
        f"SELECT * FROM tasks WHERE {' AND '.join(task_conditions)} ORDER BY updated_at DESC LIMIT ?",
        [*task_params, limit],
    )
    for row in task_rows:
        task = row_task(row)
        items.append(
            {
                "source": "task",
                "run_id": task.get("parent"),
                "task_id": task["id"],
                "attempt": task.get("attempt"),
                "role": "task",
                "kind": task.get("status"),
                "snippet": _snippet(
                    f"{task.get('step_name') or ''} {task.get('goal') or ''} {task.get('error_message') or ''}",
                    query,
                ),
                "created_at": task.get("updated_at"),
            }
        )
    attempt_conditions = ["instr(lower(coalesce(error_message,'')), lower(?)) > 0"]
    attempt_params: list[Any] = [query]
    if run_id or task_id:
        if run_id and not task_id:
            attempt_conditions.append("task_id IN (SELECT id FROM tasks WHERE parent = ?)")
            attempt_params.append(run_id)
        if task_id:
            attempt_conditions.append("task_id = ?")
            attempt_params.append(task_id)
    attempt_rows = db.query(
        f"SELECT * FROM attempts WHERE {' AND '.join(attempt_conditions)} ORDER BY started_at DESC LIMIT ?",
        [*attempt_params, limit],
    )
    for row in attempt_rows:
        attempt = dict(row)
        items.append(
            {
                "source": "attempt",
                "run_id": None,
                "task_id": attempt.get("task_id"),
                "attempt": attempt.get("attempt"),
                "role": "attempt",
                "kind": attempt.get("error_type"),
                "snippet": _snippet(attempt.get("error_message") or "", query),
                "created_at": attempt.get("started_at"),
            }
        )
    items.sort(key=lambda item: item.get("created_at") or 0, reverse=True)
    return items[:limit]


def inbox_data(
    db: Any,
    *,
    run_id: str | None = None,
    task_id: str | None = None,
    after_id: int = 0,
    limit: int = 30,
) -> dict[str, Any]:
    if not run_id and not task_id:
        raise CoreError("inbox 需要指定 run_id 或 task_id", status=400)
    limit = max(1, min(_as_int(limit, "limit", 30), 200))
    after_id = max(0, _as_int(after_id, "after_id", 0))
    run_id, task_id = _resolve_scope(db, run_id, task_id)
    if task_id:
        task = _task_row(db, task_id)
        if not task:
            raise CoreError("任务不存在", status=404)
        tasks = [task]
        scope_run_id = task.get("parent")
    else:
        tasks = _scope_tasks(db, run_id=run_id)
        scope_run_id = run_id
    task_ids = [item["id"] for item in tasks]
    conditions = ["id > ?"]
    params: list[Any] = [after_id]
    if task_id:
        conditions.append("task_id = ?")
        params.append(task_id)
    elif run_id:
        conditions.append("(run_id = ? OR task_id IN (SELECT id FROM tasks WHERE parent = ?))")
        params.extend([run_id, run_id])
    rows = db.query(
        f"SELECT * FROM messages WHERE {' AND '.join(conditions)} ORDER BY id LIMIT ?",
        [*params, limit],
    )
    messages = [dict(row) for row in rows]
    approvals = _approvals_for(db, task_ids)
    pending = [item for item in approvals if item.get("status") == "pending"]
    decided = [item for item in approvals if item.get("status") != "pending"][-10:]
    return {
        "scope": {
            "run_id": scope_run_id,
            "task_id": task_id,
            "after_id": after_id,
            "limit": limit,
        },
        "messages": messages,
        "pending_approvals": pending,
        "recent_decisions": decided,
    }


def _search_markdown(query: str, scope: str, items: list[dict[str, Any]]) -> str:
    lines = [f"# 上下文搜索：{query}", "", f"- 范围: {scope}", f"- 结果数: {len(items)}"]
    for index, item in enumerate(items, 1):
        lines.append("")
        lines.append(
            f"## {index}. [{item.get('source')}] {item.get('role') or '-'}/{item.get('kind') or '-'}"
        )
        lines.append("")
        lines.append(
            f"- 任务: {item.get('task_id') or '-'}，尝试: {item.get('attempt') or '-'}，时间: {_fmt_time(item.get('created_at'))}"
        )
        lines.append("")
        lines.append(item.get("snippet") or "")
    return "\n".join(lines) + "\n"


def _inbox_markdown(data: dict[str, Any]) -> str:
    scope = data.get("scope") or {}
    lines = [
        "# 上下文收件视图",
        "",
        f"- 范围: run_id={scope.get('run_id') or '-'}, task_id={scope.get('task_id') or '-'}",
        f"- 消息起始 id: > {scope.get('after_id')}，限制 {scope.get('limit')}",
        "",
        "## 消息",
        "",
    ]
    messages = data.get("messages") or []
    if messages:
        for item in messages:
            lines.append(
                f"- #{item.get('id')} [{item.get('role')}/{item.get('kind')}] "
                f"任务 {item.get('task_id') or '-'} 尝试 {item.get('attempt') or 0} "
                f"({item.get('effect')}): {_one_line(item.get('content') or '', 500)}"
            )
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 待确认")
    lines.append("")
    pending = data.get("pending_approvals") or []
    if pending:
        for item in pending:
            lines.append(
                f"- {item.get('approval_id')}：{item.get('timing')}/{item.get('action')} "
                f"{_one_line(item.get('summary') or '', 300)}（内容版本 {item.get('content_version')}）"
            )
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 最近决定")
    lines.append("")
    decided = data.get("recent_decisions") or []
    if decided:
        for item in decided:
            lines.append(
                f"- [{item.get('status')}] {item.get('timing')}/{item.get('action')} "
                f"{_one_line(item.get('summary') or '', 300)} — {item.get('decided_by') or '-'} "
                f"于 {_fmt_time(item.get('decided_at'))}"
            )
    else:
        lines.append("- 无")
    return "\n".join(lines) + "\n"


def show_markdown(
    db: Any,
    cfg: dict[str, Any],
    *,
    run_id: str | None = None,
    task_id: str | None = None,
    attempt: int | None = None,
) -> str:
    if not run_id and not task_id:
        raise CoreError("需要 run_id 或 task_id", status=400)
    run_id, task_id = _resolve_scope(db, run_id, task_id)
    if task_id:
        return _task_markdown(db, cfg, task_id, attempt=attempt)
    if run_id:
        return _brief_markdown(db, cfg, run_id=run_id)
    raise CoreError("需要 run_id 或 task_id", status=400)


def brief_markdown(
    db: Any,
    cfg: dict[str, Any],
    *,
    run_id: str | None = None,
    task_id: str | None = None,
) -> str:
    if not run_id and not task_id:
        raise CoreError("需要 run_id 或 task_id", status=400)
    run_id, task_id = _resolve_scope(db, run_id, task_id)
    if task_id and not run_id:
        return _brief_markdown(db, cfg, task_id=task_id)
    if run_id:
        return _brief_markdown(db, cfg, run_id=run_id)
    raise CoreError("需要 run_id 或 task_id", status=400)


def query_context(db: Any, cfg: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """Read-only query entry used by GET /api/context."""
    run_id = params.get("run_id") or None
    task_id = params.get("task_id") or None
    q = str(params.get("q") or params.get("query") or "").strip()
    if _as_flag(params.get("inbox")):
        return {
            "mode": "inbox",
            "data": inbox_data(
                db,
                run_id=run_id,
                task_id=task_id,
                after_id=_as_int(params.get("after_id"), "after_id", 0),
                limit=_as_int(params.get("limit"), "limit", 30),
            ),
        }
    if q:
        items = search_items(
            db,
            q,
            run_id=run_id,
            task_id=task_id,
            all_runs=_as_flag(params.get("all")),
            limit=_as_int(params.get("limit"), "limit", 20),
        )
        return {"mode": "search", "query": q, "items": items}
    attempt_raw = params.get("attempt")
    attempt = None if attempt_raw in (None, "") else _as_int(attempt_raw, "attempt", 0)
    if task_id:
        return {
            "mode": "task",
            "markdown": show_markdown(db, cfg, task_id=task_id, attempt=attempt),
        }
    return {
        "mode": "brief",
        "markdown": brief_markdown(db, cfg, run_id=run_id),
    }


def render_search_markdown(query: str, scope: str, items: list[dict[str, Any]]) -> str:
    return _search_markdown(query, scope, items)


def render_inbox_markdown(data: dict[str, Any]) -> str:
    return _inbox_markdown(data)

"""Read-only context queries for workers: python3 -m tloom context ..."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.parse
from typing import Any

from tloom.config import load_config
from tloom.context import (
    brief_markdown,
    inbox_data,
    render_inbox_markdown,
    render_search_markdown,
    search_items,
    show_markdown,
)
from tloom.errors import CoreError


class _ReadOnlyDB:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def query(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, tuple(params)))

    def query_one(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


def _open_readonly(path: str) -> sqlite3.Connection:
    if not path or not os.path.isfile(path):
        raise CoreError(f"任务库不存在: {path}", status=404)
    quoted = urllib.parse.quote(path)
    conn = None
    try:
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
        conn.execute("SELECT 1")
    except sqlite3.OperationalError:
        # SQLite WAL databases may need an immutable read-only open when no sidecar exists.
        if conn is not None:
            conn.close()
            conn = None
        if os.path.exists(path + "-wal"):
            raise
        conn = sqlite3.connect(f"file:{quoted}?mode=ro&immutable=1", uri=True)
        conn.execute("SELECT 1")
    conn.row_factory = sqlite3.Row
    return conn


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tloom context", description="只读查询运行上下文")
    parser.add_argument("--db", help="任务库路径（默认读取配置）")
    parser.add_argument("--lock", help="兼容参数，未使用")
    sub = parser.add_subparsers(dest="action", required=True)

    show = sub.add_parser("show", help="查看运行简报或步骤任务说明")
    show.add_argument("--run")
    show.add_argument("--task")
    show.add_argument("--attempt", type=int)
    show.add_argument("--json", action="store_true")

    brief = sub.add_parser("brief", help="查看运行简报")
    brief.add_argument("--run", required=True)
    brief.add_argument("--json", action="store_true")

    search = sub.add_parser("search", help="在消息、任务与尝试失败中搜索关键词")
    search.add_argument("--query", required=True)
    search.add_argument("--run")
    search.add_argument("--task")
    search.add_argument("--all", action="store_true", help="搜索全部历史运行")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--json", action="store_true")

    inbox = sub.add_parser("inbox", help="查看消息、待确认与最近决定")
    inbox.add_argument("--run")
    inbox.add_argument("--task")
    inbox.add_argument("--after-id", type=int, default=0)
    inbox.add_argument("--limit", type=int, default=30)
    inbox.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    overrides: dict[str, Any] = {}
    if args.db:
        overrides["db_path"] = args.db
    cfg = load_config(overrides, create_dirs=False)
    db_path = cfg.get("db_path")
    conn = None
    try:
        conn = _open_readonly(db_path)
        db = _ReadOnlyDB(conn)
        if args.action in {"show", "brief"}:
            run_id = getattr(args, "run", None)
            task_id = getattr(args, "task", None)
            attempt = getattr(args, "attempt", None)
            if args.action == "brief":
                if not run_id:
                    parser.error("brief 需要 --run")
                markdown = brief_markdown(db, cfg, run_id=run_id, task_id=task_id)
            else:
                if not run_id and not task_id:
                    parser.error("show 需要 --run 或 --task")
                markdown = show_markdown(db, cfg, run_id=run_id, task_id=task_id, attempt=attempt)
            if getattr(args, "json", False):
                print(json.dumps({"markdown": markdown}, ensure_ascii=False, indent=2))
            else:
                print(markdown, end="")
            return 0
        if args.action == "search":
            if not args.run and not args.task and not args.all:
                print("搜索需要指定 --run、--task 或 --all", file=sys.stderr)
                return 2
            items = search_items(
                db,
                args.query,
                run_id=args.run,
                task_id=args.task,
                all_runs=args.all,
                limit=args.limit,
            )
            if args.json:
                print(json.dumps({"query": args.query, "items": items}, ensure_ascii=False, indent=2))
            else:
                scope = f"run={args.run or '-'}, task={args.task or '-'}, all={bool(args.all)}"
                print(render_search_markdown(args.query, scope, items), end="")
            return 0
        if args.action == "inbox":
            if not args.run and not args.task:
                print("inbox 需要指定 --run 或 --task", file=sys.stderr)
                return 2
            data = inbox_data(
                db,
                run_id=args.run,
                task_id=args.task,
                after_id=args.after_id,
                limit=args.limit,
            )
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                print(render_inbox_markdown(data), end="")
            return 0
    except CoreError as exc:
        print(exc.message, file=sys.stderr)
        return 2 if exc.status == 400 else 1
    except (sqlite3.Error, OSError) as exc:
        print(f"读取任务库失败: {exc}", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

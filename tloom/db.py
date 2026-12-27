"""SQLite persistence. Only the orchestrator core writes this database."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable


SCHEMA = """
CREATE TABLE IF NOT EXISTS templates (
  template_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  name TEXT NOT NULL,
  worktree_mode TEXT NOT NULL,
  steps_json TEXT NOT NULL,
  created_at REAL NOT NULL,
  PRIMARY KEY (template_id, version)
);

CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  template_id TEXT,
  template_version INTEGER,
  status TEXT NOT NULL,
  goal TEXT,
  repo TEXT,
  base_ref TEXT,
  start_commit TEXT,
  worktree_mode TEXT NOT NULL,
  steps_json TEXT NOT NULL,
  revision INTEGER NOT NULL,
  created_at REAL NOT NULL,
  started_at REAL,
  ended_at REAL
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  parent TEXT,
  step_key TEXT,
  step_index INTEGER,
  step_name TEXT,
  goal TEXT NOT NULL,
  repo TEXT,
  base_ref TEXT,
  worktree_mode TEXT NOT NULL,
  depends_on TEXT NOT NULL,
  inputs TEXT NOT NULL,
  worker TEXT NOT NULL,
  model TEXT,
  constraints_json TEXT NOT NULL,
  acceptance_json TEXT NOT NULL,
  checks_json TEXT NOT NULL,
  artifacts_json TEXT NOT NULL,
  retry_policy_json TEXT,
  retry_remaining INTEGER,
  status TEXT NOT NULL,
  revision INTEGER NOT NULL,
  first_claimed_at REAL,
  leased_until REAL,
  lease_recovery_count INTEGER NOT NULL DEFAULT 0,
  attempt INTEGER NOT NULL DEFAULT 0,
  input_commit TEXT,
  output_commit TEXT,
  confirm_before INTEGER NOT NULL DEFAULT 0,
  confirm_after INTEGER NOT NULL DEFAULT 0,
  error_type TEXT,
  error_message TEXT,
  result_json TEXT,
  forked_from_task_id TEXT,
  forked_from_attempt INTEGER,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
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
  note TEXT,
  note_message_id INTEGER,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS inbound (
  platform TEXT NOT NULL,
  message_id TEXT NOT NULL,
  session_id TEXT,
  sender TEXT,
  raw TEXT NOT NULL,
  created_at REAL NOT NULL,
  PRIMARY KEY (platform, message_id)
);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
  task_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  status TEXT NOT NULL,
  started_at REAL NOT NULL,
  ended_at REAL,
  error_type TEXT,
  error_message TEXT,
  input_commit TEXT,
  output_commit TEXT,
  artifact_dir TEXT,
  prompt_path TEXT,
  artifacts_json TEXT,
  PRIMARY KEY (task_id, attempt)
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  run_id TEXT,
  attempt INTEGER,
  kind TEXT NOT NULL,
  detail TEXT,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT,
  task_id TEXT,
  attempt INTEGER NOT NULL DEFAULT 0,
  role TEXT NOT NULL,
  kind TEXT NOT NULL,
  content TEXT NOT NULL,
  effect TEXT NOT NULL DEFAULT 'pending',
  injected_in_attempt INTEGER,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id, attempt);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_run ON messages(run_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id, id);
"""


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    return json.loads(value)


class Database:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(tasks)")}
        if "attempt" not in columns:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0")
        if "forked_from_task_id" not in columns:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN forked_from_task_id TEXT")
        if "forked_from_attempt" not in columns:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN forked_from_attempt INTEGER")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS attempts (
              task_id TEXT NOT NULL,
              attempt INTEGER NOT NULL,
              status TEXT NOT NULL,
              started_at REAL NOT NULL,
              ended_at REAL,
              error_type TEXT,
              error_message TEXT,
              input_commit TEXT,
              output_commit TEXT,
              artifact_dir TEXT,
              prompt_path TEXT,
              artifacts_json TEXT,
              PRIMARY KEY (task_id, attempt)
            );
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              task_id TEXT,
              run_id TEXT,
              attempt INTEGER,
              kind TEXT NOT NULL,
              detail TEXT,
              created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id TEXT,
              task_id TEXT,
              attempt INTEGER NOT NULL DEFAULT 0,
              role TEXT NOT NULL,
              kind TEXT NOT NULL,
              content TEXT NOT NULL,
              effect TEXT NOT NULL DEFAULT 'pending',
              injected_in_attempt INTEGER,
              created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_run ON messages(run_id, id);
            CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id, id);
            """
        )
        msg_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(messages)")}
        if "effect" not in msg_columns:
            self._conn.execute("ALTER TABLE messages ADD COLUMN effect TEXT NOT NULL DEFAULT 'pending'")
        if "injected_in_attempt" not in msg_columns:
            self._conn.execute("ALTER TABLE messages ADD COLUMN injected_in_attempt INTEGER")
        approval_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(approvals)")}
        if approval_columns:
            if "note" not in approval_columns:
                self._conn.execute("ALTER TABLE approvals ADD COLUMN note TEXT")
            if "note_message_id" not in approval_columns:
                self._conn.execute("ALTER TABLE approvals ADD COLUMN note_message_id INTEGER")


    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def immediate(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn)
                self._conn.execute("COMMIT")
                return result
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)))

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


def now() -> float:
    return time.time()


def row_task(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["depends_on"] = loads(item.pop("depends_on"), [])
    item["inputs"] = loads(item.pop("inputs"), [])
    item["constraints"] = loads(item.pop("constraints_json"), {})
    item["acceptance"] = loads(item.pop("acceptance_json"), [])
    item["checks"] = loads(item.pop("checks_json"), [])
    item["artifacts"] = loads(item.pop("artifacts_json"), {})
    item["retry_policy"] = loads(item.pop("retry_policy_json"), None)
    item["result"] = loads(item.pop("result_json"), None)
    item["confirm_before"] = bool(item["confirm_before"])
    item["confirm_after"] = bool(item["confirm_after"])
    return item


def row_run(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["steps"] = loads(item.pop("steps_json"), [])
    return item


def row_template(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["steps"] = loads(item.pop("steps_json"), [])
    return item

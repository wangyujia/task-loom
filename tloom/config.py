"""Runtime configuration. Database and lock stay on the WSL filesystem."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from copy import deepcopy
from typing import Any

from tloom.paths import is_forbidden_db_path


HOME_DIR = os.path.expanduser("~/.tloom")
LEGACY_HOME_DIR = os.path.expanduser("~/.task-loom")

DEFAULTS: dict[str, Any] = {
    "db_path": os.path.join(HOME_DIR, "tasks.db"),
    "lock_path": os.path.join(HOME_DIR, "scheduler.lock"),
    "artifacts_dir": os.path.join(HOME_DIR, "artifacts"),
    "worktrees_root": r"C:\code\.worktrees",
    "listen_host": "127.0.0.1",
    "listen_port": 7420,
    "max_concurrent": 3,
    "lease_seconds": 120,
    "lease_recovery_limit": 3,
    "default_timeout_minutes": 20,
    "timeout_min": 1,
    "timeout_max": 180,
    "check_timeout_seconds": 60,
    "approval_ttl_seconds": 86400,
    "allowed_workers": ["grok", "agy", "codebuddy", "hermes", "mock"],
    "adapter_mode": "auto",
    "simulate_cli": False,
    "during_enabled_workers": [],
    "default_repo": r"C:\code\task-loom",
    "default_base_ref": "HEAD",
    "allowed_actors": [],
    "feishu": {
        "enabled": False,
        "mode": "direct",
        "app_id": "",
        "app_secret": "",
        "verification_token": "",
        "encrypt_key": "",
    },
}


def config_path() -> str:
    return os.path.join(HOME_DIR, "config.json")


def migrate_legacy_home() -> None:
    if os.path.isdir(LEGACY_HOME_DIR):
        if _legacy_lock_held():
            raise RuntimeError("旧编排进程仍在运行，不能迁移 ~/.task-loom")
        if not os.path.isdir(HOME_DIR):
            os.rename(LEGACY_HOME_DIR, HOME_DIR)
        elif _home_is_placeholder(HOME_DIR):
            shutil.rmtree(HOME_DIR)
            os.rename(LEGACY_HOME_DIR, HOME_DIR)
        elif os.path.isfile(os.path.join(HOME_DIR, "tasks.db")) and os.path.isfile(
            os.path.join(LEGACY_HOME_DIR, "tasks.db")
        ):
            raise RuntimeError("同时存在 ~/.tloom 和 ~/.task-loom，且两边都有任务库，请先处理旧目录")
        else:
            raise RuntimeError("同时存在 ~/.tloom 和 ~/.task-loom，请先处理旧目录")
    _rewrite_legacy_paths(HOME_DIR)


def load_config(
    overrides: dict[str, Any] | None = None, *, create_dirs: bool = True
) -> dict[str, Any]:
    cfg = deepcopy(DEFAULTS)
    path = config_path()
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        _merge(cfg, stored)
    env_mode = os.environ.get("TLOOM_ADAPTER_MODE") or os.environ.get("TASK_LOOM_ADAPTER_MODE")
    if env_mode:
        cfg["adapter_mode"] = env_mode
    env_sim = os.environ.get("TLOOM_SIMULATE_CLI")
    if env_sim:
        cfg["simulate_cli"] = env_sim.strip().lower() in {"1", "true", "yes", "on"}
    if overrides:
        _merge(cfg, overrides)
    if is_forbidden_db_path(cfg["db_path"]) or is_forbidden_db_path(cfg["lock_path"]):
        raise RuntimeError("SQLite 与进程锁必须放在 WSL 本机文件系统，不能放在 /mnt/c")
    if create_dirs:
        os.makedirs(os.path.dirname(cfg["db_path"]), exist_ok=True)
        os.makedirs(cfg["artifacts_dir"], exist_ok=True)
    return cfg


def _rewrite_legacy_paths(home: str) -> None:
    if not os.path.isdir(home):
        return
    old_prefixes = [LEGACY_HOME_DIR, os.path.expanduser("~/.task-loom"), "~/.task-loom"]
    new_prefix = home
    config_file = os.path.join(home, "config.json")
    if os.path.isfile(config_file):
        with open(config_file, encoding="utf-8") as fh:
            raw = fh.read()
        updated = _replace_prefixes(raw, old_prefixes, new_prefix)
        if updated != raw:
            with open(config_file, "w", encoding="utf-8") as fh:
                fh.write(updated)
    db_path = os.path.join(home, "tasks.db")
    if not os.path.isfile(db_path):
        return
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "tasks" in tables:
            rows = conn.execute(
                "SELECT id, artifacts_json, result_json, inputs FROM tasks"
            ).fetchall()
            for task_id, artifacts_json, result_json, inputs in rows:
                next_artifacts = _replace_prefixes(artifacts_json or "", old_prefixes, new_prefix)
                next_result = _replace_prefixes(result_json or "", old_prefixes, new_prefix)
                next_inputs = _replace_prefixes(inputs or "", old_prefixes, new_prefix)
                if (
                    next_artifacts != (artifacts_json or "")
                    or next_result != (result_json or "")
                    or next_inputs != (inputs or "")
                ):
                    conn.execute(
                        "UPDATE tasks SET artifacts_json=?, result_json=?, inputs=? WHERE id=?",
                        (
                            next_artifacts or artifacts_json,
                            next_result or result_json,
                            next_inputs or inputs,
                            task_id,
                        ),
                    )
        if "attempts" in tables:
            rows = conn.execute(
                "SELECT task_id, attempt, artifact_dir, prompt_path, artifacts_json FROM attempts"
            ).fetchall()
            for task_id, attempt, artifact_dir, prompt_path, artifacts_json in rows:
                next_dir = _replace_prefixes(artifact_dir or "", old_prefixes, new_prefix)
                next_prompt = _replace_prefixes(prompt_path or "", old_prefixes, new_prefix)
                next_artifacts = _replace_prefixes(artifacts_json or "", old_prefixes, new_prefix)
                if (
                    next_dir != (artifact_dir or "")
                    or next_prompt != (prompt_path or "")
                    or next_artifacts != (artifacts_json or "")
                ):
                    conn.execute(
                        """
                        UPDATE attempts SET artifact_dir=?, prompt_path=?, artifacts_json=?
                        WHERE task_id=? AND attempt=?
                        """,
                        (
                            next_dir or artifact_dir,
                            next_prompt or prompt_path,
                            next_artifacts or artifacts_json,
                            task_id,
                            attempt,
                        ),
                    )
        conn.commit()
    finally:
        conn.close()


def _replace_prefixes(text: str, old_prefixes: list[str], new_prefix: str) -> str:
    updated = text
    for old in old_prefixes:
        if old:
            updated = updated.replace(old, new_prefix)
    return updated


def _legacy_lock_held() -> bool:
    path = os.path.join(LEGACY_HOME_DIR, "scheduler.lock")
    if not os.path.isfile(path):
        return False
    import fcntl

    fh = open(path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        fh.close()


def _home_is_placeholder(path: str) -> bool:
    if not os.path.isdir(path):
        return True
    for _root, _dirs, files in os.walk(path):
        if files:
            return False
    return True


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value

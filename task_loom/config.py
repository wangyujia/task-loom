"""Runtime configuration. Database and lock stay on the WSL filesystem."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from typing import Any

from task_loom.paths import is_forbidden_db_path


DEFAULTS: dict[str, Any] = {
    "db_path": os.path.expanduser("~/.task-loom/tasks.db"),
    "lock_path": os.path.expanduser("~/.task-loom/scheduler.lock"),
    "artifacts_dir": os.path.expanduser("~/.task-loom/artifacts"),
    "worktrees_root": r"C:\code\.worktrees",
    "listen_host": "127.0.0.1",
    "listen_port": 7420,
    "max_concurrent": 3,
    "lease_seconds": 120,
    "lease_recovery_limit": 3,
    "default_timeout_minutes": 20,
    "timeout_min": 1,
    "timeout_max": 180,
    "approval_ttl_seconds": 86400,
    "allowed_workers": ["grok", "agy", "codebuddy", "hermes", "mock"],
    "adapter_mode": "auto",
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
    return os.path.expanduser("~/.task-loom/config.json")


def load_config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = deepcopy(DEFAULTS)
    path = config_path()
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        _merge(cfg, stored)
    env_mode = os.environ.get("TASK_LOOM_ADAPTER_MODE")
    if env_mode:
        cfg["adapter_mode"] = env_mode
    if overrides:
        _merge(cfg, overrides)
    if is_forbidden_db_path(cfg["db_path"]) or is_forbidden_db_path(cfg["lock_path"]):
        raise RuntimeError("SQLite 与进程锁必须放在 WSL 本机文件系统，不能放在 /mnt/c")
    os.makedirs(os.path.dirname(cfg["db_path"]), exist_ok=True)
    os.makedirs(cfg["artifacts_dir"], exist_ok=True)
    return cfg


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value

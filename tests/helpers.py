from __future__ import annotations

import os
import subprocess
import tempfile
from typing import Any

from tloom.config import load_config
from tloom.core import Core
from tloom.db import Database
from tloom.scheduler import Scheduler


def make_env(adapter_mode: str = "mock", **overrides: Any) -> tuple[Core, dict[str, Any], str]:
    root = tempfile.mkdtemp(prefix="tloom-test-", dir="/tmp")
    settings: dict[str, Any] = {
        "db_path": os.path.join(root, "tasks.db"),
        "lock_path": os.path.join(root, "scheduler.lock"),
        "artifacts_dir": os.path.join(root, "artifacts"),
        "worktrees_root": os.path.join(root, "worktrees"),
        "adapter_mode": adapter_mode,
        "listen_port": 0,
        "default_repo": "",
    }
    settings.update(overrides)
    cfg = load_config(settings)
    db = Database(cfg["db_path"])
    core = Core(db, cfg)
    return core, cfg, root


def make_repo(root: str, name: str = "demo") -> str:
    repo = os.path.join(root, name)
    os.makedirs(repo, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "core.filemode", "false"], cwd=repo, check=True)
    with open(os.path.join(repo, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("demo\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=tloom",
            "-c",
            "user.email=tloom@local",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo


def approve_all(core: Core) -> int:
    count = 0
    for item in core.list_approvals("pending"):
        core.decide_approval(
            item["approval_id"],
            {
                "decision": "approved",
                "actor": "local-user",
                "source": "client",
                "content_version": item["content_version"],
            },
        )
        count += 1
    return count


def drain(core: Core, cfg: dict[str, Any], rounds: int = 40) -> None:
    scheduler = Scheduler(core, cfg)
    for _ in range(rounds):
        scheduler.tick()
        approve_all(core)
        pending = core.db.query_one(
            "SELECT id FROM tasks WHERE status IN ('ready', 'claimed', 'running') LIMIT 1"
        )
        inflight = bool(scheduler._inflight)
        if not pending and not inflight and not core.list_approvals("pending"):
            scheduler._pool.shutdown(wait=True)
            return
        import time

        time.sleep(0.1)
    scheduler._pool.shutdown(wait=False)
    raise AssertionError("scheduler did not drain")

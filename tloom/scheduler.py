"""Single-process scheduler with flock, lease recovery and adapter dispatch."""

from __future__ import annotations

import fcntl
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from tloom.core import Core
from tloom.dispatch import dispatch, run_checks
from tloom.paths import as_wsl
from tloom.worktree import worktree_paths


class Scheduler:
    def __init__(self, core: Core, cfg: dict[str, Any]):
        self.core = core
        self.cfg = cfg
        self._stop = threading.Event()
        self._lock_fh = None
        self._pool = ThreadPoolExecutor(max_workers=int(cfg.get("max_concurrent", 3)))
        self._inflight: dict[str, Any] = {}
        self._guard = threading.Lock()

    def acquire_lock(self) -> None:
        path = self.cfg["lock_path"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._lock_fh = open(path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock_fh.close()
            self._lock_fh = None
            raise RuntimeError("已有编排进程持有锁，本进程退出") from exc
        self._lock_fh.seek(0)
        self._lock_fh.truncate()
        self._lock_fh.write(str(os.getpid()))
        self._lock_fh.flush()

    def release_lock(self) -> None:
        if self._lock_fh:
            fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            self._lock_fh.close()
            self._lock_fh = None

    def start_background(self) -> threading.Thread:
        thread = threading.Thread(target=self.loop, name="tloom-scheduler", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                print(f"scheduler tick failed: {exc}", file=sys.stderr)
            self._stop.wait(0.3)

    def tick(self) -> None:
        self.core.expire_approvals()
        self._reap()
        with self._guard:
            skip_ids = set(self._inflight)
        self.core.recover_leases(skip_ids)
        while True:
            with self._guard:
                if len(self._inflight) >= int(self.cfg.get("max_concurrent", 3)):
                    break
            claimed = self.core.claim_one()
            if not claimed:
                break
            prepared = self.core.prepare_dispatch(claimed["id"])
            if prepared["action"] != "dispatch":
                continue
            envelope = prepared["envelope"]
            timeout = int((envelope.get("constraints") or {}).get("timeout_minutes") or 20) * 60
            future = self._pool.submit(self._run_one, claimed["id"], envelope, timeout)
            with self._guard:
                self._inflight[claimed["id"]] = future

    def run_until_idle(self, timeout: float = 30) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.tick()
            with self._guard:
                busy = bool(self._inflight)
            pending = self.core.db.query_one(
                "SELECT id FROM tasks WHERE status IN ('ready', 'claimed', 'running') LIMIT 1"
            )
            if not busy and not pending:
                return
            time.sleep(0.1)
        raise TimeoutError("调度未在时限内空闲")

    def _run_one(self, task_id: str, envelope: dict[str, Any], timeout: float) -> None:
        stop_renew = threading.Event()

        def renew() -> None:
            while not stop_renew.wait(max(5, float(self.cfg.get("lease_seconds", 120)) / 3)):
                self.core.renew_lease(task_id)

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            result = dispatch(envelope, self.cfg, timeout_seconds=timeout + 5)
            if result.get("status") == "success" and envelope.get("checks"):
                constraints = envelope.get("constraints") or {}
                repo = envelope.get("repo") or None
                commit = result.get("output_commit")
                if constraints.get("code_step", True) and repo and not commit:
                    # 缺少交接提交时由核心按 worktree-conflict 拒绝，不在脏工作树上跑检查
                    result["acceptance_evidence"] = []
                else:
                    worktree = None
                    if not (repo and commit):
                        if constraints.get("code_step", True) and repo:
                            try:
                                worktree = worktree_paths(self.cfg, envelope)[1]
                            except Exception:
                                worktree = as_wsl(repo)
                        elif repo:
                            worktree = as_wsl(repo)
                    result["acceptance_evidence"] = run_checks(
                        envelope,
                        worktree,
                        repo=repo,
                        commit=commit,
                        timeout=self.cfg.get("check_timeout_seconds", 60),
                    )
            result["attempt"] = envelope.get("attempt")
            self.core.apply_result(task_id, result)
        finally:
            stop_renew.set()

    def _reap(self) -> None:
        with self._guard:
            done = [task_id for task_id, future in self._inflight.items() if future.done()]
            for task_id in done:
                future = self._inflight.pop(task_id)
                try:
                    future.result()
                except Exception as exc:
                    task = self.core.get_task(task_id)
                    self.core.apply_result(
                        task_id,
                        {
                            "status": "failed",
                            "exit_code": None,
                            "artifacts": {},
                            "output_commit": None,
                            "approval_request": None,
                            "acceptance_evidence": [],
                            "attempt": task.get("attempt"),
                            "error": {"type": "agent-error", "message": str(exc)},
                        },
                    )

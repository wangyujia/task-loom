"""Single-process scheduler with flock, lease recovery and adapter dispatch."""

from __future__ import annotations

import fcntl
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from tloom.core import Core
from tloom.dispatch import dispatch, run_checks
from tloom.errors import CoreError
from tloom.paths import as_wsl
from tloom.worktree import worktree_paths


@dataclass
class _Inflight:
    future: Any
    event: threading.Event
    attempt: int | None


class Scheduler:
    def __init__(self, core: Core, cfg: dict[str, Any]):
        self.core = core
        self.cfg = cfg
        self._stop = threading.Event()
        self._lock_fh = None
        self._pool = ThreadPoolExecutor(max_workers=int(cfg.get("max_concurrent", 3)))
        self._inflight: dict[str, _Inflight] = {}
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
        with self._guard:
            events = [entry.event for entry in self._inflight.values()]
        for event in events:
            event.set()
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
        skip_ids |= self.core.inflight_task_ids()
        self.core.recover_leases(skip_ids)
        while True:
            with self._guard:
                if len(self._inflight) >= int(self.cfg.get("max_concurrent", 3)):
                    break
                local_inflight = set(self._inflight)
            claimed = self.core.claim_one(exclude_ids=local_inflight)
            if not claimed:
                break
            try:
                prepared = self.core.prepare_dispatch(claimed["id"])
            except CoreError:
                continue
            if prepared["action"] != "dispatch":
                continue
            envelope = prepared["envelope"]
            timeout = int((envelope.get("constraints") or {}).get("timeout_minutes") or 20) * 60
            event = self.core.register_inflight(claimed["id"])
            if event.is_set():
                self.core.unregister_inflight(claimed["id"], event)
                continue
            future = self._pool.submit(
                self._run_one, claimed["id"], envelope, timeout, event
            )
            entry = _Inflight(
                future=future,
                event=event,
                attempt=envelope.get("attempt"),
            )
            task_id = claimed["id"]
            future.add_done_callback(
                lambda _fut, tid=task_id, ev=event: self.core.unregister_inflight(tid, ev)
            )
            with self._guard:
                self._inflight[task_id] = entry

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

    def _run_one(
        self,
        task_id: str,
        envelope: dict[str, Any],
        timeout: float,
        cancel_event: threading.Event | None = None,
    ) -> None:
        stop_renew = threading.Event()

        def renew() -> None:
            while not stop_renew.wait(max(5, float(self.cfg.get("lease_seconds", 120)) / 3)):
                if cancel_event is not None and cancel_event.is_set():
                    return
                self.core.renew_lease(task_id)

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            result = dispatch(
                envelope,
                self.cfg,
                timeout_seconds=timeout + 5,
                cancel_event=cancel_event,
            )
            if cancel_event is not None and cancel_event.is_set():
                return
            if result.get("status") == "cancelled":
                return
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
                        cancel_event=cancel_event,
                    )
            if cancel_event is not None and cancel_event.is_set():
                return
            result["attempt"] = envelope.get("attempt")
            self.core.apply_result(task_id, result)
        finally:
            stop_renew.set()

    def _reap(self) -> None:
        with self._guard:
            done = [
                (task_id, entry)
                for task_id, entry in self._inflight.items()
                if entry.future.done()
            ]
            for task_id, _entry in done:
                self._inflight.pop(task_id, None)
        for task_id, entry in done:
            self.core.unregister_inflight(task_id, entry.event)
            try:
                entry.future.result()
            except Exception as exc:
                self.core.apply_result(
                    task_id,
                    {
                        "status": "failed",
                        "exit_code": None,
                        "artifacts": {},
                        "output_commit": None,
                        "approval_request": None,
                        "acceptance_evidence": [],
                        "attempt": entry.attempt,
                        "error": {"type": "agent-error", "message": str(exc)},
                    },
                )

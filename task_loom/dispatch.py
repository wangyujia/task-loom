"""Invoke a stateless adapter and return its result. Core writes SQLite."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
from typing import Any

from task_loom.paths import as_wsl


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def adapter_script(worker: str, cfg: dict[str, Any]) -> str:
    mode = cfg.get("adapter_mode") or "auto"
    if mode == "mock" or worker == "mock":
        return os.path.join(ROOT, "adapters", "mock.sh")
    return os.path.join(ROOT, "adapters", f"{worker}.sh")


def run_with_timeout(
    cmd: list[str],
    timeout: float,
    cwd: str | None = None,
    input_text: str | None = None,
) -> dict[str, Any]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        return {
            "returncode": proc.returncode,
            "stdout": stdout or "",
            "stderr": stderr or "",
            "timed_out": False,
        }
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        stdout, stderr = proc.communicate()
        return {
            "returncode": proc.returncode,
            "stdout": stdout or "",
            "stderr": stderr or "",
            "timed_out": True,
        }


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    _kill_descendants(proc.pid)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _kill_descendants(pid: int) -> None:
    try:
        listed = subprocess.run(
            ["ps", "-o", "pid=", "--ppid", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return
    for line in listed.stdout.splitlines():
        child = line.strip()
        if not child.isdigit():
            continue
        child_pid = int(child)
        _kill_descendants(child_pid)
        try:
            os.kill(child_pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def dispatch(envelope: dict[str, Any], cfg: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
    worker = envelope.get("worker") or "grok"
    script = adapter_script(worker, cfg)
    if not os.path.isfile(script):
        return {
            "status": "failed",
            "exit_code": None,
            "artifacts": {},
            "output_commit": None,
            "approval_request": None,
            "acceptance_evidence": [],
            "error": {"type": "cli-unavailable", "message": f"找不到 adapter: {script}"},
        }
    with tempfile.TemporaryDirectory(prefix="task-loom-") as tmp:
        env_path = os.path.join(tmp, "envelope.json")
        result_path = os.path.join(tmp, "result.json")
        with open(env_path, "w", encoding="utf-8") as fh:
            json.dump({"envelope": envelope, "config": _public_cfg(cfg)}, fh, ensure_ascii=False)
        proc = run_with_timeout(
            ["bash", script, env_path, result_path],
            timeout=timeout_seconds,
            cwd=ROOT,
        )
        if proc["timed_out"]:
            return {
                "status": "timeout",
                "exit_code": None,
                "artifacts": {},
                "output_commit": envelope.get("input_commit"),
                "approval_request": None,
                "acceptance_evidence": [],
                "error": {"type": "timeout", "message": "CLI 运行超过 timeout_minutes"},
            }
        if os.path.isfile(result_path):
            with open(result_path, encoding="utf-8") as fh:
                result = json.load(fh)
            result.setdefault("exit_code", proc["returncode"])
            return result
        return {
            "status": "failed",
            "exit_code": proc["returncode"],
            "artifacts": {},
            "output_commit": None,
            "approval_request": None,
            "acceptance_evidence": [],
            "error": {
                "type": "agent-error",
                "message": (proc["stderr"] or proc["stdout"] or "adapter 没有返回 result")[-4000:],
            },
        }


def _public_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "worktrees_root": cfg.get("worktrees_root"),
        "artifacts_dir": cfg.get("artifacts_dir"),
        "adapter_mode": cfg.get("adapter_mode"),
        "repo_root": ROOT,
    }


def run_checks(envelope: dict[str, Any], worktree_wsl: str | None) -> list[dict[str, Any]]:
    evidence = []
    cwd = worktree_wsl or as_wsl(envelope.get("repo") or ".")
    for check in envelope.get("checks") or []:
        command = check if isinstance(check, str) else check.get("command")
        if not command:
            evidence.append({"check": check, "ok": False, "output": "空检查"})
            continue
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=cwd if os.path.isdir(cwd) else None,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            evidence.append(
                {
                    "check": command,
                    "ok": proc.returncode == 0,
                    "output": (proc.stdout + proc.stderr)[-2000:],
                }
            )
        except subprocess.TimeoutExpired as exc:
            output = ""
            if exc.stdout:
                output += exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
            if exc.stderr:
                output += exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode("utf-8", "replace")
            evidence.append(
                {
                    "check": command,
                    "ok": False,
                    "output": (output or "检查超时")[-2000:],
                }
            )
    return evidence

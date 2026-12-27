"""Invoke a stateless adapter and return its result. Core writes SQLite."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
from typing import Any

from tloom.paths import as_wsl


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
    with tempfile.TemporaryDirectory(prefix="tloom-") as tmp:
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
        "simulate_cli": cfg.get("simulate_cli"),
        "during_enabled_workers": cfg.get("during_enabled_workers") or [],
        "repo_root": ROOT,
    }


def check_command(check: Any) -> str | None:
    if isinstance(check, str):
        command = check
    elif isinstance(check, dict):
        command = check.get("command")
    else:
        command = None
    text = str(command or "").strip()
    return text or None


def has_check_command(checks: list[Any]) -> bool:
    return any(check_command(item) for item in checks or [])


def _check_timeout(timeout: float | None) -> float:
    try:
        value = float(timeout) if timeout is not None else 60.0
    except (TypeError, ValueError):
        value = 60.0
    return value if value > 0 else 60.0


def _checkout_commit(repo: str, commit: str) -> tuple[str, str]:
    repo_wsl = as_wsl(repo)
    base = "/tmp" if os.path.isdir("/tmp") else None
    root = tempfile.mkdtemp(prefix="tloom-check-", dir=base)
    checkout = os.path.join(root, "checkout")
    proc = subprocess.run(
        ["git", "-C", repo_wsl, "worktree", "add", "--detach", checkout, commit],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        shutil.rmtree(root, ignore_errors=True)
        detail = (proc.stderr or proc.stdout or "git worktree add 失败").strip()
        raise RuntimeError(detail[-1000:])
    return root, checkout


def _remove_checkout(repo: str, root: str) -> None:
    checkout = os.path.join(root, "checkout")
    repo_wsl = as_wsl(repo)
    try:
        proc = subprocess.run(
            ["git", "-C", repo_wsl, "worktree", "remove", "--force", checkout],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            subprocess.run(
                ["git", "-C", repo_wsl, "worktree", "prune"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
    except OSError:
        pass
    shutil.rmtree(root, ignore_errors=True)


def run_checks(
    envelope: dict[str, Any],
    worktree_wsl: str | None = None,
    *,
    repo: str | None = None,
    commit: str | None = None,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    checks = envelope.get("checks") or []
    if not checks:
        return []
    timeout_seconds = _check_timeout(timeout)
    checkout_root = None
    checkout_error = None
    cwd = worktree_wsl or as_wsl(repo or envelope.get("repo") or ".")
    if repo and commit:
        try:
            checkout_root, cwd = _checkout_commit(repo, commit)
        except Exception as exc:
            checkout_error = str(exc)
    evidence = []
    try:
        for check in checks:
            command = check_command(check)
            if not command:
                evidence.append({"check": check, "ok": False, "output": "空检查"})
                continue
            if checkout_error:
                evidence.append(
                    {
                        "check": command,
                        "ok": False,
                        "output": f"无法检出 output_commit: {checkout_error}"[-2000:],
                    }
                )
                continue
            if not cwd or not os.path.isdir(cwd):
                evidence.append(
                    {"check": command, "ok": False, "output": f"检查目录不存在: {cwd or ''}"}
                )
                continue
            proc = run_with_timeout(
                ["bash", "-c", command],
                timeout=timeout_seconds,
                cwd=cwd,
            )
            output = (proc.get("stdout") or "") + (proc.get("stderr") or "")
            if proc["timed_out"]:
                evidence.append(
                    {"check": command, "ok": False, "output": (output + "检查超时")[-2000:]}
                )
            else:
                evidence.append(
                    {
                        "check": command,
                        "ok": proc["returncode"] == 0,
                        "output": output[-2000:],
                    }
                )
    finally:
        if checkout_root and repo:
            _remove_checkout(repo, checkout_root)
    return evidence

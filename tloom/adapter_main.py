"""Shared adapter runtime. Prepares worktree, runs a worker, returns result."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Any

from tloom.dispatch import run_checks, run_with_timeout
from tloom.history import attempt_paths, write_json, write_text
from tloom.paths import as_win, as_win_accessible, as_wsl, is_windows_path
from tloom.worktree import (
    assert_output_commit,
    collect_diff,
    commit_if_needed,
    has_uncommitted,
    prepare_worktree,
)


CLI_CANDIDATES = {
    "grok": [
        "grok",
        "/mnt/c/Users/Administrator/AppData/Local/grok/bin/grok.exe",
        "/mnt/c/Users/Administrator/.grok/bin/grok.exe",
    ],
    "agy": [
        "agy",
        "/mnt/c/Users/Administrator/AppData/Local/agy/bin/agy.exe",
    ],
    "codebuddy": [
        "codebuddy",
        "cbc",
        "/mnt/c/Users/Administrator/AppData/Local/codebuddy/bin/codebuddy.exe",
        "/mnt/c/Users/Administrator/AppData/Local/codebuddy/bin/codebuddy.cmd",
    ],
    "hermes": ["hermes", "/root/.local/bin/hermes"],
}

GROK_DENY = [
    "Bash(git push*)",
    "Bash(* git push*)",
    "Bash(rm *)",
    "Bash(rmdir *)",
    "Bash(del *)",
    "Bash(Remove-Item *)",
    "Bash(npm install*)",
    "Bash(pip install*)",
    "Bash(pip3 install*)",
]


def main(argv: list[str]) -> int:
    worker = argv[1]
    envelope_path = argv[2]
    result_path = argv[3]
    with open(envelope_path, encoding="utf-8") as fh:
        payload = json.load(fh)
    envelope = payload["envelope"]
    cfg = payload["config"]
    result = run_worker(worker, envelope, cfg)
    if envelope.get("attempt") is not None:
        result["attempt"] = envelope.get("attempt")
    with open(result_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False)
    return 0 if result.get("status") in {"success", "awaiting-approval"} else 1


def run_worker(worker: str, envelope: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    artifacts_dir = _artifact_dir(cfg, envelope)
    os.makedirs(artifacts_dir, exist_ok=True)
    paths = attempt_paths(artifacts_dir)
    log_path = paths["log"]
    summary_path = paths["summary"]
    diff_path = paths["diff"]
    constraints = envelope.get("constraints") or {}
    code_step = constraints.get("code_step", True)
    worktree = None
    workdir = None
    try:
        if code_step and envelope.get("repo"):
            worktree = prepare_worktree(cfg, envelope)
            workdir = worktree
        elif envelope.get("repo"):
            workdir = _repo_workdir(envelope["repo"])
        prompt = build_prompt(envelope, worktree, extra=envelope.get("extra_prompt"))
        write_text(paths["prompt"], prompt)
        if envelope.get("resume"):
            result = _resume_gated_action(envelope, worktree, artifacts_dir)
            _write_meta(paths["meta"], envelope, worktree, result)
            return result
        if worker == "mock":
            output = _run_mock(envelope, worktree, prompt)
            exit_code = 0
        else:
            cli = _find_cli(worker)
            if not cli:
                result = _fail("cli-unavailable", f"{worker} CLI 未安装或不在 PATH", artifacts_dir)
                _write_meta(paths["meta"], envelope, worktree, result)
                return result
            invoked = _invoke_cli(worker, cli, envelope, workdir, prompt, cfg, artifacts_dir)
            if invoked["timed_out"]:
                _write(log_path, invoked.get("output") or "CLI 运行超过 timeout_minutes")
                result = {
                    "status": "timeout",
                    "exit_code": None,
                    "artifacts": {"diff": diff_path, "summary": summary_path, "log": log_path, "prompt": paths["prompt"]},
                    "output_commit": envelope.get("input_commit"),
                    "approval_request": None,
                    "acceptance_evidence": [],
                    "error": {"type": "timeout", "message": "CLI 运行超过 timeout_minutes"},
                }
                _write_meta(paths["meta"], envelope, worktree, result)
                return result
            exit_code, output = invoked["returncode"], invoked["output"]
        _write(log_path, output)
        output_commit = envelope.get("input_commit")
        diff_text = ""
        if worktree:
            if has_uncommitted(worktree["wsl"]):
                output_commit = commit_if_needed(
                    worktree["wsl"], f"tloom {envelope['id']} handoff"
                )
            else:
                output_commit = commit_if_needed(worktree["wsl"], "noop")
            assert_output_commit(worktree["wsl"], envelope.get("input_commit") or output_commit, output_commit)
            diff_text = collect_diff(worktree["wsl"], envelope.get("input_commit") or output_commit)
        elif code_step and envelope.get("repo"):
            result = _fail("worktree-conflict", "代码步骤没有准备工作树", artifacts_dir)
            _write_meta(paths["meta"], envelope, worktree, result)
            return result
        _write(diff_path, diff_text)
        _write(summary_path, output[-4000:] if output else envelope.get("goal") or "")
        evidence = run_checks(envelope, (workdir or {}).get("wsl") if workdir else None)
        status = "success" if exit_code == 0 else "failed"
        if status == "success" and code_step and envelope.get("repo") and not output_commit:
            result = _fail("worktree-conflict", "缺少 output_commit，停止交接", artifacts_dir)
            _write_meta(paths["meta"], envelope, worktree, result)
            return result
        result = {
            "status": status,
            "exit_code": exit_code,
            "artifacts": {
                "diff": diff_path,
                "summary": summary_path,
                "log": log_path,
                "prompt": paths["prompt"],
            },
            "output_commit": output_commit,
            "approval_request": None,
            "acceptance_evidence": evidence,
            "error": None
            if status == "success"
            else {"type": "agent-error", "message": output[-2000:] or f"exit {exit_code}"},
        }
        _write_meta(paths["meta"], envelope, worktree, result)
        return result
    except Exception as exc:  # adapter must always return a result object
        result = _fail(getattr(exc, "code", "agent-error"), str(exc), artifacts_dir)
        _write_meta(paths["meta"], envelope, worktree, result)
        return result


def build_prompt(
    envelope: dict[str, Any],
    worktree: dict[str, str] | None,
    extra: list[str] | None = None,
) -> str:
    constraints = envelope.get("constraints") or {}
    confirm_points = []
    if envelope.get("confirm_before"):
        confirm_points.append("执行前确认")
    if envelope.get("confirm_after"):
        confirm_points.append("执行后确认")
    lines = [
        f"任务: {envelope.get('goal')}",
        f"步骤: {envelope.get('step_name') or envelope.get('id')}",
        f"Agent: {envelope.get('worker') or ''}",
        f"仓库: {envelope.get('repo') or ''}",
        f"输入提交: {envelope.get('input_commit') or ''}",
        f"确认点: {'、'.join(confirm_points) if confirm_points else '无'}",
        "验收:",
    ]
    for item in envelope.get("acceptance") or []:
        lines.append(f"- {item}")
    lines.append("上游产物路径:")
    upstream = False
    for inp in envelope.get("inputs") or []:
        upstream_artifacts = inp.get("artifacts") or {}
        summary = f"- 任务 {inp.get('task_id')} 输出提交 {inp.get('output_commit') or ''}"
        lines.append(summary)
        for key in ("summary", "log", "diff", "prompt"):
            path = upstream_artifacts.get(key)
            if path:
                lines.append(f"  {key}: {path}")
                upstream = True
    if not upstream:
        lines.append("- 无")
    lines.append("约束:")
    lines.append(
        f"- 只改当前工作树；push={constraints.get('push', 'forbidden')}；"
        f"timeout_minutes={constraints.get('timeout_minutes', 20)}；"
        f"code_step={bool(constraints.get('code_step', True))}；"
        "不要删仓库外文件；不要安装依赖，除非已经获得确认。"
    )
    agents = None
    if worktree:
        candidate = os.path.join(worktree["wsl"], "AGENTS.md")
        if os.path.isfile(candidate):
            agents = candidate
    elif envelope.get("repo"):
        candidate = os.path.join(as_wsl(envelope["repo"]), "AGENTS.md")
        if os.path.isfile(candidate):
            agents = candidate
        lines.append(f"请在仓库 {envelope['repo']} 中阅读代码与文档，不要改这个仓库。")
    if worktree:
        lines.append(f"当前工作树: {worktree.get('win') or worktree.get('wsl')}")
    if agents:
        lines.append(f"请遵守 {agents} 中的约定。")
    for item in extra or []:
        lines.append(item)
    lines.append("完成后给出简要结论。")
    return "\n".join(lines)


def _run_mock(envelope: dict[str, Any], worktree: dict[str, str] | None, prompt: str) -> str:
    if worktree:
        marker = os.path.join(worktree["wsl"], f".tloom-{envelope['id']}.txt")
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write(prompt)
    return f"mock ok: {envelope.get('goal')}"


def _invoke_cli(
    worker: str,
    cli: str,
    envelope: dict[str, Any],
    workdir: dict[str, str] | None,
    prompt: str,
    cfg: dict[str, Any],
    artifacts_dir: str,
) -> dict[str, Any]:
    timeout = int((envelope.get("constraints") or {}).get("timeout_minutes") or 20) * 60
    cwd_win = workdir["win"] if workdir else None
    cwd_wsl = workdir["wsl"] if workdir else None
    if worker == "hermes":
        cmd = [cli, "chat", "--oneshot", "-Q", "--query-file", "-"]
        if cwd_wsl:
            cmd.extend(["--in", cwd_wsl])
        proc = run_with_timeout(cmd, timeout=timeout, cwd=cwd_wsl, input_text=prompt)
        return {
            "timed_out": proc["timed_out"],
            "returncode": proc["returncode"],
            "output": (proc["stdout"] or "") + (proc["stderr"] or ""),
        }

    prompt_wsl, prompt_win = _prompt_paths(cfg, envelope)
    _write(prompt_wsl, prompt)
    try:
        args = _cli_args(worker, prompt, envelope, prompt_win, cwd_win)
        proc = _run_windows_cli(cli, args, cwd_win, cwd_wsl, timeout, cfg, envelope)
    finally:
        try:
            os.remove(prompt_wsl)
        except OSError:
            pass
    return {
        "timed_out": proc["timed_out"],
        "returncode": proc["returncode"],
        "output": (proc["stdout"] or "") + (proc["stderr"] or ""),
    }


def _cli_args(
    worker: str,
    prompt: str,
    envelope: dict[str, Any],
    prompt_win: str,
    cwd_win: str | None,
) -> list[str]:
    model = envelope.get("model")
    if worker == "grok":
        args = [
            "--prompt-file",
            prompt_win,
            "--output-format",
            "json",
            "--no-auto-update",
            "--always-approve",
        ]
        if cwd_win:
            args.extend(["--cwd", cwd_win])
        for rule in GROK_DENY:
            args.extend(["--deny", rule])
        if model and model != "auto":
            args.extend(["-m", str(model)])
        return args
    if worker == "agy":
        return ["-p", prompt]
    if worker == "codebuddy":
        args = ["-p", prompt, "-y", "--output-format", "json"]
        for rule in (
            "Bash(git push*)",
            "Bash(rm *)",
            "Bash(rmdir *)",
            "Bash(del *)",
            "Bash(npm install*)",
            "Bash(pip install*)",
        ):
            args.extend(["--disallowedTools", rule])
        return args
    return ["-p", prompt]


def _run_windows_cli(
    cli: str,
    args: list[str],
    cwd_win: str | None,
    cwd_wsl: str | None,
    timeout: float,
    cfg: dict[str, Any],
    envelope: dict[str, Any],
) -> dict[str, Any]:
    linux_exe = _linux_executable(cli)
    if linux_exe and not linux_exe.lower().endswith((".cmd", ".bat")):
        return run_with_timeout([linux_exe, *args], timeout=timeout, cwd=cwd_wsl)

    win_cli = _windows_cli(cli)
    args_wsl, args_win = _args_paths(cfg, envelope)
    with open(args_wsl, "w", encoding="utf-8") as fh:
        json.dump(args, fh, ensure_ascii=False)
    script = os.path.join(os.path.dirname(__file__), "..", "adapters", "run_cli.ps1")
    script_win = as_win_accessible(os.path.abspath(script))
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        script_win,
        "-Cwd",
        cwd_win or as_win_accessible(os.getcwd()),
        "-Cli",
        win_cli,
        "-ArgsJson",
        args_win,
    ]
    try:
        return run_with_timeout(cmd, timeout=timeout)
    finally:
        try:
            os.remove(args_wsl)
        except OSError:
            pass


def _resume_gated_action(
    envelope: dict[str, Any],
    worktree: dict[str, str] | None,
    artifacts_dir: str,
) -> dict[str, Any]:
    action = (envelope.get("resume") or {}).get("action")
    if action == "push":
        return _fail(
            "permission-denied",
            "第一版禁止自动 push；确认方案不代表授权 push",
            artifacts_dir,
        )
    return _fail(
        "permission-denied",
        "第一版不能在 CLI 中途安全恢复该动作，已停止且不重放整步",
        artifacts_dir,
    )


def _find_cli(worker: str) -> str | None:
    for candidate in CLI_CANDIDATES.get(worker, [worker]):
        if os.path.isabs(candidate) and os.path.exists(candidate):
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    try:
        proc = subprocess.run(
            ["cmd.exe", "/c", f"where {worker}"],
            capture_output=True,
        )
        stdout = _decode_cli_output(proc.stdout)
        if proc.returncode == 0:
            line = stdout.splitlines()[0].strip() if stdout.splitlines() else ""
            if line:
                return line
    except OSError:
        return None
    return None


def _linux_executable(cli: str) -> str | None:
    lower = cli.lower()
    if lower.endswith((".cmd", ".bat")):
        return None
    if is_windows_path(cli):
        wsl = as_wsl(cli)
        return wsl if os.path.exists(wsl) else None
    if os.path.isabs(cli) and os.path.exists(cli):
        return cli
    return shutil.which(cli)


def _windows_cli(cli: str) -> str:
    if cli.startswith("/mnt/"):
        from tloom.paths import wsl_to_win

        return wsl_to_win(cli)
    return cli


def _prompt_paths(cfg: dict[str, Any], envelope: dict[str, Any]) -> tuple[str, str]:
    return _runtime_paths(cfg, envelope, ".txt")


def _args_paths(cfg: dict[str, Any], envelope: dict[str, Any]) -> tuple[str, str]:
    return _runtime_paths(cfg, envelope, ".args.json")


def _runtime_paths(cfg: dict[str, Any], envelope: dict[str, Any], suffix: str) -> tuple[str, str]:
    root = cfg.get("worktrees_root") or r"C:\code\.worktrees"
    folder_win = os.path.join(root, ".prompts")
    folder_wsl = as_wsl(folder_win)
    os.makedirs(folder_wsl, exist_ok=True)
    name = f"{envelope['id']}{suffix}"
    return os.path.join(folder_wsl, name), as_win(os.path.join(folder_win, name))


def _repo_workdir(repo: str) -> dict[str, str] | None:
    wsl = as_wsl(repo)
    if not os.path.isdir(wsl):
        return None
    win = as_win(repo) if is_windows_path(repo) else as_win(wsl)
    return {"win": win, "wsl": wsl}


def _decode_cli_output(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    for encoding in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _artifact_dir(cfg: dict[str, Any], envelope: dict[str, Any]) -> str:
    root = cfg.get("artifacts_dir") or os.path.expanduser("~/.tloom/artifacts")
    parent = envelope.get("parent") or "single"
    attempt = int(envelope.get("attempt") or 1)
    return os.path.join(root, parent, envelope["id"], f"attempt-{attempt}")


def _write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text or "")


def _write_meta(
    path: str,
    envelope: dict[str, Any],
    worktree: dict[str, str] | None,
    result: dict[str, Any],
) -> None:
    write_json(
        path,
        {
            "task_id": envelope.get("id"),
            "attempt": envelope.get("attempt"),
            "worker": envelope.get("worker"),
            "input_commit": envelope.get("input_commit"),
            "output_commit": result.get("output_commit"),
            "exit_code": result.get("exit_code"),
            "status": result.get("status"),
            "worktree": (worktree or {}).get("win") or (worktree or {}).get("wsl"),
        },
    )


def _fail(error_type: str, message: str, artifacts_dir: str) -> dict[str, Any]:
    os.makedirs(artifacts_dir, exist_ok=True)
    paths = attempt_paths(artifacts_dir)
    _write(paths["log"], message)
    if not os.path.isfile(paths["summary"]):
        _write(paths["summary"], "")
    if not os.path.isfile(paths["diff"]):
        _write(paths["diff"], "")
    return {
        "status": "failed",
        "exit_code": None,
        "artifacts": {
            "diff": paths["diff"],
            "summary": paths["summary"],
            "log": paths["log"],
            "prompt": paths["prompt"],
        },
        "output_commit": None,
        "approval_request": None,
        "acceptance_evidence": [],
        "error": {"type": error_type, "message": message},
    }


if __name__ == "__main__":
    sys.exit(main(sys.argv))

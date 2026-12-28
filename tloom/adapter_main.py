"""Shared adapter runtime. Prepares worktree, runs a worker, returns result."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any

from tloom.dispatch import run_with_timeout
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
        resume = envelope.get("resume") or {}
        if resume:
            denial = _resume_denial(worker, resume, cfg)
            if denial:
                result = _fail("permission-denied", denial, artifacts_dir)
                _write_meta(paths["meta"], envelope, worktree, result)
                return result
        if worker == "mock":
            raw_stdout = _run_mock(envelope, worktree, prompt)
            raw_stderr = ""
            exit_code = 0
        else:
            cli = "sim" if cfg.get("simulate_cli") else _find_cli(worker)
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
            exit_code = invoked["returncode"]
            raw_stdout = invoked.get("stdout") or ""
            raw_stderr = invoked.get("stderr") or ""
        combined = raw_stdout + raw_stderr
        _write(log_path, combined)
        meta = _extract_cli_json(raw_stdout) or _extract_cli_json(raw_stderr)
        summary_text = _cli_text(meta) or combined.strip()
        approval = _approval_request(meta)
        if approval and exit_code == 0:
            _write(summary_path, (summary_text or "等待确认")[-4000:])
            result = {
                "status": "awaiting-approval",
                "exit_code": exit_code,
                "artifacts": {
                    "diff": diff_path,
                    "summary": summary_path,
                    "log": log_path,
                    "prompt": paths["prompt"],
                },
                "output_commit": envelope.get("input_commit"),
                "approval_request": approval,
                "progress": _meta_progress(meta),
                "acceptance_evidence": [],
                "error": None,
            }
            _write_meta(paths["meta"], envelope, worktree, result)
            return result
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
        failed = exit_code != 0 or _meta_failed(meta)
        if failed:
            error_type, error_message = _classify_cli_failure(combined, meta, exit_code)
            summary_text = summary_text or combined or f"exit {exit_code}"
        else:
            error_type, error_message = None, None
            summary_text = summary_text or envelope.get("goal") or ""
        _write(summary_path, summary_text[-4000:])
        if not failed and code_step and envelope.get("repo") and not output_commit:
            result = _fail("worktree-conflict", "缺少 output_commit，停止交接", artifacts_dir)
            _write_meta(paths["meta"], envelope, worktree, result)
            return result
        result = {
            "status": "failed" if failed else "success",
            "exit_code": exit_code,
            "artifacts": {
                "diff": diff_path,
                "summary": summary_path,
                "log": log_path,
                "prompt": paths["prompt"],
            },
            "output_commit": output_commit,
            "approval_request": None,
            "acceptance_evidence": [],
            "error": None
            if not failed
            else {
                "type": error_type or "agent-error",
                "message": (error_message or summary_text or f"exit {exit_code}")[-2000:],
            },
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
    context = envelope.get("context") or {}
    context_upstream = context.get("upstream") or {}
    upstream = False
    for inp in envelope.get("inputs") or []:
        upstream_artifacts = inp.get("artifacts") or {}
        inp_attempt = int(inp.get("attempt") or 1)
        upstream_context = (
            context_upstream.get(f"{inp.get('task_id')}:{inp_attempt}")
            or context_upstream.get(str(inp.get("task_id")))
            or {}
        )
        context_files = upstream_context.get("files") or {}
        summary = f"- 任务 {inp.get('task_id')} 输出提交 {inp.get('output_commit') or ''}"
        if upstream_context.get("attempt"):
            summary += f"（第 {upstream_context['attempt']} 次尝试）"
        lines.append(summary)
        for key in ("summary", "log", "diff", "prompt"):
            path = context_files.get(key) or upstream_artifacts.get(key)
            if path:
                lines.append(f"  {key}: {path}")
                upstream = True
    if not upstream:
        lines.append("- 无")
    if context:
        lines.append("共享上下文:")
        if context.get("brief"):
            lines.append(f"- 运行简报: {context['brief']}")
        if context.get("task"):
            lines.append(f"- 当前任务说明: {context['task']}")
        if context.get("reports"):
            lines.append(f"- 步骤报告目录: {context['reports']}")
        if context.get("artifacts"):
            lines.append(f"- 产物副本目录: {context['artifacts']}")
        wrapper = context.get("wrapper")
        if wrapper:
            if context.get("run_id"):
                scope_flag = f"--run {context['run_id']}"
            elif context.get("task_id"):
                scope_flag = f"--task {context['task_id']}"
            else:
                scope_flag = f"--run {context.get('run_key') or ''}"
            lines.append(f"- 只读查询入口（Windows 可用）: {wrapper}")
            lines.append(f'  查看简报或任务说明: "{wrapper}" show {scope_flag}')
            lines.append(f'  搜索历史: "{wrapper}" search {scope_flag} --query 关键词')
            lines.append(f'  查收消息与确认: "{wrapper}" inbox {scope_flag}')
        if context.get("summary"):
            lines.append("运行上下文摘要:")
            lines.append(context["summary"])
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
    resume = envelope.get("resume") or {}
    if resume:
        lines.append("续跑上下文:")
        lines.append(
            f"- 已批准确认: {resume.get('approval_id') or ''}（内容版本 {resume.get('content_version') or ''}）"
        )
        lines.append(f"- 已批准动作: {resume.get('action') or ''}")
        if resume.get("summary"):
            lines.append(f"- 批准说明: {resume.get('summary')}")
        if resume.get("progress"):
            lines.append(f"- 上次进度: {resume.get('progress')}")
        lines.append("- 要求幂等：此前已完成的动作不要重复执行；只从已批准动作继续，不重放整步。")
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
    simulate = bool(cfg.get("simulate_cli"))
    if worker == "hermes":
        cmd = [cli, "chat", "--oneshot", "-Q", "--query-file", "-"]
        if cwd_wsl:
            cmd.extend(["--in", cwd_wsl])
        if simulate:
            cmd = [sys.executable, _sim_script(), "hermes", *cmd[1:]]
        proc = run_with_timeout(cmd, timeout=timeout, cwd=cwd_wsl, input_text=prompt)
        return _invocation_result(proc)

    prompt_wsl, prompt_win = _prompt_paths(cfg, envelope)
    _write(prompt_wsl, prompt)
    try:
        args = _cli_args(worker, prompt, envelope, prompt_win, cwd_win)
        if simulate:
            proc = run_with_timeout(
                [sys.executable, _sim_script(), worker, *args],
                timeout=timeout,
                cwd=cwd_wsl,
            )
        else:
            proc = _run_windows_cli(cli, args, cwd_win, cwd_wsl, timeout, cfg, envelope)
    finally:
        try:
            os.remove(prompt_wsl)
        except OSError:
            pass
    return _invocation_result(proc)


def _invocation_result(proc: dict[str, Any]) -> dict[str, Any]:
    stdout = proc.get("stdout") or ""
    stderr = proc.get("stderr") or ""
    return {
        "timed_out": bool(proc.get("timed_out")),
        "returncode": proc.get("returncode"),
        "stdout": stdout,
        "stderr": stderr,
        "output": stdout + stderr,
    }


def _sim_script() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "adapters", "sim_cli.py"))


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


def _resume_denial(worker: str, resume: dict[str, Any], cfg: dict[str, Any]) -> str | None:
    action = str((resume or {}).get("action") or "")
    if action == "push":
        return "第一版禁止自动 push；确认方案不代表授权 push"
    if not action:
        return "续跑缺少已批准动作，已停止且不重放整步"
    enabled = cfg.get("during_enabled_workers") or []
    if worker not in enabled:
        return "第一版不能在 CLI 中途安全恢复该动作，已停止且不重放整步"
    return None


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


AUTH_PATTERN = re.compile(
    r"not logged in|not authenticated|unauthori[sz]ed|authentication|invalid api key|"
    r"login required|\b401\b|auth-failed|未登录|登录失败|认证失败|鉴权",
    re.IGNORECASE,
)
PERMISSION_PATTERN = re.compile(
    r"permission denied|not allowed|disallowed|denied by|permission-denied|"
    r"\bforbidden\b|权限不足|拒绝访问|不允许",
    re.IGNORECASE,
)
KNOWN_ERROR_TYPES = {
    "cli-unavailable",
    "auth-failed",
    "permission-denied",
    "timeout",
    "worktree-conflict",
    "agent-error",
    "check-failed",
    "dependency-failed",
}


def _extract_cli_json(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        data = None
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        for item in reversed(data):
            if isinstance(item, dict):
                return item
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(item, dict):
            return item
    return None


def _cli_text(meta: dict[str, Any] | None) -> str:
    if not isinstance(meta, dict):
        return ""
    for key in ("result", "text", "output", "final", "message", "content"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            parts = []
            for item in value:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, dict):
                    for subkey in ("text", "content", "result"):
                        sub = item.get(subkey)
                        if isinstance(sub, str) and sub.strip():
                            parts.append(sub.strip())
                            break
            if parts:
                return "\n".join(parts)
    return ""


def _approval_request(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(meta, dict):
        return None
    raw = meta.get("approval_request")
    if not isinstance(raw, dict):
        return None
    action = str(raw.get("action") or "").strip()
    if not action:
        return None
    request = {
        "action": action,
        "summary": str(raw.get("summary") or "").strip() or f"请求执行 {action}",
    }
    if raw.get("content_version"):
        request["content_version"] = str(raw["content_version"])
    return request


def _meta_progress(meta: dict[str, Any] | None) -> str:
    if not isinstance(meta, dict):
        return ""
    progress = meta.get("progress")
    if not progress and isinstance(meta.get("approval_request"), dict):
        progress = meta["approval_request"].get("progress")
    return str(progress or "").strip()


def _meta_failed(meta: dict[str, Any] | None) -> bool:
    if not isinstance(meta, dict):
        return False
    if meta.get("is_error") is True:
        return True
    if meta.get("error"):
        return True
    subtype = str(meta.get("subtype") or "").lower()
    return subtype in {"error", "failed", "failure"}


def _classify_cli_failure(
    combined: str,
    meta: dict[str, Any] | None,
    exit_code: int | None,
) -> tuple[str, str]:
    text = combined or ""
    explicit = ""
    message = ""
    scan = ""
    if isinstance(meta, dict):
        error = meta.get("error")
        if isinstance(error, dict):
            explicit = str(error.get("type") or error.get("code") or "")
            message = str(error.get("message") or "")
        elif isinstance(error, str):
            message = error
        if not explicit:
            explicit = str(meta.get("error_type") or "")
        scan = "\n".join(part for part in (message, _cli_text(meta)) if part)
    probe = scan or text
    if explicit in KNOWN_ERROR_TYPES:
        return explicit, message or probe or f"exit {exit_code}"
    if AUTH_PATTERN.search(probe):
        return "auth-failed", message or probe[-2000:] or "认证失败"
    if PERMISSION_PATTERN.search(probe):
        return "permission-denied", message or probe[-2000:] or "权限被拒绝"
    return "agent-error", message or text.strip() or f"exit {exit_code}"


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

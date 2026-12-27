#!/usr/bin/env python3
"""Deterministic simulated CLIs for local adapter validation.

Only used when ``simulate_cli`` is enabled in config (or ``TLOOM_SIMULATE_CLI=1``).
It mimics the flags, JSON output and failure modes the adapter expects, and can
emit an in-run approval request so the D2 resume path can be exercised without
installing the real grok / agy / codebuddy CLIs.

This is a test double: passing against it is adapter plumbing evidence, not
V1/V2/V3 real-CLI smoke evidence.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any


MARKER_RE = re.compile(r"sim:([a-z][a-z0-9-]*)(?::([^\s\]\[，,。；;]+))?")
APPROVAL_ID_RE = re.compile(r"已批准确认[:：]\s*([A-Za-z0-9_-]+)")
APPROVED_ACTION_RE = re.compile(r"已批准动作[:：]\s*([A-Za-z0-9_.:-]+)")

HELP_TEXT = """simulated CLI (test double)
usage:
  grok --prompt-file FILE [--output-format json] [--deny RULE] ... [--cwd DIR]
  agy -p PROMPT
  codebuddy -p PROMPT [-y] [--output-format json] [--disallowedTools RULE] ...
  hermes chat --oneshot -Q --query-file -
scenarios (markers in the task goal):
  sim:edit sim:noop sim:check-flags sim:fail sim:auth sim:denied
  sim:during:<action>   request in-run approval; perform action after resume
  sim:sleep:<seconds>
"""


def _to_wsl(path: str) -> str:
    if not path:
        return path
    normalized = path.replace("/", "\\")
    match = re.match(r"^([A-Za-z]):\\(.*)$", normalized)
    if not match:
        return path
    return f"/mnt/{match.group(1).lower()}/{match.group(2).replace(chr(92), '/')}"


def _parse_args(worker: str, argv: list[str]) -> dict[str, Any]:
    options: dict[str, Any] = {
        "prompt": "",
        "prompt_file": "",
        "cwd": "",
        "output_format": "plain",
        "deny": [],
        "always_approve": False,
        "yes": False,
        "no_auto_update": False,
        "model": "auto",
        "help": False,
        "version": False,
        "query_file": "",
        "input_dir": "",
    }
    index = 0
    while index < len(argv):
        arg = argv[index]
        nxt = argv[index + 1] if index + 1 < len(argv) else ""
        if arg in ("--version", "-V"):
            options["version"] = True
        elif arg in ("--help", "-h"):
            options["help"] = True
        elif arg == "--prompt-file":
            options["prompt_file"] = nxt
            index += 1
        elif arg in ("-p", "--prompt", "--print"):
            options["prompt"] = nxt
            index += 1
        elif arg == "--cwd":
            options["cwd"] = nxt
            index += 1
        elif arg == "--output-format":
            options["output_format"] = nxt
            index += 1
        elif arg in ("--deny", "--disallowedTools", "--disallowed-tools"):
            options["deny"].append(nxt)
            index += 1
        elif arg == "--always-approve":
            options["always_approve"] = True
        elif arg == "-y":
            options["yes"] = True
        elif arg == "--no-auto-update":
            options["no_auto_update"] = True
        elif arg in ("-m", "--model"):
            options["model"] = nxt
            index += 1
        elif arg == "--query-file":
            options["query_file"] = nxt
            index += 1
        elif arg == "--in":
            options["input_dir"] = nxt
            index += 1
        index += 1
    return options


def _read_prompt(worker: str, options: dict[str, Any]) -> str:
    if worker == "hermes" and options.get("query_file") == "-":
        return sys.stdin.read()
    if options.get("prompt_file"):
        path = _to_wsl(str(options["prompt_file"]))
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return str(options.get("prompt") or "")


def _emit(
    worker: str,
    options: dict[str, Any],
    text: str,
    extra: dict[str, Any] | None = None,
    error: bool = False,
) -> int:
    json_mode = worker in {"grok", "codebuddy"} and options.get("output_format") in {
        "json",
        "stream-json",
        "streaming-json",
    }
    if json_mode:
        payload: dict[str, Any] = {
            "type": "result",
            "subtype": "error" if error else "success",
            "is_error": bool(error),
            "result": text,
        }
        if extra:
            payload.update(extra)
        print(json.dumps(payload, ensure_ascii=False))
    elif extra and "approval_request" in extra:
        print(json.dumps({"result": text, **extra}, ensure_ascii=False))
    elif error:
        print(text, file=sys.stderr)
    else:
        print(text)
    return 1 if error else 0


def _markers(prompt: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2) or "") for m in MARKER_RE.finditer(prompt)]


def _marker(markers: list[tuple[str, str]], name: str) -> str | None:
    for key, value in markers:
        if key == name:
            return value
    return None


def _resume_context(prompt: str) -> dict[str, str] | None:
    approval = APPROVAL_ID_RE.search(prompt)
    action = APPROVED_ACTION_RE.search(prompt)
    if not approval and not action:
        return None
    return {
        "approval_id": approval.group(1) if approval else "",
        "action": action.group(1) if action else "",
    }


def _check_flags(worker: str, options: dict[str, Any], prompt: str) -> list[str]:
    problems = []
    if not prompt.strip():
        problems.append("empty prompt")
    if worker == "grok":
        if not options["always_approve"]:
            problems.append("missing --always-approve")
        if not options["no_auto_update"]:
            problems.append("missing --no-auto-update")
        if options["output_format"] != "json":
            problems.append("missing --output-format json")
        blob = " ".join(options["deny"])
        if "push" not in blob:
            problems.append("missing --deny push rule")
        if "rm" not in blob:
            problems.append("missing --deny rm rule")
    elif worker == "codebuddy":
        if not options["yes"]:
            problems.append("missing -y")
        if options["output_format"] != "json":
            problems.append("missing --output-format json")
        blob = " ".join(options["deny"])
        if "push" not in blob:
            problems.append("missing --disallowedTools push rule")
        if "rm" not in blob:
            problems.append("missing --disallowedTools rm rule")
    return problems


def _default_edit(worker: str, prompt: str, cwd: str) -> str:
    if "不要改这个仓库" in prompt:
        return ""
    step_match = re.search(r"^步骤:\s*(.+)$", prompt, re.M)
    goal_match = re.search(r"^任务:\s*(.+)$", prompt, re.M)
    step = step_match.group(1).strip() if step_match else ""
    goal = goal_match.group(1).strip() if goal_match else ""
    name = f"sim_{worker}.txt"
    content = f"worker={worker}\nstep={step}\ngoal={goal}\n"
    path = os.path.join(cwd, name)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            if fh.read() == content:
                return ""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return name


def _perform_action(action: str, cwd: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", action)
    path = os.path.join(cwd, f"sim_action_{safe}.txt")
    if os.path.isfile(path):
        return "幂等跳过（动作已完成）"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"action={action}\n")
    return "动作已执行"


def run(worker: str, argv: list[str]) -> int:
    options = _parse_args(worker, argv)
    if options["version"]:
        print(f"{worker} 0.0.0-sim")
        return 0
    if options["help"]:
        print(HELP_TEXT)
        return 0
    prompt = _read_prompt(worker, options)
    cwd = os.getcwd()
    explicit_cwd = _to_wsl(str(options.get("cwd") or options.get("input_dir") or ""))
    if explicit_cwd and os.path.isdir(explicit_cwd):
        cwd = explicit_cwd
        os.chdir(cwd)
    markers = _markers(prompt)

    if _marker(markers, "check-flags") is not None:
        problems = _check_flags(worker, options, prompt)
        if problems:
            return _emit(
                worker,
                options,
                "sim flag check failed: " + "; ".join(problems),
                error=True,
            )

    if _marker(markers, "auth") is not None:
        return _emit(
            worker,
            options,
            "not logged in: authentication failed (simulated)",
            error=True,
        )
    if _marker(markers, "denied") is not None:
        return _emit(
            worker,
            options,
            "permission denied: simulated policy blocks this action",
            error=True,
        )
    if _marker(markers, "fail") is not None:
        return _emit(worker, options, "simulated agent failure", error=True)

    sleep_for = _marker(markers, "sleep")
    if sleep_for:
        try:
            time.sleep(max(0.0, min(60.0, float(sleep_for))))
        except ValueError:
            pass

    during = _marker(markers, "during")
    if during:
        action = during
        context = _resume_context(prompt)
        if not context or not context.get("approval_id") or context.get("action") != action:
            progress = f"已完成 {action} 前的准备"
            extra = {
                "approval_request": {
                    "action": action,
                    "summary": f"请求执行受限动作 {action}",
                },
                "progress": progress,
            }
            return _emit(worker, options, f"等待确认动作: {action}", extra=extra)
        outcome = _perform_action(action, cwd)
        return _emit(
            worker,
            options,
            f"已按确认 {context['approval_id']} 执行动作 {action}：{outcome}",
        )

    if _marker(markers, "noop") is not None:
        return _emit(worker, options, f"模拟 {worker} 完成（无改动）")
    changed = _default_edit(worker, prompt, cwd)
    suffix = f"，改动文件 {changed}" if changed else ""
    return _emit(worker, options, f"模拟 {worker} 完成{suffix}")


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in {"grok", "agy", "codebuddy", "hermes"}:
        print("usage: sim_cli.py <grok|agy|codebuddy|hermes> [args...]", file=sys.stderr)
        return 2
    return run(argv[1], argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv))

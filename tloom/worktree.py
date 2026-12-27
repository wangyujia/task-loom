"""Git worktree preparation and local commit handoff. No push."""

from __future__ import annotations

import os
import subprocess
from typing import Any

from tloom.errors import CoreError
from tloom.paths import as_win, as_wsl, repo_name


def git(repo_wsl: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", repo_wsl, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise CoreError(
            f"git {' '.join(args)} 失败: {proc.stderr.strip() or proc.stdout.strip()}",
            code="worktree-conflict",
        )
    return proc


def resolve_commit(repo: str, ref: str) -> str:
    repo_wsl = as_wsl(repo)
    proc = git(repo_wsl, "rev-parse", ref)
    return proc.stdout.strip()


def is_ancestor(repo_wsl: str, ancestor: str, descendant: str) -> bool:
    if ancestor == descendant:
        return True
    proc = git(repo_wsl, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    return proc.returncode == 0


def worktree_paths(cfg: dict[str, Any], envelope: dict[str, Any]) -> tuple[str, str, str]:
    repo = envelope["repo"]
    name = repo_name(repo)
    mode = envelope.get("worktree_mode") or "per_step"
    root = cfg["worktrees_root"]
    if mode == "per_run":
        run_id = envelope.get("parent") or envelope["id"]
        leaf = f"run-{run_id}"
        branch = f"run/{run_id}"
    else:
        leaf = envelope["id"]
        branch = f"task/{envelope['id']}"
    win_wt = os.path.join(root, name, leaf)
    return as_win(win_wt), as_wsl(win_wt), branch


def prepare_worktree(cfg: dict[str, Any], envelope: dict[str, Any]) -> dict[str, str]:
    repo = envelope.get("repo")
    if not repo:
        raise CoreError("代码步骤缺少 repo", code="worktree-conflict")
    input_commit = envelope.get("input_commit")
    if not input_commit:
        raise CoreError("缺少 input_commit，停止交接", code="worktree-conflict")
    repo_wsl = as_wsl(repo)
    if not os.path.isdir(repo_wsl):
        raise CoreError(f"仓库不存在: {repo}", code="worktree-conflict")
    git(repo_wsl, "rev-parse", "--verify", input_commit)
    win_wt, wsl_wt, branch = worktree_paths(cfg, envelope)
    os.makedirs(os.path.dirname(wsl_wt), exist_ok=True)
    mode = envelope.get("worktree_mode") or "per_step"
    continued = bool(envelope.get("continued"))

    if os.path.isdir(wsl_wt):
        _make_gitdir_portable(wsl_wt)
        _assert_reusable(wsl_wt, input_commit, branch, mode, continued)
        return {
            "win": win_wt,
            "wsl": wsl_wt,
            "branch": branch,
            "head": git(wsl_wt, "rev-parse", "HEAD").stdout.strip(),
        }

    existing = git(repo_wsl, "branch", "--list", branch).stdout.strip()
    if existing:
        git(repo_wsl, "worktree", "add", wsl_wt, branch)
        _make_gitdir_portable(wsl_wt)
        _assert_reusable(wsl_wt, input_commit, branch, mode, continued)
    else:
        git(repo_wsl, "worktree", "add", "-b", branch, wsl_wt, input_commit)
        _make_gitdir_portable(wsl_wt)
    git(wsl_wt, "config", "core.filemode", "false", check=False)
    head = git(wsl_wt, "rev-parse", "HEAD").stdout.strip()
    if not is_ancestor(wsl_wt, input_commit, head):
        raise CoreError("工作树提交不是输入提交的后代，停止交接", code="worktree-conflict")
    return {"win": win_wt, "wsl": wsl_wt, "branch": branch, "head": head}


def _make_gitdir_portable(wsl_wt: str) -> None:
    """Use a relative gitdir in the worktree .git file so Windows git also resolves it.

    `git worktree add` from WSL on /mnt/c writes an absolute /mnt/c gitdir path;
    Windows executables (CLIs and git) cannot resolve that path. Relative paths
    work from both WSL and Windows because the worktree and repo share a drive.
    """
    pointer = os.path.join(wsl_wt, ".git")
    if not os.path.isfile(pointer):
        return
    try:
        with open(pointer, encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return
    if not raw.startswith("gitdir:"):
        return
    target = raw[len("gitdir:") :].strip()
    if not target or not os.path.isabs(target):
        return
    relative = os.path.relpath(target, wsl_wt).replace(os.sep, "/")
    with open(pointer, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"gitdir: {relative}\n")


def _assert_reusable(
    wsl_wt: str,
    input_commit: str,
    branch: str,
    mode: str,
    continued: bool,
) -> None:
    head = git(wsl_wt, "rev-parse", "HEAD").stdout.strip()
    dirty = git(wsl_wt, "status", "--porcelain").stdout.strip()
    current_branch = git(wsl_wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if current_branch not in {branch, "HEAD"}:
        raise CoreError("工作树分支与任务不符", code="worktree-conflict")
    if mode == "per_run" and dirty:
        raise CoreError("共用工作树仍有未交接改动", code="worktree-conflict")
    if not is_ancestor(wsl_wt, input_commit, head):
        raise CoreError("工作树提交不是输入提交的后代，停止交接", code="worktree-conflict")
    if head != input_commit and not continued:
        raise CoreError("工作树 HEAD 与上游提交不一致，停止交接", code="worktree-conflict")


def assert_output_commit(wsl_wt: str, input_commit: str, output_commit: str) -> None:
    if not output_commit:
        raise CoreError("缺少 output_commit，停止交接", code="worktree-conflict")
    if not is_ancestor(wsl_wt, input_commit, output_commit):
        raise CoreError("output_commit 不是输入提交的后代，停止交接", code="worktree-conflict")
    head = git(wsl_wt, "rev-parse", "HEAD").stdout.strip()
    if head != output_commit:
        raise CoreError("工作树 HEAD 与 output_commit 不一致，停止交接", code="worktree-conflict")
    if has_uncommitted(wsl_wt):
        raise CoreError("仍有未交接改动，停止交接", code="worktree-conflict")


def commit_if_needed(wsl_wt: str, message: str) -> str:
    dirty = git(wsl_wt, "status", "--porcelain").stdout.strip()
    if dirty:
        git(wsl_wt, "add", "-A")
        git(
            wsl_wt,
            "-c",
            "user.name=tloom",
            "-c",
            "user.email=tloom@local",
            "commit",
            "-m",
            message,
        )
    return git(wsl_wt, "rev-parse", "HEAD").stdout.strip()


def collect_diff(wsl_wt: str, input_commit: str) -> str:
    proc = git(wsl_wt, "diff", input_commit, check=False)
    return proc.stdout


def has_uncommitted(wsl_wt: str) -> bool:
    return bool(git(wsl_wt, "status", "--porcelain").stdout.strip())

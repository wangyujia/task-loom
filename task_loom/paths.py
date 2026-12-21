"""Windows / WSL path conversion. Envelope stores Windows paths."""

from __future__ import annotations

import os
import re
import subprocess


_WIN_DRIVE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_WSL_DRIVE = re.compile(r"^/mnt/([A-Za-z])/(.*)$")


def is_windows_path(path: str) -> bool:
    return bool(_WIN_DRIVE.match(path.replace("/", "\\"))) or path.startswith("\\\\")


def win_to_wsl(path: str) -> str:
    if not path:
        return path
    normalized = path.replace("/", "\\")
    match = _WIN_DRIVE.match(normalized)
    if not match:
        return path.replace("\\", "/")
    drive, rest = match.group(1).lower(), match.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def wsl_to_win(path: str) -> str:
    if not path:
        return path
    match = _WSL_DRIVE.match(path.replace("\\", "/"))
    if not match:
        return path
    drive, rest = match.group(1).upper(), match.group(2).replace("/", "\\")
    return f"{drive}:\\{rest}"


def as_wsl(path: str) -> str:
    if is_windows_path(path):
        return win_to_wsl(path)
    return path


def as_win(path: str) -> str:
    converted = wsl_to_win(path)
    if converted != path:
        return converted
    if is_windows_path(path):
        return path.replace("/", "\\")
    return path


def as_win_accessible(path: str) -> str:
    converted = as_win(path)
    if is_windows_path(converted) or converted.startswith("\\\\"):
        return converted
    proc = subprocess.run(["wslpath", "-w", path], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return converted


def repo_name(repo: str) -> str:
    cleaned = repo.replace("\\", "/").rstrip("/")
    return os.path.basename(cleaned) or "repo"


def is_forbidden_db_path(path: str) -> bool:
    resolved = os.path.realpath(path)
    return resolved == "/mnt/c" or resolved.startswith("/mnt/c/")

"""Per-attempt artifact paths and file helpers. The core owns the index."""

from __future__ import annotations

import json
import os
from typing import Any


ATTEMPT_FILES = ("prompt.md", "log.txt", "summary.md", "diff.patch", "meta.json")


def run_key(task: dict[str, Any] | Any) -> str:
    parent = task["parent"] if not isinstance(task, dict) else task.get("parent")
    return parent or "single"


def attempt_dir(cfg: dict[str, Any], task: dict[str, Any] | Any, attempt: int) -> str:
    root = cfg.get("artifacts_dir") or os.path.expanduser("~/.tloom/artifacts")
    task_id = task["id"] if not isinstance(task, dict) else task.get("id")
    return os.path.join(root, run_key(task), str(task_id), f"attempt-{int(attempt)}")


def attempt_paths(directory: str) -> dict[str, str]:
    return {
        "prompt": os.path.join(directory, "prompt.md"),
        "log": os.path.join(directory, "log.txt"),
        "summary": os.path.join(directory, "summary.md"),
        "diff": os.path.join(directory, "diff.patch"),
        "meta": os.path.join(directory, "meta.json"),
        "dir": directory,
    }


def write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text or "")


def write_json(path: str, payload: dict[str, Any]) -> None:
    write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def ensure_attempt_files(directory: str, fallback_log: str = "") -> dict[str, str]:
    paths = attempt_paths(directory)
    os.makedirs(directory, exist_ok=True)
    if not os.path.isfile(paths["prompt"]):
        write_text(paths["prompt"], "")
    if not os.path.isfile(paths["log"]):
        write_text(paths["log"], fallback_log)
    if not os.path.isfile(paths["summary"]):
        write_text(paths["summary"], "")
    if not os.path.isfile(paths["diff"]):
        write_text(paths["diff"], "")
    if not os.path.isfile(paths["meta"]):
        write_json(paths["meta"], {})
    return paths


def files_exist(directory: str) -> bool:
    paths = attempt_paths(directory)
    return all(os.path.isfile(paths[key]) for key in ("prompt", "log", "summary", "diff", "meta"))


def read_texts(artifacts: dict[str, Any], limit: int = 8000) -> dict[str, str]:
    texts: dict[str, str] = {}
    for key in ("prompt", "summary", "log", "diff"):
        path = artifacts.get(key)
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                texts[key] = fh.read()[-limit:]
        except OSError:
            continue
    return texts


def row_attempt(row: Any) -> dict[str, Any]:
    item = dict(row)
    raw = item.pop("artifacts_json", None)
    item["artifacts"] = json.loads(raw) if raw else {}
    return item

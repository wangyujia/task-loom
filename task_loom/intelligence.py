"""Side-effect-free proposal helper. Output is only a proposal."""

from __future__ import annotations

import json
import re
from typing import Any

from task_loom.errors import CoreError


ALLOWED_PUSH = {"forbidden", "approval-required"}


def propose_envelope(text: str, cfg: dict[str, Any]) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        raise CoreError("任务原文不能为空")
    parsed = _try_json(raw)
    if parsed is None:
        parsed = {
            "goal": raw,
            "repo": cfg.get("default_repo"),
            "base_ref": cfg.get("default_base_ref") or "HEAD",
            "worker": "grok",
            "model": "auto",
            "constraints": {
                "allow_worktree_edit": True,
                "push": "forbidden",
                "timeout_minutes": cfg.get("default_timeout_minutes", 20),
                "budget_usd": None,
            },
            "acceptance": ["按目标完成，产物可复查"],
            "depends_on": [],
            "inputs": [],
            "parent": None,
            "worktree_mode": "per_step",
        }
    return sanitize_proposal(parsed, cfg)


def sanitize_proposal(proposal: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    allowed = set(cfg.get("allowed_workers") or [])
    worker = str(proposal.get("worker") or "grok")
    if worker not in allowed:
        worker = "grok" if "grok" in allowed else next(iter(allowed))
    constraints = dict(proposal.get("constraints") or {})
    push = constraints.get("push") or "forbidden"
    if push == "allowed" or push not in ALLOWED_PUSH:
        push = "forbidden"
    timeout = constraints.get("timeout_minutes", cfg.get("default_timeout_minutes", 20))
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        timeout = int(cfg.get("default_timeout_minutes", 20))
    timeout = max(int(cfg.get("timeout_min", 1)), min(int(cfg.get("timeout_max", 180)), timeout))
    constraints.update(
        {
            "allow_worktree_edit": bool(constraints.get("allow_worktree_edit", True)),
            "push": push,
            "timeout_minutes": timeout,
            "budget_usd": constraints.get("budget_usd"),
        }
    )
    mode = proposal.get("worktree_mode") or "per_step"
    if mode not in {"per_step", "per_run"}:
        mode = "per_step"
    return {
        "goal": str(proposal.get("goal") or "").strip(),
        "repo": proposal.get("repo") or cfg.get("default_repo"),
        "base_ref": proposal.get("base_ref") or cfg.get("default_base_ref") or "HEAD",
        "worker": worker,
        "model": proposal.get("model") or "auto",
        "constraints": constraints,
        "acceptance": list(proposal.get("acceptance") or []),
        "checks": list(proposal.get("checks") or []),
        "depends_on": list(proposal.get("depends_on") or []),
        "inputs": list(proposal.get("inputs") or []),
        "parent": proposal.get("parent"),
        "worktree_mode": mode,
        "retry_policy": proposal.get("retry_policy"),
        "artifacts": proposal.get("artifacts") or {},
        "confirm_before": bool(proposal.get("confirm_before")),
        "confirm_after": bool(proposal.get("confirm_after")),
        "step_name": proposal.get("step_name"),
    }


def parse_decision(text: str) -> dict[str, str] | None:
    raw = (text or "").strip()
    match = re.search(
        r"(同意|批准|approve|拒绝|驳回|reject)\s*[:：]?\s*([A-Za-z0-9_\-]+)(?:\s+([A-Fa-f0-9]{8,}))?",
        raw,
        re.IGNORECASE,
    )
    if not match:
        return None
    verb = match.group(1).lower()
    decision = "approved" if verb in {"同意", "批准", "approve"} else "rejected"
    parsed = {"decision": decision, "approval_id": match.group(2)}
    if match.group(3):
        parsed["content_version"] = match.group(3)
    return parsed


def _try_json(text: str) -> dict[str, Any] | None:
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None

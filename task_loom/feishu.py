"""Optional Feishu connector. Direct receive does not depend on Hermes."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from task_loom.core import Core
from task_loom.intelligence import parse_decision, propose_envelope


class FeishuConnector:
    def __init__(self, core: Core, cfg: dict[str, Any]):
        self.core = core
        self.cfg = cfg
        self._token = None

    @property
    def enabled(self) -> bool:
        feishu = self.cfg.get("feishu") or {}
        return bool(feishu.get("enabled") and feishu.get("app_id") and feishu.get("app_secret"))

    def handle_event(self, payload: dict[str, Any], source: str = "feishu") -> dict[str, Any]:
        if payload.get("type") == "url_verification":
            token = (self.cfg.get("feishu") or {}).get("verification_token") or ""
            if self.enabled and not token:
                return {"error": "verification token missing"}
            if token and payload.get("token") != token:
                return {"error": "verification token mismatch"}
            return {"challenge": payload.get("challenge")}
        event = payload.get("event") or payload
        message = event.get("message") or {}
        message_id = (
            payload.get("message_id")
            or message.get("message_id")
            or event.get("message_id")
            or payload.get("uuid")
        )
        if not message_id:
            return {"ok": False, "error": "missing message_id"}
        sender = (
            payload.get("sender")
            or ((event.get("sender") or {}).get("sender_id") or {}).get("open_id")
            or "feishu-user"
        )
        session_id = message.get("chat_id") or payload.get("session_id") or ""
        text = payload.get("text") or _extract_text(message.get("content"))
        inserted = self.core.remember_inbound(source, str(message_id), str(session_id), str(sender), text or "")
        if not inserted:
            return {"ok": True, "deduped": True}
        try:
            decision = parse_decision(text or "")
            if decision:
                approval = self.core.get_approval(decision["approval_id"])
                decided = self.core.decide_approval(
                    decision["approval_id"],
                    {
                        "decision": decision["decision"],
                        "actor": sender,
                        "source": source,
                        "content_version": decision.get("content_version") or approval.get("content_version"),
                    },
                )
                return {"ok": True, "approval": decided}
            proposal = propose_envelope(text or "", self.cfg)
            task = self.core.submit_single(proposal)
            self.notify({"type": "task-created", "task_id": task["id"], "goal": task["goal"]})
            return {"ok": True, "task": task}
        except Exception:
            self.core.forget_inbound(source, str(message_id))
            raise

    def drain(self) -> None:
        for item in self.core.pending_notifications():
            if item["channel"] != "feishu":
                if item["channel"] == "client":
                    self.core.mark_notification(item["id"], "delivered")
                continue
            payload = json.loads(item["payload"])
            try:
                self.notify(payload)
                self.core.mark_notification(item["id"], "delivered")
            except Exception:
                if int(item.get("attempts") or 0) + 1 >= 5:
                    self.core.mark_notification(item["id"], "failed")
                else:
                    self.core.mark_notification(item["id"], "pending")

    def notify(self, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        feishu = self.cfg["feishu"]
        chat_id = feishu.get("notify_chat_id")
        if not chat_id:
            return
        token = self._tenant_token()
        text = _format_notice(payload)
        body = json.dumps(
            {"receive_id": chat_id, "msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()

    def _tenant_token(self) -> str:
        if self._token:
            return self._token
        feishu = self.cfg["feishu"]
        body = json.dumps({"app_id": feishu["app_id"], "app_secret": feishu["app_secret"]}).encode("utf-8")
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        token = data.get("tenant_access_token")
        if not token:
            raise RuntimeError("飞书 token 获取失败")
        self._token = token
        return token


def _extract_text(content: Any) -> str:
    if not content:
        return ""
    if isinstance(content, dict):
        return str(content.get("text") or "")
    try:
        parsed = json.loads(content)
        return str(parsed.get("text") or content)
    except (TypeError, json.JSONDecodeError):
        return str(content)


def _format_notice(payload: dict[str, Any]) -> str:
    if payload.get("type") == "approval":
        return (
            f"待确认 {payload.get('approval_id')} 内容 {payload.get('content_version')}: {payload.get('summary')}\n"
            f"回复：同意 {payload.get('approval_id')} {payload.get('content_version')}  或  "
            f"拒绝 {payload.get('approval_id')} {payload.get('content_version')}"
        )
    return json.dumps(payload, ensure_ascii=False)

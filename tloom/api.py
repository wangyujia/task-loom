"""Local HTTP API and static client. The client never opens SQLite."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from tloom.core import Core
from tloom.context import query_context
from tloom.errors import CoreError
from tloom.feishu import FeishuConnector
from tloom.history import read_texts
from tloom.intelligence import propose_envelope


CLIENT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "client"))


def _int_query(query: dict[str, list[str]], key: str, default: int | None = None) -> int | None:
    raw = (query.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise CoreError(f"参数 {key} 必须是整数")


def make_handler(core: Core, feishu: FeishuConnector):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                if parsed.path in {"/", "/index.html"}:
                    return self._file("index.html", "text/html; charset=utf-8")
                if parsed.path.startswith("/client/"):
                    return self._file(parsed.path[len("/client/") :], _mime(parsed.path))
                if parsed.path in {"/app.js", "/styles.css", "/i18n.js", "/icon.svg", "/favicon.svg", "/icon.png", "/icon.ico", "/favicon.ico"}:
                    name = parsed.path.lstrip("/")
                    if parsed.path in {"/favicon.svg", "/favicon.ico"}:
                        name = "icon.svg" if parsed.path == "/favicon.svg" else "icon.ico"
                    return self._file(name, _mime(name))
                if parsed.path == "/api/health":
                    return self._json({"ok": True, "service": "tloom"})
                if parsed.path == "/api/context":
                    query = parse_qs(parsed.query)
                    params = {key: values[0] for key, values in query.items()}
                    return self._json(query_context(core.db, core.cfg, params))
                if parsed.path == "/api/templates":
                    return self._json(core.list_templates())
                if parsed.path.startswith("/api/templates/"):
                    template_id = parsed.path.split("/")[3]
                    return self._json(core.get_template(template_id))
                if parsed.path == "/api/runs":
                    return self._json(core.list_runs())
                if parsed.path.startswith("/api/runs/"):
                    run = core.get_run(parsed.path.split("/")[3])
                    for task in run.get("tasks") or []:
                        task["artifact_texts"] = _read_artifacts(task.get("artifacts") or {})
                    return self._json(run)
                if parsed.path == "/api/tasks":
                    query = parse_qs(parsed.query)
                    singles = (query.get("singles") or ["1"])[0] != "0"
                    return self._json(core.list_tasks(singles_only=singles))
                if parsed.path.startswith("/api/tasks/"):
                    parts = parsed.path.split("/")
                    task_id = parts[3]
                    if len(parts) >= 6 and parts[4] == "attempts":
                        return self._json(core.get_attempt(task_id, int(parts[5])))
                    if len(parts) >= 5 and parts[4] == "attempts":
                        core.get_task(task_id)
                        return self._json(core.list_attempts(task_id))
                    task = core.get_task(task_id)
                    task["artifact_texts"] = _read_artifacts(task.get("artifacts") or {})
                    return self._json(task)
                if parsed.path == "/api/approvals":
                    query = parse_qs(parsed.query)
                    status = (query.get("status") or ["pending"])[0]
                    if status == "all":
                        status = None
                    return self._json(core.list_approvals(status))
                if parsed.path == "/api/messages":
                    query = parse_qs(parsed.query)
                    return self._json(
                        core.list_messages(
                            run_id=(query.get("run_id") or [None])[0],
                            task_id=(query.get("task_id") or [None])[0],
                            after_id=_int_query(query, "after_id", 0) or 0,
                            limit=_int_query(query, "limit"),
                        )
                    )
                self._json({"error": "not found"}, 404)
            except CoreError as exc:
                self._json({"error": exc.message, "code": exc.code}, exc.status)
            except Exception as exc:
                self._json({"error": str(exc)}, 500)

        def do_POST(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                body = self._read_json()
                if parsed.path == "/api/templates":
                    return self._json(core.create_template(body), 201)
                if parsed.path == "/api/runs":
                    return self._json(core.create_draft(body), 201)
                if parsed.path.endswith("/start") and parsed.path.startswith("/api/runs/"):
                    run_id = parsed.path.split("/")[3]
                    return self._json(core.start_run(run_id, body))
                if parsed.path.endswith("/cancel") and parsed.path.startswith("/api/runs/"):
                    run_id = parsed.path.split("/")[3]
                    return self._json(core.cancel_run(run_id, body))
                if parsed.path == "/api/tasks":
                    text = body.get("text")
                    payload = propose_envelope(text, core.cfg) if text else body
                    return self._json(core.submit_single(payload), 201)
                if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/cancel"):
                    task_id = parsed.path.split("/")[3]
                    return self._json(core.cancel_task(task_id, body))
                if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/retry"):
                    task_id = parsed.path.split("/")[3]
                    return self._json(core.retry_task(task_id, body))
                if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/fork"):
                    task_id = parsed.path.split("/")[3]
                    return self._json(core.fork_task(task_id, body), 201)
                if parsed.path.startswith("/api/approvals/") and parsed.path.endswith("/decide"):
                    approval_id = parsed.path.split("/")[3]
                    body.setdefault("actor", "local-user")
                    body.setdefault("source", "client")
                    return self._json(core.decide_approval(approval_id, body))
                if parsed.path == "/api/messages":
                    return self._json(core.send_message(body), 201)
                if parsed.path == "/api/inbound/feishu":
                    return self._json(feishu.handle_event(body, source="feishu"))
                if parsed.path == "/api/inbound/hermes":
                    return self._json(feishu.handle_event(body, source="hermes"))
                if parsed.path == "/api/inbound/text":
                    return self._json(feishu.handle_event(body, source=body.get("source") or "local"))
                self._json({"error": "not found"}, 404)
            except CoreError as exc:
                self._json({"error": exc.message, "code": exc.code}, exc.status)
            except Exception as exc:
                self._json({"error": str(exc)}, 500)

        def do_PUT(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                body = self._read_json()
                if parsed.path.startswith("/api/runs/"):
                    return self._json(core.save_run(parsed.path.split("/")[3], body))
                if parsed.path.startswith("/api/templates/"):
                    body["template_id"] = parsed.path.split("/")[3]
                    return self._json(core.create_template(body))
                self._json({"error": "not found"}, 404)
            except CoreError as exc:
                self._json({"error": exc.message, "code": exc.code}, exc.status)
            except Exception as exc:
                self._json({"error": str(exc)}, 500)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _file(self, name: str, mime: str) -> None:
            path = _safe_join(CLIENT_DIR, name)
            if not path or not os.path.isfile(path):
                return self._json({"error": "not found"}, 404)
            with open(path, "rb") as fh:
                raw = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

    return Handler


def serve(core: Core, feishu: FeishuConnector, host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(core, feishu))
    return server


def _safe_join(root: str, name: str) -> str | None:
    root_real = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(root_real, name))
    try:
        if os.path.commonpath([root_real, candidate]) != root_real:
            return None
    except ValueError:
        return None
    return candidate


def _read_artifacts(artifacts: dict[str, Any]) -> dict[str, str]:
    return read_texts(artifacts)


def _mime(path: str) -> str:
    if path.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if path.endswith(".css"):
        return "text/css; charset=utf-8"
    if path.endswith(".html"):
        return "text/html; charset=utf-8"
    if path.endswith(".svg"):
        return "image/svg+xml"
    if path.endswith(".png"):
        return "image/png"
    if path.endswith(".ico"):
        return "image/x-icon"
    return "application/octet-stream"

"""CLI entry: python3 -m task_loom serve|claim-once|recover."""

from __future__ import annotations

import argparse
import json
import sys
import threading

from task_loom.api import serve
from task_loom.config import load_config
from task_loom.core import Core
from task_loom.db import Database
from task_loom.feishu import FeishuConnector
from task_loom.scheduler import Scheduler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="task-loom")
    parser.add_argument("command", choices=["serve", "recover", "templates"])
    parser.add_argument("--db")
    parser.add_argument("--lock")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--adapter-mode")
    args = parser.parse_args(argv)

    overrides = {}
    if args.db:
        overrides["db_path"] = args.db
    if args.lock:
        overrides["lock_path"] = args.lock
    if args.host:
        overrides["listen_host"] = args.host
    if args.port:
        overrides["listen_port"] = args.port
    if args.adapter_mode:
        overrides["adapter_mode"] = args.adapter_mode
    cfg = load_config(overrides)
    db = Database(cfg["db_path"])
    core = Core(db, cfg)

    if args.command == "templates":
        print(json.dumps(core.list_templates(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "recover":
        print(json.dumps(core.recover_leases(), ensure_ascii=False))
        return 0

    scheduler = Scheduler(core, cfg)
    try:
        scheduler.acquire_lock()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    core.recover_leases()
    feishu = FeishuConnector(core, cfg)
    scheduler.start_background()

    def drain() -> None:
        while True:
            try:
                feishu.drain()
            except Exception as exc:
                print(f"feishu drain failed: {exc}", file=sys.stderr)
            threading.Event().wait(1)

    threading.Thread(target=drain, daemon=True).start()
    httpd = serve(core, feishu, cfg["listen_host"], int(cfg["listen_port"]))
    print(
        f"task-loom listening on http://127.0.0.1:{cfg['listen_port']} db={cfg['db_path']}",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        scheduler.stop()
        httpd.server_close()
        scheduler.release_lock()
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

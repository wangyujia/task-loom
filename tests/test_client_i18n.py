from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from tloom.api import _safe_join, make_handler
from tloom.feishu import FeishuConnector
from tests.helpers import make_env


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def read(name: str) -> str:
    with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
        return fh.read()


class ClientI18nTest(unittest.TestCase):
    def setUp(self) -> None:
        raw = read("client/i18n.js")
        body = raw.split("window.TLOOM_I18N", 1)[1]
        body = body[body.index("=") + 1 :].strip()
        if body.endswith(";"):
            body = body[:-1]
        self.data = json.loads(body)

    def test_both_languages_share_the_same_keys(self) -> None:
        self.assertEqual(set(self.data.keys()), {"zh-CN", "en"})
        zh = self.data["zh-CN"]
        en = self.data["en"]
        self.assertEqual(set(zh.keys()), set(en.keys()))
        for key, value in zh.items():
            self.assertTrue(isinstance(value, str) and value.strip(), key)
            self.assertTrue(isinstance(en[key], str) and en[key].strip(), key)

    def test_every_referenced_key_exists(self) -> None:
        zh = set(self.data["zh-CN"].keys())
        app = read("client/app.js")
        html = read("client/index.html")
        referenced = set(re.findall(r'\bt\("([a-z0-9_]+)"', app))
        referenced |= set(re.findall(r'"(hint_[a-z_]+)"', app))
        referenced |= set(re.findall(r':\s*"(status_[a-z_]+)"', app))
        referenced |= set(re.findall(r'data-i18n="([a-z0-9_]+)"', html))
        referenced |= set(re.findall(r'data-i18n-placeholder="([a-z0-9_]+)"', html))
        referenced |= set(re.findall(r'data-i18n-title="([a-z0-9_]+)"', html))
        referenced |= set(re.findall(r'data-i18n="([a-z0-9_]+)"', app))
        referenced |= set(re.findall(r'data-i18n-placeholder="([a-z0-9_]+)"', app))
        referenced |= set(re.findall(r'"((?:kind|timing|action|artifact)_[a-z0-9_]+)"', app))
        referenced |= {"health_connecting", "health_ok", "health_down"}
        missing = sorted(key for key in referenced if key not in zh)
        self.assertEqual(missing, [])
        self.assertIn("/i18n.js", html)

    def test_safe_join_rejects_traversal_and_sibling_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "client")
            sibling = os.path.join(tmp, "client-secret")
            os.makedirs(root)
            os.makedirs(sibling)
            os.makedirs(os.path.join(root, "sub"))
            for path in (os.path.join(root, "app.js"), os.path.join(root, "sub", "a.js")):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("x")
            secret = os.path.join(sibling, "secret.txt")
            with open(secret, "w", encoding="utf-8") as fh:
                fh.write("secret")
            self.assertEqual(_safe_join(root, "app.js"), os.path.realpath(os.path.join(root, "app.js")))
            self.assertIsNone(_safe_join(root, "../README.md"))
            self.assertIsNone(_safe_join(root, "../client-secret/secret.txt"))
            self.assertIsNone(_safe_join(root, "../client2/x"))
            self.assertIsNone(_safe_join(root, "sub/../../client-secret/secret.txt"))

    def test_client_assets_are_served(self) -> None:
        core, cfg, _ = make_env()
        feishu = FeishuConnector(core, cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(core, feishu))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(f"{base}/i18n.js", timeout=5) as res:
                body = res.read().decode("utf-8")
                self.assertEqual(res.status, 200)
                self.assertIn("TLOOM_I18N", body)
            with urllib.request.urlopen(f"{base}/", timeout=5) as res:
                page = res.read().decode("utf-8")
                self.assertEqual(res.status, 200)
                self.assertIn('src="/i18n.js"', page)
                self.assertIn('src="/app.js"', page)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

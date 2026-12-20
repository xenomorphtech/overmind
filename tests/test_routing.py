import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from overmind.config import Config
from overmind.models import build, ModelError
from overmind.models.base import http_post
from overmind.routing import settings


class RoutesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config.load(home=Path(tmp.name))
        self.seen = []

        def listen(name):
            seen = self.seen

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    seen.append((name, self.path, self.headers))
                    self.rfile.read(int(self.headers["Content-Length"]))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

                def do_CONNECT(self):
                    seen.append((name, self.path, self.headers))
                    self.send_error(502)

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval":.02}, daemon=True).start()
            return f"http://127.0.0.1:{server.server_port}"

        self.origin, self.proxy = listen("direct"), listen("proxy")
        self.cfg.data["models"] = {
            "a":dict(backend="codex", model="a"),
            "b":dict(backend="codex", model="b"),
            "chat":dict(backend="openai_chat", model="c", provider="anthropic",
                        base_url=self.origin, api_key="dummy"),
        }
        self.a, self.b, self.chat = [build(k, m, self.cfg.home) for k,m in self.cfg["models"].items()]

    def test_live_routes_and_masking(self):
        value = self.proxy.replace("://", "://user:secret@")
        changes = {"openai":{"mode":"proxy","url":value},"anthropic":{"mode":"direct"}}
        result = settings(self.cfg, changes)
        self.assertEqual(result[0]["models"], ["a","b"])
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("user:", json.dumps(settings(self.cfg)))
        self.assertEqual((self.cfg.home/"provider-routes.json").stat().st_mode & 0o777, 0o600)
        with patch.dict(os.environ, {"http_proxy":self.proxy, "no_proxy":""}, clear=True):
            self.assertEqual(self.chat.complete("test", [], []).text, "ok")
        with patch.dict(os.environ, {"no_proxy":"*"}, clear=True):
            with http_post(self.origin, {}, {}, route=self.b.route) as resp:
                self.assertIn(b"ok", next(iter(resp)))
        self.assertEqual([row[0] for row in self.seen], ["direct", "proxy"])
        self.assertFalse(self.seen[0][2].get("Proxy-Authorization"))
        self.assertTrue(self.seen[1][2].get("Proxy-Authorization"))
        settings(self.cfg, {"anthropic":{"mode":"proxy","url":self.proxy}, "openai":{"mode":"direct"}})
        self.assertEqual(self.chat.complete("test", [], []).text, "ok")
        self.assertEqual(self.seen[-1][0], "proxy")
        self.assertEqual(self.a.route(), "direct")
        self.assertEqual(self.b.route(), "direct")

    def test_connect_failure_no_bypass(self):
        settings(self.cfg, {"openai":{"mode":"proxy","url":self.proxy}})
        with patch.dict(os.environ, {"NO_PROXY":"*"}), self.assertRaises(ModelError):
            http_post(self.origin.replace("http:", "https:"), {"Authorization":"dummy"}, {},
                      route=self.a.route, attempts=1)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(self.seen[0][:2], ("proxy",self.origin[7:]))
        self.assertIsNone(self.seen[0][2].get("Authorization"))

    def test_invalid_routes_rollback_and_fail_closed(self):
        for value in ("", "socks://foo", "https://x:99999", "http://x/path", "https://x?secret"):
            with self.assertRaises(ValueError):
                settings(self.cfg, {"openai":{"mode":"direct"},"anthropic":{"mode":"proxy","url":value}})
            self.assertEqual(self.a.route(), "system")
        (self.cfg.home / "provider-routes.json").write_text("broken")
        with self.assertRaises(ModelError):
            self.chat.complete("test", [], [])
        self.assertFalse(self.seen)

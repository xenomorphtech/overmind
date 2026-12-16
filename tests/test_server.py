"""The web API, driven over real HTTP against scripted models."""

import copy
import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from overmind.config import DEFAULTS, Config
from overmind.orchestrator import Overmind
from overmind.server import App, make_handler
from tests.test_orchestrator import ACCEPT, proved, scripted


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
class ServerTest(unittest.TestCase):
    def setUp(self):
        base = Path.home() / ".cache" / "overmind-tests"
        base.mkdir(parents=True, exist_ok=True)
        home = Path(tempfile.mkdtemp(dir=base))
        self.addCleanup(shutil.rmtree, home, True)
        data = copy.deepcopy(DEFAULTS)
        data["models"] = {"m1": {}, "m2": {}}
        data["roles"] = {r: ["m1", "m2"] for r in ("prover", "planner", "verifier")}
        cfg = Config(home, data)
        self.gate = threading.Event()

        def policy(role, view):
            self.gate.wait(10)
            return proved("PROOF TEXT") if role == "PROVER" else ACCEPT

        brains = lambda: {n: scripted(n, policy, []) for n in ("m1", "m2")}
        self.app = App(cfg, lambda: Overmind(cfg, brains(), echo=lambda line: None))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app, set()))
        self.port = self.httpd.server_address[1]
        self.httpd.RequestHandlerClass = make_handler(self.app, {f"127.0.0.1:{self.port}"})
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.addCleanup(self.gate.set)

    def call(self, path, body=None, token=True, host=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Overmind-Token"] = self.app.token
        if host:
            headers["Host"] = host
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return r.status, json.loads(raw) if r.headers["Content-Type"].startswith("application/json") else raw.decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_page_and_guards(self):
        status, page = self.call("/", token=False)
        self.assertEqual(status, 200)
        self.assertIn(self.app.token, page)
        self.assertEqual(self.call("/api/runs", token=False)[0], 403)
        self.assertEqual(self.call("/api/runs", host="evil.example")[0], 403)
        self.assertEqual(self.call("/api/runs/nope")[0], 404)
        self.assertEqual(self.call("/api/runs", {"statement": " "})[0], 400)

    def test_create_start_steer_and_watch_a_run(self):
        status, out = self.call("/api/runs", {"statement": "ROOT CLAIM", "difficulty": 3})
        self.assertEqual(status, 200)
        rid = out["run"]
        snap = self.call(f"/api/runs/{rid}")[1]
        root = snap["root"]
        self.assertEqual((snap["run"]["status"], snap["run"]["driving"], len(snap["goals"])), ("new", False, 1))

        self.assertEqual(self.call(f"/api/runs/{rid}/command", {"op": "hint", "goal": root, "text": "use induction"})[0], 200)
        self.assertEqual(self.call(f"/api/runs/{rid}/command", {"op": "hint", "goal": "nope", "text": "x"})[0], 400)
        self.assertEqual(self.call(f"/api/runs/{rid}/command", {"op": "explode"})[0], 400)

        self.assertEqual(self.call(f"/api/runs/{rid}/start", {})[0], 200)
        for _ in range(200):  # the prover is held at the gate: the tree shows it working
            snap = self.call(f"/api/runs/{rid}")[1]
            if snap["running"]:
                break
            time.sleep(0.02)
        self.assertTrue(snap["run"]["driving"])
        self.assertEqual(snap["running"][0]["node"], root)
        self.assertEqual(self.call(f"/api/runs/{rid}/start", {})[0], 409)

        self.gate.set()
        for _ in range(300):
            snap = self.call(f"/api/runs/{rid}")[1]
            if snap["run"]["status"] == "proved" and not snap["run"]["driving"]:
                break
            time.sleep(0.02)
        goal = snap["goals"][0]
        self.assertEqual((goal["status"], goal["trust"], goal["notes"][0]["kind"]), ("proved", "reviewed", "hint"))
        self.assertTrue(any("PROVED" in e["msg"] for e in snap["events"]))
        last = snap["events"][-1]["seq"]
        self.assertEqual(self.call(f"/api/runs/{rid}?after={last}")[1]["events"], [])

        attempts = self.call(f"/api/runs/{rid}/attempts?node={root}")[1]
        self.assertEqual([a["kind"] for a in attempts], ["prove", "verify", "verify"])
        detail = self.call(f"/api/attempts/{attempts[0]['id']}")[1]
        self.assertIn("proof.md", detail["left"])
        self.assertIn("notes/learned.md", detail["given"])  # the hint reached the prover's workspace
        self.assertTrue(any(t["kind"] == "assistant" for t in detail["transcript"]))
        text = self.call(f"/api/attempts/{attempts[0]['id']}/file?path=proof.md")[1]["text"]
        self.assertEqual(text, "PROOF TEXT")
        self.assertIn("PROOF TEXT", self.call(f"/api/runs/{rid}/report")[1]["markdown"])


if __name__ == "__main__":
    unittest.main()

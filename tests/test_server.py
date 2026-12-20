"""The web API, driven over real HTTP against scripted models."""

import copy
import json
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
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
        data["search"]["orchestrate_first"] = False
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

    def test_frontier(self):
        body = dict(op="propose", title="Accuracy", scope="Dataset A", objective="maximize")
        self.assertEqual(self.call("/api/frontiers", body, token=False)[0], 403)
        status, board = self.call("/api/frontiers", body)
        self.assertEqual(status, 200)
        self.assertEqual(self.call("/api/work")[1]["frontiers"], [board])
        self.assertEqual(self.call("/api/frontiers/F001")[1]["scope"], "Dataset A")
        self.assertEqual(self.call("/api/frontiers", dict(body,actor="bot"))[0], 400)
        self.assertEqual(self.call("/api/frontiers", dict(op="compare",key="F1",value="NaN"))[0], 400)

    def test_page_and_guards(self):
        status, page = self.call("/", token=False)
        self.assertEqual(status, 200)
        self.assertIn(self.app.token, page)
        self.assertEqual(self.call("/api/runs", token=False)[0], 403)
        self.assertEqual(self.call("/api/runs", host="evil.example")[0], 403)
        self.assertEqual(self.call("/api/runs/nope")[0], 404)
        self.assertEqual(self.call("/api/runs", {"statement": " "})[0], 400)

    def test_provider_settings(self):
        route = "/api/settings/providers"
        self.app.cfg.data["models"] = {"codex": {"backend":"codex", "model":"example"}}
        self.assertEqual(self.call(route, token=False)[0], 403)
        self.assertEqual(self.call(route, {"updates":{}}, token=False)[0], 403)
        self.assertEqual(self.call(route)[1][0]["mode"], "system")
        self.assertEqual(self.call(route, {"updates":{"openai":{"mode":"direct"}}})[1][0]["mode"], "direct")
        self.assertEqual(self.call(route, {"updates":{"unknown":{"mode":"direct"}}})[0], 400)
        self.assertEqual(self.call(route)[1][0]["mode"], "direct")

    def test_slot_api(self):
        reserve, register = "/api/research/reserve", "/api/research/register"
        self.assertEqual(self.call(reserve, {}, token=False)[0], 403)
        self.assertEqual(self.call(reserve, {"namespace":"bad/"})[0], 400)
        status, slot = self.call(reserve, {"namespace":"X", "start_at":9})
        self.assertEqual(status, 200)
        self.assertEqual(slot["key"], "X9")
        self.assertNotIn(slot["token"], str(self.call("/api/research")))
        body = dict(receipt=slot, summary="Example", description="D", theorem="T", lean="L")
        self.assertEqual(self.call(register, {**body, "receipt":dict(slot, token="wrong")})[0], 400)
        self.assertEqual(self.call(register, body)[1]["status"], "unreviewed")
        self.assertEqual(self.call("/api/research?kind=slot")[1]["items"], [])

    def test_source_api(self):
        _, slot = self.call("/api/research/reserve", {})
        files = {"main.c": "int main(void) {}", "run.py": "print(42)"}
        status, row = self.call("/api/research/register", dict(receipt=slot, summary="Example",
                                                               description="D", files=files))
        self.assertEqual(status, 200)
        for name, digest in row["files"].items():
            self.assertEqual(self.call("/api/research/" + digest)[1]["text"], files[name])

    def test_catalog(self):
        registry = self.app.om.research
        receipt = registry.register("demo", "T1", "Example", "Details", "Theorem", "lean-source-text")
        self.assertEqual(self.call("/api/research", token=False)[0], 403)
        status, result = self.call("/api/research?kind=breakthrough&q=source-text")
        self.assertEqual(status, 200)
        self.assertFalse(result["more"])
        self.assertEqual(result["items"][0]["files"], receipt["files"])
        url = "/api/research/" + receipt["files"]["T1.lean"]
        self.assertEqual(self.call(url + "?run=demo")[1]["text"], "lean-source-text")
        self.assertEqual(self.call(url + "?run=other")[0], 400)
        self.assertEqual(self.call(url, token=False)[0], 403)

    def test_neon_review(self):
        rid = self.call("/api/runs", {"statement": "Review this claim"})[1]["run"]
        path = f"/api/runs/{rid}/neon"
        self.assertEqual(self.call(path, {}, token=False)[0], 403)
        self.assertEqual(self.call(path, {"effort": "unknown"})[0], 400)
        self.assertEqual(self.call(path)[1]["state"], "idle")
        with patch("overmind.neon.review", return_value="Found a gap") as review:
            self.assertEqual(self.call(path, {"effort": "high"})[1]["state"], "running")
            for _ in range(100):
                result = self.call(path)[1]
                if result["state"] != "running":
                    break
                time.sleep(.01)
            self.assertEqual(result, {"state": "done", "effort": "high", "text": "Found a gap"})
            review.assert_called_once_with(self.app.report(rid), "high")

    @patch("overmind.orchestrator.Overmind.neon_available", return_value=True)
    def test_neon_planner(self, available):
        model = self.call("/api/models")[1][-1]
        self.assertTrue(model["planner_only"])
        self.assertEqual(model["name"], "neon")
        self.assertEqual(model["efforts"], ["low", "medium", "high", "xhigh"])
        body = {"statement": "Test", "team": {"subagents": [{"model": "neon"}]}}
        self.assertEqual(self.call("/api/runs", body)[0], 400)
        body["team"] = {"orchestrator": {"model": "neon", "effort": "bad"}}
        self.assertEqual(self.call("/api/runs", body)[0], 400)
        body["team"]["orchestrator"].pop("effort")
        rid = self.call("/api/runs", body)[1]["run"]
        goal = self.call(f"/api/runs/{rid}")[1]["goals"][0]
        self.assertEqual(goal["efforts"]["planner"], {"neon": "medium"})

    @patch("overmind.orchestrator.Overmind.neon_available", return_value=False)
    def test_create_start_steer_and_watch_a_run(self, available):
        models = self.call("/api/models")[1]
        self.assertEqual([(m["name"], m["efforts"]) for m in models], [("m1", ["low", "high"]), ("m2", ["low", "high"])])
        bad = {"statement": "X", "team": {"orchestrator": {"model": "m1", "effort": "absurd"}}}
        self.assertEqual(self.call("/api/runs", bad)[0], 400)
        team = {"orchestrator": {"model": "m2", "effort": "high"}, "subagents": [{"model": "m1", "effort": None}, {"model": "m2", "effort": "low"}]}
        status, out = self.call("/api/runs", {"statement": "ROOT CLAIM", "difficulty": 3, "team": team})
        self.assertEqual(status, 200)
        goal = self.call(f"/api/runs/{out['run']}")[1]["goals"][0]
        self.assertEqual(goal["models"], {"planner": ["m2"], "prover": ["m1", "m2"], "verifier": ["m1", "m2"], "explorer": ["m1", "m2"]})
        self.assertEqual(goal["efforts"], {"planner": {"m2": "high"}, "worker": {"m2": "low"}})
        self.assertEqual(self.call(f"/api/runs/{out['run']}/command", {"op": "set", "goal": goal["id"], "team": {}})[0], 200)
        self.assertEqual(self.call(f"/api/runs/{out['run']}")[1]["goals"][0]["models"], {})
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
        for _ in range(200):  # live telemetry: the worker is inside a model turn
            task = self.call(f"/api/runs/{rid}")[1]["running"][0]
            if task["live"].get("phase") == "model":
                break
            time.sleep(0.02)
        self.assertEqual((task["live"]["phase"], task["live"]["step"]), ("model", 2))
        self.assertNotIn("recent", task["live"])
        live = self.call(f"/api/attempts/{task['id']}")[1]
        self.assertEqual(live["status"], "running")
        self.assertEqual([t["kind"] for t in live["transcript"]], ["assistant", "tool"])  # turn 1 and its tool result
        self.assertEqual(live["live"]["turns"][0]["tools"][0]["name"], "shell")
        self.assertEqual(self.call(f"/api/runs/{rid}/start", {})[0], 409)
        self.assertEqual(self.call(f"/api/runs/{rid}/delete", {})[0], 409)  # not while it is being worked on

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

        self.assertEqual(self.app.om.db.kv(f"live:{rid}").items(), [])  # telemetry is removed when tasks end
        attempts = self.call(f"/api/runs/{rid}/attempts?node={root}")[1]
        self.assertEqual([a["kind"] for a in attempts], ["prove", "verify", "verify"])
        detail = self.call(f"/api/attempts/{attempts[0]['id']}")[1]
        self.assertIn("proof.md", detail["left"])
        self.assertIn("notes/learned.md", detail["given"])  # the hint reached the prover's workspace
        self.assertTrue(any(t["kind"] == "assistant" for t in detail["transcript"]))
        text = self.call(f"/api/attempts/{attempts[0]['id']}/file?path=proof.md")[1]["text"]
        self.assertEqual(text, "PROOF TEXT")
        self.assertIn("PROOF TEXT", self.call(f"/api/runs/{rid}/report")[1]["markdown"])

        other = [self.call("/api/runs", {"statement": "KEEP ME"})[1]["run"]]
        self.assertEqual(self.call(f"/api/runs/{rid}/delete", {})[0], 200)
        self.assertEqual([r["id"] for r in self.call("/api/runs")[1]], other)
        self.assertEqual(self.call(f"/api/runs/{rid}")[0], 404)
        self.assertEqual(self.call(f"/api/runs/{rid}/delete", {})[0], 404)
        db = self.app.om.db
        for coll in ("goals", "strategies", "attempts", "commands"):
            self.assertEqual(db.coll(coll).find({"run": rid}), [])
        self.assertEqual(db.events(rid), [])
        self.assertEqual(len(db.coll("goals").find({"run": other[0]})), 1)  # other runs are untouched


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
class LoginTest(unittest.TestCase):
    def setUp(self):
        from overmind.auth import Auth, set_password

        base = Path.home() / ".cache" / "overmind-tests"
        base.mkdir(parents=True, exist_ok=True)
        home = Path(tempfile.mkdtemp(dir=base))
        self.addCleanup(shutil.rmtree, home, True)
        data = copy.deepcopy(DEFAULTS)
        cfg = Config(home, data)
        cfg.validate()
        set_password(home, "correct horse battery")
        self.assertEqual((home / "ui_auth.json").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("correct horse", (home / "ui_auth.json").read_text())
        app = App(cfg, lambda: Overmind(cfg, {}, echo=lambda line: None))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app, set()))
        self.port = self.httpd.server_address[1]
        self.httpd.RequestHandlerClass = make_handler(app, {f"127.0.0.1:{self.port}"}, Auth(home), behind_proxy=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.token = app.token

    def http(self, method, path, form=None, cookie=None, client="9.9.9.9"):
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", self.port)
        headers = {"X-Forwarded-For": client, "X-Overmind-Token": self.token}
        if cookie:
            headers["Cookie"] = cookie
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body, headers)
        r = c.getresponse()
        out = (r.status, r.getheader("Location"), r.getheader("Set-Cookie"), r.read().decode())
        c.close()
        return out

    def test_everything_is_behind_the_login(self):
        self.assertEqual(self.http("GET", "/")[:2], (303, "/login"))
        self.assertEqual(self.http("GET", "/api/runs")[0], 401)
        self.assertEqual(self.http("POST", "/api/runs", {"x": 1})[0], 401)
        status, _, _, page = self.http("GET", "/login")
        self.assertEqual(status, 200)
        self.assertNotIn(self.token, page)  # the API token is only handed to signed-in pages
        self.assertEqual(self.http("GET", "/", cookie="overmind_session=9999999999.forged")[0], 303)

    def test_login_sets_a_hardened_cookie_and_logout_clears_it(self):
        status, _, _, page = self.http("POST", "/login", {"password": "wrong"})
        self.assertEqual(status, 401)
        self.assertIn("Wrong password", page)
        status, where, cookie, _ = self.http("POST", "/login", {"password": "correct horse battery"})
        self.assertEqual((status, where), (303, "/"))
        for flag in ("HttpOnly", "SameSite=Strict", "Secure", "Path=/"):
            self.assertIn(flag, cookie)
        session = cookie.split(";")[0]
        status, _, _, page = self.http("GET", "/", cookie=session)
        self.assertEqual(status, 200)
        self.assertIn(self.token, page)
        self.assertEqual(self.http("GET", "/api/runs", cookie=session)[0], 200)
        expiry, sig = session.split("=")[1].split(".")
        tampered = f"overmind_session={int(expiry) + 86400}.{sig}"  # extend the expiry, keep the signature
        self.assertEqual(self.http("GET", "/api/runs", cookie=tampered)[0], 401)
        self.assertIn("Max-Age=0", self.http("POST", "/logout", {}, cookie=session)[2])

    def test_repeated_failures_lock_out_that_client_only(self):
        for _ in range(5):
            self.assertEqual(self.http("POST", "/login", {"password": "guess"}, client="6.6.6.6")[0], 401)
        self.assertEqual(self.http("POST", "/login", {"password": "correct horse battery"}, client="6.6.6.6")[0], 429)
        self.assertEqual(self.http("POST", "/login", {"password": "correct horse battery"}, client="7.7.7.7")[0], 303)


if __name__ == "__main__":
    unittest.main()

"""Web UI: watch a run's goal tree work and steer it.

    overmind serve            ->  http://127.0.0.1:8377

A small JSON API over the same database the CLI uses, plus one static page.
The server never mutates a goal tree itself while a driver is running: every
change goes through Overmind.command(), which the driver applies on its own
thread.  Runs started from the UI are driven by threads of this process; runs
driven by a CLI process elsewhere are shown and steered just the same.

Because the UI can start model work, every API call must carry a per-process
token (embedded in the page) and a local Host header.
"""

from __future__ import annotations

import html
import json
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .auth import COOKIE, LOGIN_PAGE, SESSION_SECONDS, Auth
from .config import Config
from .orchestrator import Overmind
from . import neon
from .report import report
from .tree import PROVED, Tree

PAGE = Path(__file__).with_name("ui.html")
CLIP = 20000  # characters of any one tool result sent to the browser


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class App:
    def __init__(self, cfg: Config, factory=None):
        """`factory()` builds an Overmind; each driver thread gets its own (own DB connection)."""
        self.cfg = cfg
        self.factory = factory or (lambda: Overmind(cfg, echo=lambda line: None))
        self.om = self.factory()
        self.reviews = {}
        self.review_lock = threading.Lock()
        self.token = secrets.token_urlsafe(24)
        self.drivers: dict[str, threading.Thread] = {}

    # ---------------------------------------------------------------- reads
    def driving(self, rid: str) -> bool:
        lock = self.om.lock(rid)
        if lock:
            lock.close()
        return lock is None

    def runs(self) -> list[dict]:
        out = self.om.runs.find(order="-created")
        for r in out:
            r["driving"] = self.driving(r["id"])
        return out

    def snapshot(self, rid: str, after: int) -> dict:
        om = self.om
        run = om.runs.get(rid)
        if not run:
            raise ApiError(404, f"no such run: {rid}")
        driving = self.driving(rid)
        running = om.attempts.find({"run": rid, "status": "running"}, order="started") if driving else []
        live = om.db.kv(f"live:{rid}")
        for a in running:
            state = live.get(a["id"]) or {}
            a["live"] = {k: v for k, v in state.items() if k != "recent"}  # the transcript is fetched on demand
            rows = om.db.execute(
                "SELECT body FROM events WHERE run=? AND kind='step' AND json_extract(body,'$.job')=? "
                "ORDER BY seq DESC LIMIT 1", (rid, a["id"]))
            a["last_step"] = json.loads(rows[0][0])["msg"].split(":", 1)[-1].strip() if rows else ""
        tree = Tree(om.db, rid, om.cfg.search, readonly=True)
        active = {a["id"] for a in running}
        pending = [a for a in live.get("queued", []) if a["id"] not in active] if driving else []
        busy = {a["node"] for a in running + pending}
        tree.evaluate(busy)
        for action in tree.select(len(tree.goals) + len(tree.strats), busy):
            try:
                assignments = om.assignments(tree, action)
            except RuntimeError:  # a saved team may be unavailable on this host
                assignments = [("unavailable", None)]
            for model, ref in assignments:
                pending.append({"node": action.node, "goal": action.goal, "kind": action.kind,
                                "model": model, "ref": ref})
        for a in running + pending:
            goal = tree.goals[a["goal"]]
            if a["kind"] == "glue":
                a["title"] = tree.strats[a["node"]]["title"]
            else:
                a["title"] = next((x["question"] for x in goal.get("explorations", [])
                                   if x["id"] == a.get("ref")), goal["statement"])[:300]
        run["requirement"] = tree.requirement
        run["parallelism"] = tree.capacity
        goals = []
        for g in tree.goals.values():
            g = dict(g)
            g["pn"] = tree.pn.get(g["id"])
            g["trust"] = tree.trust(g["id"]) if g["status"] == PROVED else None
            g["can_direct"], g["can_expand"] = tree.can_direct(g), tree.can_expand(g)
            if g["candidate"]:
                g["candidate"] = {k: g["candidate"].get(k) for k in ("kind", "author", "text", "referees", "attempt")}
            goals.append(g)
        if after:
            rows = om.db.execute("SELECT seq, ts, kind, body FROM events WHERE run=? AND seq>? ORDER BY seq", (rid, after))
        else:
            rows = om.db.execute("SELECT seq, ts, kind, body FROM events WHERE run=? ORDER BY seq DESC LIMIT 400", (rid,))[::-1]
        events = [{"seq": s, "ts": t, "kind": k, "msg": json.loads(b).get("msg", k)} for s, t, k, b in rows]
        run["driving"] = driving
        return {"now": time.time(), "run": run, "root": tree.root["id"], "goals": goals, "strategies": list(tree.strats.values()),
                "running": running, "pending": pending, "events": events, "models": self.models(), "limits": om.cfg.search,
                "roles": om.cfg["roles"]}

    def models(self) -> list[dict]:
        """Configured models, with the thinking-effort levels each accepts (if any)."""
        cfg = self.om.cfg["models"]
        models = [{"name": n, "model": cfg.get(n, {}).get("model", n), "efforts": list(b.efforts),
                 "default_effort": b.default_effort} for n, b in self.om.brains.items()]
        if self.om.neon_available():
            models.append({"name": "neon", "model": "Gemini 4 Neon", "efforts": list(neon.EFFORTS),
                           "default_effort": "medium", "planner_only": True})
        return models

    def attempts(self, rid: str, node: str) -> list[dict]:
        tree = Tree(self.om.db, rid, self.om.cfg.search, readonly=True)
        nodes = [node] + (tree.goals[node]["strategies"] if node in tree.goals else [])
        out = []
        for n in nodes:
            out += self.om.attempts.find({"run": rid, "node": n})
        keep = ("id", "kind", "node", "model", "effort", "status", "started", "steps", "seconds", "usage", "error")
        brief = lambda a: {**{k: a.get(k) for k in keep}, "summary": brief_attempt(a)}
        return sorted((brief(a) for a in out), key=lambda a: a["started"])

    def attempt(self, aid: str) -> dict:
        a = self.om.attempts.get(aid)
        if not a:
            raise ApiError(404, f"no such attempt: {aid}")
        out = {k: a.get(k) for k in ("id", "kind", "node", "model", "effort", "status", "started", "steps", "seconds",
                                     "usage", "error", "result", "lean_ok", "lean_log")}
        out["transcript"] = []
        out["live"] = None
        if a["status"] == "running":
            out["live"] = self.om.db.kv(f"live:{a['run']}").get(aid)
            out["transcript"] = (out["live"] or {}).get("recent", [])
            out["now"] = time.time()
        if a.get("transcript"):
            for e in self.om.cas.get_json(a["transcript"]):
                if e["kind"] == "system":
                    continue
                for key in ("text", "output"):
                    if isinstance(e.get(key), str) and len(e[key]) > CLIP:
                        e[key] = e[key][:CLIP] + f"\n… [{len(e[key]) - CLIP} more characters]"
                out["transcript"].append(e)
        for label, key in (("given", "workspace"), ("left", "out_tree")):
            out[label] = [p for p, *_ in self.om.vfs.walk(a[key])] if a.get(key) else []
        return out

    def attempt_file(self, aid: str, path: str, which: str) -> str:
        a = self.om.attempts.get(aid)
        tree = a and a.get("workspace" if which == "given" else "out_tree")
        text = self.om.vfs.read_text(tree, path) if tree else None
        if text is None:
            raise ApiError(404, "no such file")
        return text[: CLIP * 10]

    def report(self, rid: str) -> str:
        tree = Tree(self.om.db, rid, self.om.cfg.search, readonly=True)
        tree.evaluate()
        return report(tree)

    # ---------------------------------------------------------------- writes
    def review(self, rid: str, body: dict | None = None) -> dict:
        with self.review_lock:
            if not self.om.runs.get(rid):
                raise ApiError(404, "Run not found")
            if body is None:
                return self.reviews.get(rid, {"state": "idle"})
            effort = body.get("effort", "medium")
            if effort not in neon.EFFORTS:
                raise ApiError(400, "Invalid Neon effort")
            if any(r["state"] == "running" for r in self.reviews.values()):
                raise ApiError(409, "A Neon review is already running. Try again when it finishes.")
            document = self.report(rid)
            pending = {"state": "running", "effort": effort}

            def work():
                try:
                    result = {"state": "done", "text": neon.review(document, effort)}
                except Exception as exc:
                    result = {"state": "failed", "text": str(exc) if isinstance(exc, RuntimeError)
                              else "Review failed. Check agy installation and login, then retry."}
                with self.review_lock:
                    if self.reviews.get(rid) is pending:
                        self.reviews[rid] = {**result, "effort": effort}

            self.reviews[rid] = pending
            threading.Thread(target=work, daemon=True).start()
            return pending

    def new_run(self, body: dict) -> dict:
        statement = str(body.get("statement", "")).strip()
        if not statement:
            raise ApiError(400, "a statement is required")
        rid = self.om.new_run(statement, str(body.get("context", "")), (body.get("formal") or "").strip() or None,
                              None, int(body.get("difficulty") or 6), bool(body.get("plan_first")), body.get("team"),
                              requirement=body.get("requirement", "exact"), parallelism=body.get("parallelism"),
                              evidence=body.get("evidence", ""))
        return {"run": rid}

    def delete(self, rid: str) -> dict:
        try:
            self.om.delete_run(rid)
        except KeyError as e:
            raise ApiError(404, str(e)) from None
        except RuntimeError as e:
            raise ApiError(409, str(e)) from None
        self.drivers.pop(rid, None)
        with self.review_lock:
            self.reviews.pop(rid, None)
        return {"deleted": rid}

    def start(self, rid: str, body: dict) -> dict:
        if not self.om.runs.get(rid):
            raise ApiError(404, f"no such run: {rid}")
        if self.driving(rid):
            raise ApiError(409, "this run is already being worked on")
        max_jobs = int(body.get("max_jobs") or 0) or None
        max_minutes = float(body.get("max_minutes") or 0) or None

        def drive():
            om = self.factory()
            try:
                om.run(rid, max_jobs, max_minutes)
            except Exception as e:  # surfaced in the run's event log
                om.db.log(rid, "driver_error", msg=f"driver stopped: {type(e).__name__}: {e}")
                om.runs.update(rid, status="paused")

        t = threading.Thread(target=drive, name=f"driver-{rid}", daemon=True)
        self.drivers[rid] = t
        t.start()
        return {"started": True}

    def command(self, rid: str, body: dict) -> dict:
        op = body.get("op")
        if op not in ("hint", "abandon", "reopen", "set", "add_strategy", "pause", "stop"):
            raise ApiError(400, f"unknown command: {op}")
        args = {k: v for k, v in body.items() if k != "op"}
        try:
            cid = self.om.command(rid, op, **args)
        except KeyError as e:
            raise ApiError(404, str(e)) from None
        # If no driver was running the command has been applied already; report its fate.
        for _ in range(15):
            c = self.om.commands.get(cid)
            if c["status"] != "pending":
                break
            time.sleep(0.1)
        if c["status"] == "error":
            raise ApiError(400, c.get("error", "command failed"))
        return {"command": cid, "status": c["status"]}


def brief_attempt(a: dict) -> str:
    res = a.get("result")
    if not res:
        return (a.get("error") or "").splitlines()[0][:160] if a.get("error") else ""
    if "outcome" in res:
        return f"{res['outcome']}: {res.get('summary', '')}"[:300]
    if "verdict" in res:
        return f"{res['verdict']}: {res.get('summary', '')}"[:300]
    if "decision" in res:
        n = len(res.get("strategies") or []) if res["decision"] == "decompose" else len(res.get("explorations") or [])
        what = {"decompose": f"split into {n} strateg{'y' if n == 1 else 'ies'}", "explore": f"ordered {n} exploration(s)",
                "direct": "handed to one worker"}[res["decision"]]
        return f"{what}: {res.get('analysis', '')}"[:300]
    return f"findings: {res.get('summary', '')}"[:300]


def make_handler(app: App, allowed_hosts: set[str], auth: Auth | None = None, behind_proxy: bool = False):
    """`auth` turns on password login.  `behind_proxy` means a local TLS reverse
    proxy fronts this server: cookies are marked Secure and the client address
    for login throttling is taken from the proxy's X-Forwarded-For."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "overmind"

        def client(self) -> str:
            if behind_proxy and self.client_address[0] in ("127.0.0.1", "::1"):
                return self.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or "proxy"
            return self.client_address[0]

        def signed_in(self) -> bool:
            if not auth:
                return True
            morsel = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            return auth.valid(morsel.value if morsel else None)

        def redirect(self, where: str, cookie: str | None = None, max_age: int = 0):
            self.send_response(303)
            self.send_header("Location", where)
            if cookie is not None:
                self.send_header("Set-Cookie", f"{COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
                                 + ("; Secure" if behind_proxy else ""))
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def handle_auth(self, method: str, path: str) -> bool:
            """Serve /login and /logout.  Returns True if the request was handled."""
            if path == "/logout" and method == "POST":
                self.redirect("/login", "", 0)
            elif path == "/login" and method == "GET":
                if self.signed_in():
                    self.redirect("/")
                else:
                    self.send(200, LOGIN_PAGE.replace("__ERROR__", ""), "text/html")
            elif path == "/login" and method == "POST":
                raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)).decode("utf-8", "replace")
                password = parse_qs(raw).get("password", [""])[0]
                try:
                    cookie = auth.login(password, self.client())
                    error = "Wrong password."
                except PermissionError as e:
                    cookie, error = None, str(e).capitalize() + "."
                if cookie:
                    self.redirect("/", cookie, SESSION_SECONDS)
                else:
                    self.send(429 if "many" in error else 401, LOGIN_PAGE.replace("__ERROR__", html.escape(error)), "text/html")
            else:
                return False
            return True

        def log_message(self, *args):  # quiet
            pass

        def send(self, status: int, body, ctype: str = "application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(data)

        def handle_request(self, method: str):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            parts = [p for p in url.path.split("/") if p]
            try:
                if self.headers.get("Host", "") not in allowed_hosts:
                    raise ApiError(403, "unexpected Host header")
                if auth and self.handle_auth(method, url.path):
                    return
                if not self.signed_in():
                    if parts and parts[0] == "api":
                        raise ApiError(401, "not signed in")
                    return self.redirect("/login")
                if method == "GET" and not parts:
                    page = PAGE.read_text().replace("__TOKEN__", app.token).replace("__AUTH__", "1" if auth else "")
                    return self.send(200, page, "text/html")
                if not parts or parts[0] != "api":
                    raise ApiError(404, "not found")
                if not secrets.compare_digest(self.headers.get("X-Overmind-Token", ""), app.token):
                    raise ApiError(403, "missing or wrong token; reload the page")
                body = {}
                if method == "POST":
                    raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 2_000_000))
                    body = json.loads(raw or b"{}")
                    if not isinstance(body, dict):
                        raise ApiError(400, "body must be a JSON object")
                route = (method, *parts[1:])
                match route:
                    case ("GET", "runs"):
                        out = app.runs()
                    case ("GET", "capacity"):
                        out = {"workers": app.cfg.search["workers"]}
                    case ("GET", "models"):
                        out = app.models()
                    case ("GET", "runs", rid):
                        out = app.snapshot(rid, int(q.get("after", 0)))
                    case ("GET", "runs", rid, "neon"):
                        out = app.review(rid)
                    case ("POST", "runs", rid, "neon"):
                        out = app.review(rid, body)
                    case ("GET", "runs", rid, "report"):
                        out = {"markdown": app.report(rid)}
                    case ("GET", "runs", rid, "attempts"):
                        out = app.attempts(rid, q.get("node", ""))
                    case ("GET", "attempts", aid):
                        out = app.attempt(aid)
                    case ("GET", "attempts", aid, "file"):
                        out = {"text": app.attempt_file(aid, q.get("path", ""), q.get("which", "left"))}
                    case ("POST", "runs"):
                        out = app.new_run(body)
                    case ("POST", "runs", rid, "delete"):
                        out = app.delete(rid)
                    case ("POST", "runs", rid, "start"):
                        out = app.start(rid, body)
                    case ("POST", "runs", rid, "command"):
                        out = app.command(rid, body)
                    case _:
                        raise ApiError(404, "not found")
                self.send(200, out)
            except ApiError as e:
                self.send(e.status, {"error": str(e)})
            except (KeyError, ValueError, TypeError) as e:
                self.send(400, {"error": f"{type(e).__name__}: {e}"})
            except BrokenPipeError:
                pass

        def do_GET(self):
            self.handle_request("GET")

        def do_POST(self):
            self.handle_request("POST")

    return Handler


def serve(cfg: Config, host: str = "127.0.0.1", port: int = 8377, public_host: str | None = None,
          no_auth: bool = False) -> None:
    """`public_host` is the name a TLS reverse proxy serves this UI under."""
    auth = Auth(cfg.home) if Auth.configured(cfg.home) and not no_auth else None
    exposed = bool(public_host) or host not in ("127.0.0.1", "localhost")
    if exposed and not auth:
        raise RuntimeError("refusing to serve beyond localhost without a password: run `overmind passwd` first"
                           if not no_auth else "--no-auth is only allowed on localhost")
    app = App(cfg)
    allowed = {f"{h}:{port}" for h in {host, "localhost", "127.0.0.1"}}
    if public_host:
        allowed |= {public_host, f"{public_host}:443"}
    httpd = ThreadingHTTPServer((host, port), make_handler(app, allowed, auth, bool(public_host)))
    httpd.daemon_threads = True
    print(f"Overmind UI: " + (f"https://{public_host} (proxied to {host}:{port})" if public_host else f"http://{host}:{port}")
          + (" · password login on" if auth else " · no login (localhost only)"), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping (runs driven by this server stop with it and can be resumed)")
    finally:
        httpd.server_close()

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from overmind.agent import run_agent
from overmind.config import Config
from overmind.models import Mock, Reply, ToolCall
from overmind.orchestrator import Overmind
from overmind.research import Inbox
from overmind.sandbox import Jail


class ResearchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.om = Overmind(Config.load(home=self.home), brains={}, echo=lambda _: None)
        self.addCleanup(self.om.db.close)
        self.reg = self.om.research
        self.run = self.om.new_run("First claim")
        self.tree = self.om.tree(self.run)
        self.g = self.tree.root
        self.worker = Inbox(self.reg, self.run, self.g["id"], "a1")

    def test_reopen_replay_and_breakthrough(self):
        gid = self.g["id"]
        for op in ("abandon", "reopen"):
            self.om.command(self.run, op, goal=gid)
        tree = self.om.tree(self.run)
        tree.root.update(status="proved", proof=dict(via="direct", trust="reviewed", author="a",
                                                     text="full solution", referees=["b"]))
        for _ in range(2):
            self.reg.sync(tree, self.om.vfs)
        self.assertEqual([r["status"] for r in self.reg.find(self.run, kind="conjecture", after=0)],
                         ["open", "dead", "open", "proved"])
        self.assertFalse(self.reg.find(self.run, status="open"))
        row, = self.reg.find(self.run, prefix="breakthroughs/", tag="reviewed", query="SOLUTION")
        body = self.reg.read(row["sha256"])
        self.assertEqual(hashlib.sha256(body.encode()).hexdigest(), row["sha256"])
        self.assertIn("full solution", body)

    def test_experiment_export(self):
        x = dict(id="x1", question="Try small cases", kind="compute", status="pending", by="p")
        self.g["explorations"].append(x)
        self.reg.sync(self.tree, self.om.vfs)
        findings = "a" * 18000 + "Last line"
        snapshot = self.om.vfs.write(self.om.vfs.empty(), "findings.md", findings)
        x.update(status="done", attempt=self.om.attempts.insert(dict(out_tree=snapshot)), summary="Found bound")
        self.reg.sync(self.tree, self.om.vfs)
        self.assertFalse(self.reg.find(status="pending"))
        target = self.home / "export"
        out = subprocess.check_output([sys.executable, "-m", "overmind", "research", "last line",
                                       "--tag", "compute", "--export", str(target)],
                                      env={**os.environ, "OVERMIND_HOME": str(self.home)})
        row = json.loads(out)
        self.assertEqual(row["summary"], "Found bound")
        self.assertTrue((target / self.run / (row["path"] + ".md")).read_text().endswith(findings))

    def test_worker_channel(self):
        other = Inbox(self.reg, self.run, "g2", "a2")
        foreign = Inbox(self.reg, self.om.new_run("Private claim"), "g3", "a3")
        other.poll()
        digest = foreign.share("Private finding", "unrelated")
        with self.assertRaises(KeyError):
            self.worker.search(sha256=digest)
        self.assertNotIn("Private", self.worker.search())
        self.assertFalse(other.poll())
        self.assertRaises(KeyError, self.reg.read, self.om.cas.put(b"private transcript"))

        def respond(system, messages, tools):
            if len(messages) == 1:
                other.share("New bound", "details", ["geometry"])
                return Reply(tool_calls=[ToolCall("c", "share_progress",
                                                   dict(summary="A clue", description="details here"))])
            self.assertIn("New bound", messages[-1]["text"])
            self.assertNotIn("A clue", messages[-1]["text"])
            return Reply(tool_calls=[ToolCall("s", "submit", {})])

        result = run_agent(Mock("test", respond), "", "", None, {"type": "object"}, inbox=self.worker)
        self.assertIsNone(result.error)
        self.assertIn("A clue", other.poll())
        self.assertFalse(other.poll())
        self.assertFalse(self.worker.poll())
        self.assertIn("New bound", self.worker.search(tag="geometry"))

    def test_import_versions_and_access(self):
        args = (self.run, "T68", "A summary", "Contributor report", "Full theorem")
        for _ in range(2):
            first = self.reg.register(*args, "theorem alpha", tags=["spectral"])
        row, = self.reg.find(query="alpha", tag="spectral")
        self.assertEqual(row["files"], first["files"])
        self.assertEqual(row["status"], "unreviewed")
        self.assertEqual(self.g["status"], "open")
        self.reg.register(*args, "theorem beta", tags=["spectral"])
        self.assertFalse(self.reg.find(query="alpha"))
        self.assertEqual(len(self.reg.find(kind="breakthrough", after=0)), 2)
        old = first["files"]["T68.lean"]
        self.assertEqual(self.reg.read(old, self.run), "theorem alpha")
        with self.assertRaises(KeyError):
            self.reg.read(old, "foreign")
        with self.assertRaises(ValueError):
            self.reg.register(self.run, "../bad", "s", "d", "t", "l")

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
    def test_worker_registers_files(self):
        jail = Jail(self.home / "test-jail")
        self.addCleanup(jail.destroy)
        (jail.work / "doc.md").write_text("# Claim")
        (jail.work / "p.lean").write_bytes("theorem x : True := trivial\r\n".encode())
        def respond(system, messages, tools):
            if len(messages)==1:
                self.assertIn("register_theorem", [t["name"] for t in tools])
                return Reply(tool_calls=[ToolCall("r", "reserve_theory", {})])
            slot = json.loads(messages[2]["output"])
            if slot["status"] == "reserved" and not any(m.get("name") == "register_theorem" for m in messages):
                self.assertNotIn("token", slot)
                with self.assertRaises(ValueError):
                    self.reg.register(self.run, slot["key"], "s", "d", "t", "l", attempt="other")
                return Reply(tool_calls=[ToolCall("c", "register_theorem", dict(
                    key=slot["key"], summary="Claim", description="Details", theorem_path="doc.md",
                    lean_path="p.lean", tags=["example"]))])
            receipt = json.loads(next(m["output"] for m in messages if m.get("name") == "register_theorem"))
            self.assertEqual(self.reg.read(receipt["files"]["T1.lean"]), "theorem x : True := trivial\r\n")
            return Reply(tool_calls=[ToolCall("s", "submit", {})])
        run_agent(Mock("agent", respond), "", "", jail, {"type":"object"}, inbox=self.worker)
        self.assertEqual(len(self.reg.find(tag="example")), 1)

    def test_reserve_across_connections(self):
        from concurrent.futures import ThreadPoolExecutor
        from overmind.store import DocDB
        from overmind.research import Research

        self.reg.register("older", "T77", "Old result", "Details", "Proof", "Source")
        self.reg.register("older", "TA900", "Different prefix", "Details", "Proof", "Source")
        def allocate(n):
            db = DocDB(self.home / "db.sqlite")
            try:
                return Research(db, self.om.cas).reserve(f"run{n}", "t")
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=8) as pool:
            slots = list(pool.map(allocate, range(32)))
        self.assertEqual(sorted(s["number"] for s in slots), list(range(78, 110)))
        self.assertEqual(len(self.reg.find(kind="slot")), 32)
        self.assertEqual(self.reg.reserve(namespace="X")["key"], "X1")
        self.assertEqual(self.reg.reserve(start_at=200)["key"], "T200")
        self.assertEqual(self.reg.reserve()["key"], "T201")

    def test_reservation_owner_and_history(self):
        slot = self.reg.reserve()
        key = slot["key"]
        self.assertEqual(slot["run"], key)
        row, = self.reg.find(key)
        self.assertIsNone(row["sha256"])
        self.assertFalse(row["files"])
        self.assertNotIn(slot["token"], json.dumps(row))
        content = ("summary", "details", "report", "source")
        with self.assertRaises(ValueError):
            self.reg.register(key, "t01", *content)
        for run, token in [(key, None), (key, "bad"), ("other", slot["token"])]:
            with self.assertRaises(ValueError):
                self.reg.register(run, key, *content, token=token)
        with self.assertRaises(ValueError):
            self.reg.register(key, key, "a", "b", "c", "", token=slot["token"])
        self.assertEqual(self.reg.find(key)[0]["status"], "reserved")
        for _ in range(2):
            self.reg.register(key, key, *content, token=slot["token"])
        self.assertEqual([r["status"] for r in self.reg.find(key, after=0)], ["reserved", "unreviewed"])
        self.assertFalse(self.reg.find(key, kind="slot"))
        with self.assertRaises(ValueError):
            self.reg.register(key, key, *content)

    def test_slot_cli(self):
        env = {**os.environ, "OVERMIND_HOME": str(self.home)}
        def cli(*args):
            return json.loads(subprocess.check_output([sys.executable, "-m", "overmind", *args], env=env))
        path = self.home / "private.json"
        slot = cli("reserve", "EXP", "--receipt", path)
        self.assertNotIn("token", slot)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(cli("research", "--kind", "slot", "--export", self.home/"docs")["sha256"])
        doc = self.home / "test.md"
        doc.write_text("example")
        result = cli("register", "--receipt", path, "--summary", "Title", "--description", doc,
                     "--theorem", doc, "--lean", doc)
        self.assertEqual(result["path"], slot["path"])
        self.assertEqual(result["status"], "unreviewed")

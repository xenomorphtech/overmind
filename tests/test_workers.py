import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from overmind.backlog import dispatch
from overmind import operations
from overmind.config import Config
from overmind.orchestrator import Overmind
from overmind.server import App
from tests.test_orchestrator import ACCEPT, proved, scripted


class WorkersTest(unittest.TestCase):
    def setUp(self):
        base = Path.home() / ".cache" / "overmind-tests"
        base.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(temp.cleanup)
        self.cfg = Config.load(home=Path(temp.name))
        self.cfg.data["models"] = {k: {"provider":"shared"} for k in ("m1","m2")}
        self.cfg.search.update(workers=4, orchestrate_first=False)
        self.gate = threading.Event()

        def policy(role, view):
            self.gate.wait(10)
            return proved() if role == "PROVER" else ACCEPT

        def factory():
            brains = {n: scripted(n, policy, []) for n in ("m1", "m2")}
            if getattr(self, "hold_first_turn", False):
                for brain in brains.values():
                    def hold(*args, complete=brain.complete):
                        self.gate.wait(15)
                        return complete(*args)
                    brain.complete = hold
            self.cfg.data["roles"] = {k: list(brains) for k in ("planner", "prover", "verifier", "explorer")}
            return Overmind(self.cfg, brains, echo=lambda _: None)
        self.app = App(self.cfg, factory)
        self.om = self.app.om
        self.addCleanup(self.om.db.close)
        self.addCleanup(self.finish)

    def finish(self):
        self.gate.set()
        for t in self.app.drivers.values():
            t.join(15)
            self.assertFalse(t.is_alive())

    def wait_for_slots(self, count):
        for _ in range(200):
            if self.app.work()["providers"]["shared"]["active"] == count:
                return
            time.sleep(.025)
        self.fail("workers did not reach expected capacity")

    def test_100_requests(self):
        self.hold_first_turn = True
        operations.limits(self.cfg, {"compute":2,"providers":{"shared":{"inflight":4,"rpm":1000,"tpm":0}}})
        for n in range(100):
            self.om.research.graph(action="backlog", op="new", title=f"Claim {n}")
        ids = dispatch(self.app)
        try:
            self.assertEqual(len(ids), 100)
            for _ in range(300):
                snapshot = self.app.work()
                if snapshot["providers"]["shared"]["waiting"] == 96:
                    break
                time.sleep(.02)
            self.assertEqual(len(snapshot["streams"]), 100)
            self.assertEqual(snapshot["providers"]["shared"]["waiting"], 96)
            self.assertEqual(len(snapshot["workers"]), 0)
            self.assertEqual(dispatch(self.app), [])
        finally:
            for rid in ids:
                self.om.commands.insert(dict(run=rid, op="stop", args={}, status="pending", created=time.time()))

    def test_direct_runs_share_pool(self):
        operations.limits(self.cfg, {"compute":1,"providers":{"shared":{"inflight":2,"rpm":100,"tpm":0}}})
        for n in range(4):
            self.app.start(self.om.new_run(f"Claim {n}"), {})
        self.wait_for_slots(2)
        time.sleep(.25)
        self.assertEqual(len(self.om.attempts.find({"status":"running"})), 4)
        self.assertEqual(self.app.work()["providers"]["shared"]["active"], 2)
        self.finish()
        self.assertEqual(len(self.om.runs.find({"status":"proved"})), 4)

    def test_worker_exception_releases_slot_and_retries(self):
        self.gate.set()
        rid = self.om.new_run("First claim")
        original = self.om.execute
        def crash_once(job):
            self.om.execute = original
            raise RuntimeError("tool process died")
        self.om.execute = crash_once
        self.assertEqual(self.om.run(rid), "proved")
        failed, = self.om.attempts.find({"status":"failed"})
        self.assertEqual(self.om.attempts.get(failed["replacement"])["status"], "done")
        self.assertFalse(self.app.work()["workers"])

    def test_recover_interrupted_driver(self):
        item = self.om.research.graph(action="backlog", op="new", title="Restore this")
        with patch.object(self.app, "start"):
            rid, = dispatch(self.app)
            self.om.runs.update(rid, status="running")
            self.assertEqual(dispatch(self.app), [])
        with patch("overmind.backlog.time.time", return_value=time.time()+10):
            self.assertEqual(dispatch(self.app), [rid])
        self.finish()
        self.assertEqual(dispatch(self.app), [])
        saved = self.om.research.graph(action="backlog", op="show", key=item["id"])
        self.assertEqual((saved["run"], saved["recoveries"], saved["status"]), (rid, 1, "satisfied"))

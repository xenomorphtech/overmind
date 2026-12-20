import json
import sys
import tempfile
import unittest
from pathlib import Path

from overmind.replica import Remote, inventory, pack, receive, snapshot
from overmind.research import Research
from overmind.store import DocDB, ObjectStore


class ReplicaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.local = self.catalog("local")
        self.server = self.catalog("server")
        self.remote = Remote("example", "/app", "/data")
        # Use the real stdio endpoint with a disposable catalog instead of SSH.
        self.remote.cmd = [sys.executable, "-m", "overmind.replica", str(self.root/"server")]

    def catalog(self, name):
        home = self.root/name
        db = DocDB(home/"db.sqlite")
        self.addCleanup(db.close)
        return Research(db, ObjectStore(home/"objects"))

    def test_divergence_and_repeat(self):
        self.server.register("T1", "T1", "old", "one", "proof", "source")
        self.local.register("T1", "T1", "new", "two", "proof", "source")
        self.local.register("T1", "T1", "newer", "three", "proof", "source")
        self.server.record("other", "experiments/x", "experiment", "done", "result", [], "data")
        private = self.local.cas.put(b"transcript")
        result = self.remote.transfer(self.local, "sync", "T1")
        self.assertEqual(result["push"], {"revisions": 2, "objects": 2})
        self.assertEqual(result["pull"], {"revisions": 1, "objects": 1})
        self.assertFalse(self.server.cas.has(private))
        self.assertFalse(self.local.find("other"))
        self.assertEqual(self.remote.transfer(self.local, "pull")["pull"]["revisions"], 1)
        for reg in (self.local, self.server):
            self.assertEqual(reg.find("T1")[0]["summary"], "newer")
            self.assertEqual(len(reg.find("T1", after=0)), 3)
        self.assertEqual(snapshot(self.local), snapshot(self.server))
        for result in self.remote.transfer(self.local, "sync").values():
            self.assertEqual(result, {"revisions": 0, "objects": 0})

    def test_reservations_and_auto_push(self):
        existing = self.local.reserve()
        self.remote.transfer(self.local, "push")
        self.local.remote = self.remote
        self.local.register("T1", "T1", "old", "a", "b", "c", token=existing["token"])
        self.assertEqual(self.server.find("T1")[0]["status"], "unreviewed")
        other = self.catalog("other")
        other.remote = self.remote
        slot = other.reserve()
        self.assertEqual(slot["key"], "T2")
        self.assertNotIn(slot["token"], json.dumps(snapshot(self.server)))
        with self.assertRaises(ValueError):
            other.register("T2", "T2", "denied", "a", "b", "c")
        other.register("T2", "T2", "second", "one", "two", "three", token=slot["token"])
        self.assertEqual(self.server.find("T2")[0]["summary"], "second")
        self.assertEqual(self.local.reserve("run", attempt="a")["key"], "T3")
        self.local.register("run", "T3", "worker", "a", "b", "c", attempt="a")
        self.assertEqual(self.server.find("run")[0]["summary"], "worker")

    def test_collision_rolls_back_batch(self):
        self.local.record("run", "progress/y", "progress", "unreviewed", "idea", [], "proposal")
        self.local.reserve()
        self.server.reserve()
        with self.assertRaisesRegex(RuntimeError, "conflict"):
            self.remote.transfer(self.local, "push")
        self.assertFalse(self.server.find("run"))

    def test_bad_object(self):
        self.local.register("T1", "T1", "one", "a", "b", "c")
        batch = pack(self.local, snapshot(self.local), inventory(self.server, {}))
        batch["objects"][next(iter(batch["objects"]))] = "bad"
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            receive(self.server, batch)
        self.assertFalse(self.server.find())

    def test_remote_backlog(self):
        self.local.remote = self.remote
        self.local.graph(action="backlog", op="new", title="Remote task")
        claim = self.local.graph(action="backlog", op="next")
        self.assertIsNone(self.server.graph(action="backlog", op="next"))
        slot = claim["receipt"]
        self.local.register(slot["run"], slot["key"], "test", "description", token=slot["token"],
                            files={"test.py":"print(1)"})
        row, = self.server.find(slot["run"])
        self.local.graph(action="backlog", op="accept", key=claim["id"], evidence=row["sha256"])
        self.assertEqual(self.server.graph(action="show", key=claim["id"])["status"], "satisfied")

    def test_disconnected(self):
        self.local.remote = self.remote
        self.remote.cmd = [sys.executable, "-c", "raise SystemExit(1)"]
        with self.assertRaises(RuntimeError):
            self.local.reserve()
        self.assertFalse(self.local.find())
        with self.assertRaisesRegex(ValueError, "Saved .* locally"):
            self.local.register("T1", "T1", "s", "a", "b", "c")
        self.assertEqual(len(self.local.find()), 1)

import sys
import tempfile
import unittest
from pathlib import Path

from overmind.research import Research
from overmind.replica import Remote
from overmind.store import DocDB, ObjectStore


class GraphTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.reg = self.catalog(self.home)
        self.graph = self.reg.graph

    def catalog(self, home):
        db = DocDB(home / "db.sqlite")
        self.addCleanup(db.close)
        return Research(db, ObjectStore(home / "objects"))

    def test_projection(self):
        self.reg.register("old", "T76", "test", "body", "theorem", "lean")
        self.reg.record("run", "experiments/a", "experiment", "failed", "test", [], "result")
        self.assertEqual(self.graph(action="show", key="/experiments/T077/")["status"], "failed")
        self.assertEqual(self.reg.reserve()["key"], "T78")
        before = self.reg.find()
        filters = dict(technique="fourier,laplace", domain="probability", object="matrix")
        self.graph(action="tag", key="t76", filters=filters)
        self.graph(action="view", name="combined", filters=filters)
        node, = self.graph(action="search", filters={"view": "combined"})
        for path in ("techniques/fourier", "techniques/laplace", "domains/probability",
                     "objects/matrix", "views/combined"):
            self.assertEqual(node, self.graph(action="show", key=f"/{path}/T076/"))
        self.graph(action="tag", key="T76", filters={"technique":"fourier"}, remove=True)
        self.assertFalse(self.graph(action="search", filters=filters))
        self.assertEqual(self.reg.find(), before)
        self.assertEqual(len(node["links"]), 2)

    def test_worker(self):
        from overmind.research import Inbox
        worker = Inbox(self.reg, "run", "goal", "job")
        self.reg.reserve("run", attempt="job")
        self.reg.reserve("run", attempt="other")
        worker.annotate("T1", technique="analysis")
        with self.assertRaises(ValueError):
            worker.annotate("T2", technique="analysis")
        self.assertEqual(self.graph(action="show", key="T1")["techniques"], ["analysis"])

    def test_edges(self):
        self.reg.reserve()
        for topic in ("experiment:T1", "domain:math"):
            self.graph(action="subscribe", topic=topic)
        self.graph(action="tag", key="T1", filters={"domain":"math"})
        self.graph(action="new", kind="theorem", title="test")
        link = dict(action="link", key="T1", relation="uses", target="TH1", actor="bot")
        self.graph(**link)
        self.assertEqual(self.graph(action="show", key="/related/TH1/T1/")["id"], "T001")
        self.assertEqual(len(self.graph(action="notifications")), 2)
        self.assertFalse(self.graph(action="notifications"))
        self.assertTrue(self.graph(action="search", filters={"depends_on":"TH1"}))
        self.graph(**link, state="retracted")
        self.assertFalse(self.graph(action="search", filters={"depends_on":"TH1"}))
        self.assertEqual(self.graph(action="history", key="TH1")[-1]["actor"], "bot")

    def test_source_replication(self):
        remote = Remote("example", "/app", "/data")
        remote.cmd = [sys.executable, "-m", "overmind.replica", str(self.home)]
        local = self.catalog(self.home / "client")
        local.remote = remote
        slot = local.reserve()
        files = {"hello.c":"int main(void) {}\r\n", "test.py":"print('π')\n"}
        for name in ("../a", "a/b", "/tmp/file"):
            with self.assertRaises(ValueError):
                local.register("T1", "T1", "code", "body", files={name:"x"}, token=slot["token"])
        local.register("T1", "T1", "code", "body", files=files, token=slot["token"])
        local.graph(action="tag", key="T1", filters={"domain":"math"})
        node, = self.graph(action="search", filters={"domain":"math"})
        self.assertNotIn("lean-source", node["tags"])
        self.assertEqual(files, {k:self.reg.read(v) for k,v in node["files"].items()})

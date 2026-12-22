import tempfile
import unittest
from pathlib import Path

from overmind.research import Inbox, Research
from overmind.store import DocDB, ObjectStore


class FrontierTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        db = DocDB(home / "db.sqlite")
        self.addCleanup(db.close)
        self.reg = Research(db, ObjectStore(home / "objects"))
        for n in (1, 2):
            self.reg.reserve("run", attempt=str(n))
            self.reg.register("run", f"T{n}", "test", "report", attempt=str(n), files={"x.c":"int x;"})
        self.board = self.reg.graph(action="frontier", op="propose", title="Latency",
                                    scope="ms on A", objective="minimize", target="2")

    def f(self, op, key="F1", **kw):
        return self.reg.graph(action="frontier", op=op, key=key, **kw)

    def test_replay(self):
        self.reg.graph(action="subscribe", topic="frontier:F1")
        a = self.f("submit", experiment="T1", value="3")
        self.assertEqual(a, self.f("submit", experiment="T1", value="3.0"))
        self.assertEqual(self.f("compare", value="4")["result"], "first")
        self.assertEqual(self.f("compare", value="4", tier="candidate")["result"], "dominated")
        self.f("review", actor="operator", submission=a["seq"], decision="verified", reason="reproduced")
        b = self.f("submit", experiment="T2", value="2")
        v = self.f("review", actor="operator", submission=b["seq"], decision="verified", reason="reproduced")
        self.assertTrue(self.f("compare", value="2")["meets_target"])
        self.assertFalse(self.f("compare", value="2.000000000000000000001")["meets_target"])
        self.f("review", actor="operator", submission=b["seq"], decision="rejected", reason="wrong units")
        self.assertEqual(self.f("show", at=v["seq"])["leaders"]["verified"][0]["experiment"], "T002")
        self.assertEqual(self.f("list")[0]["leaders"]["verified"][0]["experiment"], "T001")
        self.assertEqual(len(self.reg.graph(action="notifications")), 5)
        self.reg.register("run","T1","changed","new",attempt="1",files={"x.c":"int y;"})
        ref = self.f("show")["leaders"]["verified"][0]["evidence"]
        self.assertEqual(self.reg.read(ref["sha256"]), "report")
        self.assertEqual(self.reg.read(ref["files"]["x.c"]), "int x;")
        self.assertEqual(len(self.reg.graph(action="show", key="F1")["links"]), 2)

    def test_independent_review(self):
        entry = self.f("submit", actor="operator", experiment="T1", value="3")

        def review(actor, decision="verified"):
            return self.f("review", actor=actor, submission=entry["seq"], decision=decision, reason="checked")

        for actor in ("operator", "1"):  # submitter and reservation owner
            with self.assertRaisesRegex(ValueError, "Independent review"):
                review(actor)
        peer = Inbox(self.reg, "run", "goal", "blue")
        peer.frontier("review", "F1", submission=entry["seq"], decision="verified", reason="checked")
        leader, = self.f("show")["leaders"]["verified"]
        self.assertEqual(leader["review"]["actor"], "blue")
        with self.assertRaisesRegex(ValueError, "Only operator"):
            review("blue", "rejected")
        review("operator", "rejected")

        entry = self.f("submit", actor="red", experiment="T2", value="2")
        with self.assertRaisesRegex(ValueError, "Independent review"):
            review("red")
        review("red", "rejected")

    def test_multi(self):
        key = self.f("propose", title="Quality", scope="A",
                     metrics={"ms":"minimize","score":"maximize"})["id"]
        for ms, score in [(1,5),(2,6),(3,4),(1,5)]:
            self.f("submit", key, experiment="T2" if ms==1 and self.f("show", key)["entries"] else "T1",
                   value=dict(ms=ms,score=score))
        self.assertEqual(len(self.f("show", key)["leaders"]["candidate"]), 3)
        for score, status in [(3,"dominated"),(5,"tie"),(6,"improvement")]:
            result = self.f("compare", key, tier="candidate", value=dict(ms=1,score=score))
            self.assertEqual(result["result"],status)
        self.assertEqual(self.f("compare",key,tier="candidate",value=dict(ms=3,score=7))["result"],"tradeoff")
        for value in [None, "2", {"ms":0}, {"ms":0,"score":"nan"}]:
            with self.assertRaises(ValueError):
                self.f("compare",key,value=value)

    def test_worker(self):
        worker = Inbox(self.reg, "run", "goal", "1")
        self.assertIn("F001",worker.poll())
        worker.frontier("show","F1")
        with self.assertRaises(ValueError):
            worker.frontier("intent","F1","T2","2",reason="test")
        worker.frontier("intent","F1","T1","2",reason="test")
        self.assertEqual(self.f("list")[0]["intents"],1)
        with self.assertRaises(ValueError):
            worker.frontier("submit","F1","T1","1",tier="verified")
        a = self.f("submit",experiment="T1",value="1",tier="speculative")
        self.assertIn("F001 updated",worker.poll())
        self.assertFalse(worker.poll())
        self.assertEqual(self.f("list")[0]["intents"],0)
        with self.assertRaises(ValueError):
            worker.frontier("review","F1",submission=a["seq"],decision="verified",reason="ok")
        with self.assertRaises(ValueError):
            self.f("review",submission=a["seq"],decision="verified",reason="ok")
        worker.frontier("limitation","F1","T1",reason="model fails on B")
        self.assertEqual(self.f("list")[0]["limitations"],1)

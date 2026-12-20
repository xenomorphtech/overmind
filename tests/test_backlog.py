import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from overmind.config import Config
from overmind.orchestrator import Overmind
from overmind.research import Inbox


class BacklogTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.cfg = Config.load(home=Path(home.name))
        self.om = Overmind(self.cfg, brains={})
        self.addCleanup(self.om.db.close)
        self.reg = self.om.research
        self.reg.reserve(attempt="a")
        self.reg.reserve()
        self.evidence = self.reg.record("review", "breakthroughs/g", "breakthrough", "proved",
                                        "result", [], "reviewed text")
        for name in ("One", "Two", "Three"):
            self.reg.graph(action="new", kind="conjecture", title=name)

    def call(self, op, **kwargs):
        return self.reg.graph(action="backlog", op=op, **kwargs)

    def test_shared_demand_and_continuation(self):
        group = self.call("new", source="T1", requires={"any_of":["C1", "C2"]}, continuation="Continue")
        self.reg.graph(action="subscribe", topic="request:" + group["id"])
        self.call("new", source="T2", requires={"all_of":["C1", "C3"]})
        leaf = self.call("list", unclaimed=True)[0]
        self.assertEqual(leaf["demand"], 2)
        self.assertEqual(leaf["blocking"], 1)
        self.assertEqual(leaf["conjecture"], "C001")
        self.reg.graph(action="tag", key="C1", status="proved")
        self.assertEqual(self.call("show", key=group["id"])["status"], "open")
        self.call("accept", key="C1", evidence=self.evidence)
        self.assertEqual(self.call("show", key=group["id"])["status"], "satisfied")
        self.assertTrue(self.reg.graph(action="notifications"))
        self.assertFalse(self.call("show", key="C2")["eligible"])
        for _ in range(2):
            self.assertCountEqual([i["title"] for i in self.call("list", unclaimed=True)], ["Continue", "Three"])

    def test_nested_threshold_and_rollback(self):
        with self.assertRaises(ValueError):
            self.call("new", requires={"any_of":["C1", "C999"]})
        self.assertFalse(self.call("list"))
        group = self.call("new", requires={"at_least":2, "of":["C1", {"any_of":["C2","C3"]}]})
        for c in ("C1", "C3"):
            self.call("accept", key=c, evidence=self.evidence)
        self.assertEqual(self.call("show", key=group["id"])["status"], "satisfied")

    def test_claim_race(self):
        self.call("new", title="Only once")
        def claim(i):
            om = Overmind(self.cfg, brains={})
            try:
                return om.research.graph(action="backlog", op="next", actor=str(i))
            finally:
                om.db.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            result, = filter(None, pool.map(claim, range(4)))
        self.assertIn("token", result["receipt"])
        self.assertNotIn("receipt", self.call("show", key=result["id"]))
        self.call("release", key=result["id"], actor=result["owner"])
        self.assertTrue(self.call("next"))

    def test_capacity_and_interrupted_start(self):
        from unittest.mock import Mock
        from overmind.backlog import dispatch
        self.cfg.search["workers"] = 1
        self.om.brains = {"mock": object()}
        app = Mock(om=self.om, drivers={})
        app.driving.return_value = True
        self.om.attempts.insert({"id": "busy", "run": "foreground", "status": "running"})
        item = self.call("new", title="Wait until free")
        # A busy compute slot cannot prevent a new context from being created.
        rid, = dispatch(app)
        self.om.attempts.update("busy", status="done")
        self.assertEqual(dispatch(app), [])
        app.driving.return_value = False
        self.assertEqual(dispatch(app), [])
        self.assertEqual(self.call("show", key=item["id"])["status"], "paused")
        self.call("retry", key=item["id"])
        replacement, = dispatch(app)
        self.assertNotEqual(rid, replacement)

    def test_expired_manual_claim(self):
        from unittest.mock import patch
        item = self.call("new", title="Check an identity")
        receipt = self.call("next")["receipt"]
        with patch("overmind.backlog.time.time", return_value=10**10):
            next_claim = self.call("next")
        self.assertEqual(next_claim["id"], item["id"])
        self.assertNotEqual(next_claim["receipt"]["id"], receipt["id"])

    def test_inline_questions(self):
        worker = Inbox(self.reg, "T1", "goal", "a")
        worker.request_research("T1", "question", alternatives=["Lemma A", "Lemma B"])
        self.call("new", source="T2", requires={"any_of":[{"question":"Lemma B"}, "C1"]})
        self.assertEqual(self.call("list", unclaimed=True)[0]["demand"], 2)
        self.assertEqual(len(self.call("list", unclaimed=True)), 3)

    def test_agent_scope(self):
        worker = Inbox(self.reg, "T1", "goal", "a")
        with self.assertRaises(ValueError):
            worker.request_research("T2", "question")
        worker.request_research("T1", "question", any_of=["C1", "C2"])
        self.assertEqual(len(self.call("list", unclaimed=True)), 2)

"""Run-level contracts, task scheduling and the public queue snapshot."""

import threading
import time
import unittest

from overmind import empirical
from overmind.agent import validate
from overmind.report import report
from overmind.server import App
from tests import test_orchestrator as harness


class RequirementTest(unittest.TestCase):
    setUp = harness.OrchestratorTest.setUp
    make = harness.OrchestratorTest.make

    def test_empirical_snapshot_and_report(self):
        def policy(role, view):
            self.assertIn("evidence.txt", view)
            if role == "REFEREE":
                self.assertIn("unknown source", view)
                return harness.ACCEPT
            reply = harness.proved("A qualifies. B at the threshold is excluded.")
            reply["submit"].update(scope="Three networks on day D", evidence="CSV export dated D",
                                   limitations="C has an unknown source")
            return reply

        om = self.make(policy)
        data = "id,usd,public\\nA,1000001,true\\nB,1000000,true\\nC,2000000,?"
        rid = om.new_run("Index public networks above $1m", requirement="empirical", evidence=data)
        self.assertEqual(om.run(rid), "proved")
        text = report(om.tree(rid))
        for term in ("Empirical", "Three networks", "A qualifies", "unknown source", "CSV export"):
            self.assertIn(term, text)
        self.assertTrue(validate({"outcome": "refuted", "summary": "impossible"}, empirical.SCHEMA))
        self.assertTrue(empirical.check({"outcome": "proved"}, None))
        for options in (dict(requirement="loose"), dict(parallelism=0), dict(parallelism=100),
                        dict(requirement="empirical", formal="True"), dict(evidence=data)):
            with self.assertRaises(ValueError):
                om.new_run("X", **options)

    def test_partial_review_budget_preserves_panel(self):
        om = self.make(lambda role, view: harness.proved() if role == "PROVER" else harness.ACCEPT,
                       verifiers=3)
        rid = om.new_run("ROOT CLAIM", parallelism=1)
        for i in range(3):
            self.assertEqual(om.run(rid, max_jobs=1), "paused")
            self.assertEqual(om.runs.get(rid)["jobs"], i + 1)
        self.assertEqual(om.run(rid, max_jobs=1), "proved")
        self.assertEqual(len(om.tree(rid).root["proof"]["referees"]), 3)

    def test_one_slot_large_exploration_batch(self):
        gate = threading.Event()
        def policy(role, view):
            if role == "STRATEGIST":
                return {"submit": {"analysis": "measure", "decision": "explore", "explorations": [
                    {"kind": "computation", "question": f"Question {i}"} for i in range(3)]}}
            gate.wait(10)
            return {"files": {"findings.md": "Measured"}, "submit": {"summary": "Measured"}}

        om = self.make(policy, orchestrate_first=True, max_explorations=3)
        rid = om.new_run("ROOT CLAIM", parallelism=1)
        app = App(om.cfg, lambda: om)
        self.assertEqual(app.snapshot(rid, 0)["pending"][0]["kind"], "plan")
        driver = threading.Thread(target=om.run, args=(rid, 4))
        driver.start()
        try:
            for _ in range(150):
                snap = app.snapshot(rid, 0)
                if snap["running"] and snap["running"][0]["kind"] == "explore" and snap["pending"]:
                    break
                time.sleep(.02)
            self.assertEqual(len(snap["running"]), 1)
            self.assertEqual([a["title"] for a in snap["pending"]], ["Question 1", "Question 2"])
        finally:
            gate.set()
            driver.join(12)
        self.assertFalse(driver.is_alive())
        self.assertEqual(om.runs.get(rid)["jobs"], 4)
        self.assertEqual([x["status"] for x in om.tree(rid).root["explorations"]], ["done"] * 3)
        self.assertEqual(om.db.kv(f"live:{rid}").items(), [])

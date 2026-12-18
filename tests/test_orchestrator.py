"""End-to-end runs of the orchestrator with scripted models in real jails."""

import copy
import json
import subprocess
from unittest.mock import patch
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from overmind.config import DEFAULTS, Config
from overmind.models import Mock, ModelError, Reply, ToolCall
from overmind.orchestrator import Overmind
from overmind.report import report

LOOK = "cat GOAL.md; echo ---FILES---; ls; ls notes 2>/dev/null; echo ---PROOF---; cat proof.md counterexample.md 2>/dev/null"


def scripted(name: str, policy, seen: list):
    """A model that looks at its workspace once, then acts as `policy` says.

    policy(role, view) -> {"files": {path: text}, "submit": {...}}.
    Every (model, role, view) is appended to `seen` for isolation checks.
    """
    lock = threading.Lock()

    def fn(system, messages, tools):
        role = next(r for r in ("PROVER", "REFEREE", "ORCHESTRATOR", "EXPLORER") if f"ROLE: {r}" in system)
        role = "STRATEGIST" if role == "ORCHESTRATOR" else role
        if len(messages) == 1:
            return Reply(tool_calls=[ToolCall("c0", "shell", {"command": LOOK})])
        view = messages[2]["output"]
        with lock:
            seen.append((name, role, view))
        act = policy(role, view)
        calls = [ToolCall(f"w{i}", "write_file", {"path": p, "content": c}) for i, (p, c) in enumerate(act.get("files", {}).items())]
        return Reply(tool_calls=calls + [ToolCall("s", "submit", act["submit"])])

    return Mock(name, fn)


ACCEPT = {"submit": {"verdict": "accept", "issues": [], "summary": "correct"}}
STUCK = {"submit": {"outcome": "stuck", "summary": "no idea", "insights": "induction fails at the step"}}


def proved(text="A complete proof."):
    return {"files": {"proof.md": text}, "submit": {"outcome": "proved", "summary": "done"}}


def reject(severity):
    return {"submit": {"verdict": "reject", "summary": "flawed",
                       "issues": [{"severity": severity, "where": "step 2", "description": "step 2 does not follow"}]}}


def plan(*strategies):
    return {"submit": {"analysis": "the crux", "decision": "decompose", "strategies": [
        {"title": title, "outline": "split", "glue": f"Combine the lemmas ({title}).", "confidence": conf,
         "subgoals": [{"statement": s, "difficulty": 2, "uses": uses} for s, uses in subs]}
        for title, conf, subs in strategies]}}


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        base = Path.home() / ".cache" / "overmind-tests"
        base.mkdir(parents=True, exist_ok=True)
        self.home = Path(tempfile.mkdtemp(dir=base))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.seen = []
        self.log = []

    def make(self, policy, **search):
        data = copy.deepcopy(DEFAULTS)
        data["models"] = {"m1": {}, "m2": {}}
        data["roles"] = {r: ["m1", "m2"] for r in ("prover", "planner", "verifier")}
        data["search"].update({"max_direct_attempts": 1, "planners": 1, "orchestrate_first": False, **search})
        self.brains = {n: scripted(n, policy, self.seen) for n in ("m1", "m2")}
        return Overmind(Config(self.home, data), self.brains, echo=self.log.append)

    def test_direct_proof_is_refereed_by_another_model(self):
        om = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "proved")
        tree = om.tree(rid)
        proof = tree.root["proof"]
        self.assertEqual(proof["trust"], "reviewed")
        self.assertEqual(len(proof["referees"]), 2)
        self.assertTrue(set(proof["referees"]) - {proof["author"]})
        self.assertIn("A complete proof.", report(tree))
        self.assertFalse(list((self.home / "jails").glob("*/*")))  # jails are cleaned up

    def test_decomposition_folds_up_and_workers_are_isolated(self):
        def policy(role, view):
            if role == "STRATEGIST":
                return plan(("two lemmas", 0.9, [("LEMMA ALPHA holds", []), ("LEMMA BETA holds", [1])]))
            if role == "REFEREE":
                return ACCEPT
            return STUCK if "ROOT CLAIM" in view else proved("Proof of " + view.split("# Goal\n\n")[1].split("\n")[0])

        om = self.make(policy)
        rid = om.new_run("ROOT CLAIM", context="SHARED DEFINITIONS")
        self.assertEqual(om.run(rid), "proved")
        tree = om.tree(rid)
        self.assertEqual(tree.root["proof"]["via"], "strategy")
        self.assertEqual(tree.trust(), "reviewed")
        text = report(tree)
        for needle in ("Lemma 1", "Lemma 2", "Proof of LEMMA ALPHA holds", "Combine the lemmas"):
            self.assertIn(needle, text)
        # What each lemma's prover could see: its own statement and granted facts only.
        alpha = next(v for _, role, v in self.seen if role == "PROVER" and "# Goal\n\nLEMMA ALPHA" in v)
        beta = next(v for _, role, v in self.seen if role == "PROVER" and "# Goal\n\nLEMMA BETA" in v)
        self.assertNotIn("ROOT CLAIM", alpha)
        self.assertNotIn("BETA", alpha)
        self.assertIn("SHARED DEFINITIONS", alpha)
        self.assertIn("You may assume", beta)  # beta declared that it uses alpha
        self.assertIn("LEMMA ALPHA holds", beta)
        # The glue referee sees the subgoals as assumptions, and no prover output.
        glue = next(v for _, role, v in self.seen if role == "REFEREE" and "Combine the lemmas" in v)
        self.assertIn("LEMMA BETA holds", glue)
        self.assertNotIn("Proof of", glue)

    def test_rejected_proof_is_repaired_with_the_referees_notes(self):
        def policy(role, view):
            if role == "PROVER":
                return proved("Second version." if "rejected_proof.md" in view else "First version.")
            return reject("gap") if "First version." in view else ACCEPT

        om = self.make(policy, max_direct_attempts=2)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "proved")
        self.assertEqual(om.tree(rid).root["proof"]["text"], "Second version.")
        repair_view = next(v for _, role, v in self.seen if role == "PROVER" and "rejected_proof.md" in v)
        self.assertIn("learned.md", repair_view)

    def test_refuted_subgoal_kills_its_strategy_and_the_next_one_wins(self):
        def policy(role, view):
            if role == "STRATEGIST":
                return plan(("bad route", 0.9, [("FALSE LEMMA", [])]), ("good route", 0.5, [("TRUE LEMMA", [])]))
            if role == "REFEREE":
                return ACCEPT
            if "ROOT CLAIM" in view:
                return STUCK
            if "FALSE LEMMA" in view:
                return {"files": {"counterexample.md": "n = 3 fails."}, "submit": {"outcome": "refuted", "summary": "false"}}
            return proved()

        om = self.make(policy, workers=1)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "proved")
        tree = om.tree(rid)
        by_title = {s["title"]: s for s in tree.strats.values()}
        self.assertEqual(by_title["bad route"]["status"], "dead")
        self.assertIn("refuted", by_title["bad route"]["why_dead"])
        self.assertEqual(tree.strats[tree.root["proof"]["strategy"]]["title"], "good route")

    def test_root_counterexample_refutes_the_run(self):
        def policy(role, view):
            if role == "PROVER":
                return {"files": {"counterexample.md": "Take n = 0."}, "submit": {"outcome": "refuted", "summary": "false"}}
            return ACCEPT

        om = self.make(policy)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "refuted")
        self.assertIn("Take n = 0.", report(om.tree(rid)))

    def test_exhausted_search_fails_and_circular_plans_are_discarded(self):
        def policy(role, view):
            if role == "STRATEGIST":
                return plan(("circular", 0.9, [("ROOT CLAIM", [])]))
            return STUCK if role == "PROVER" else ACCEPT

        om = self.make(policy)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "failed")
        self.assertFalse(om.tree(rid).strats)
        self.assertTrue(any("circular" in line for line in self.log))

    def test_budget_pauses_and_resume_continues(self):
        om = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid, max_jobs=1), "paused")
        self.assertIsNotNone(om.tree(rid).root["candidate"])
        om2 = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT)  # a fresh process
        self.assertEqual(om2.run(rid), "proved")

    def test_a_run_has_one_driver_and_stale_jails_are_swept(self):
        gate = threading.Event()

        def policy(role, view):
            gate.wait(10)
            return proved() if role == "PROVER" else ACCEPT

        om = self.make(policy)
        rid = om.new_run("ROOT CLAIM")
        t = threading.Thread(target=om.run, args=(rid,))
        t.start()
        try:
            while not om.attempts.find({"run": rid}):
                pass
            with self.assertRaises(RuntimeError):
                self.make(policy).run(rid)
        finally:
            gate.set()
            t.join()
        stale = self.home / "jails" / "session-999999999-dead" / "a1" / "work"
        stale.mkdir(parents=True)
        self.make(policy)
        self.assertFalse(stale.exists())

    def test_failed_referee_is_replaced_not_ignored(self):
        crashed = []

        def policy(role, view):
            if role == "PROVER":
                return proved()
            if not crashed:
                crashed.append(1)
                raise ModelError("referee model fell over")
            return ACCEPT

        om = self.make(policy)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "proved")
        self.assertEqual(len(om.tree(rid).root["proof"]["referees"]), 2)  # a full panel, despite the crash
        self.assertTrue(any("review incomplete" in line for line in self.log))
        self.assertEqual(len(om.attempts.find({"run": rid, "kind": "verify"})), 3)

    def test_one_rejection_outweighs_an_acceptance(self):
        om = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT, max_expansions=0)
        om.brains["m2"] = scripted("m2", lambda role, view: proved() if role == "PROVER" else reject("fatal"), self.seen)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "failed")
        self.assertIsNone(om.tree(rid).root["proof"])

    def test_operator_hint_reaches_the_next_prover_only_on_that_goal(self):
        om = self.make(lambda role, view: STUCK if role == "PROVER" else ACCEPT, max_direct_attempts=2, max_expansions=0)
        rid = om.new_run("ROOT CLAIM")
        om.command(rid, "hint", goal=om.tree(rid).root["id"], text="TRY INDUCTION ON N")
        self.assertEqual(om.run(rid), "failed")
        views = [v for _, role, v in self.seen if role == "PROVER"]
        self.assertTrue(all("learned.md" in v for v in views))
        with self.assertRaises(KeyError):
            om.command("nope", "hint", goal="x", text="y")

    def test_operator_can_abandon_reopen_and_add_a_strategy(self):
        def policy(role, view):
            if role == "REFEREE":
                return ACCEPT
            return STUCK if "ROOT CLAIM" in view else proved()

        om = self.make(policy, max_expansions=0)
        rid = om.new_run("ROOT CLAIM")
        root = om.tree(rid).root["id"]
        self.assertEqual(om.run(rid), "failed")  # stuck, and planning is disabled
        om.command(rid, "add_strategy", goal=root, title="mine", glue="g", subgoals=[{"statement": "X"}])
        self.assertEqual(om.commands.find({"run": rid})[-1]["status"], "error")  # the goal is dead
        om.command(rid, "reopen", goal=root)
        self.assertEqual(om.runs.get(rid)["status"], "paused")
        om.command(rid, "set", goal=root, difficulty=9, models={"prover": ["m2"]})
        self.assertEqual(om.tree(rid).root["models"], {"prover": ["m2"]})
        om.command(rid, "add_strategy", goal=root, title="by hand", glue="Lemma gives it.",
                   subgoals=[{"statement": "HUMAN LEMMA", "difficulty": 2}])
        tree = om.tree(rid)
        self.assertEqual(tree.strats[tree.root["strategies"][0]]["author"], "operator")
        om.command(rid, "abandon", goal=tree.strats[tree.root["strategies"][0]]["subgoals"][0])
        tree = om.tree(rid)
        tree.evaluate()
        self.assertEqual(tree.strats[tree.root["strategies"][0]]["status"], "dead")
        om.command(rid, "reopen", goal=tree.strats[tree.root["strategies"][0]]["subgoals"][0])  # revives the strategy
        self.assertEqual(om.run(rid), "proved")
        self.assertEqual(om.tree(rid).root["proof"]["via"], "strategy")

    def test_operator_pause_reaches_a_live_driver(self):
        gate = threading.Event()

        def policy(role, view):
            gate.wait(10)
            return proved() if role == "PROVER" else ACCEPT

        om = self.make(policy)
        rid = om.new_run("ROOT CLAIM")
        result = []
        t = threading.Thread(target=lambda: result.append(om.run(rid)))
        t.start()
        while not om.attempts.find({"run": rid}):
            pass
        self.make(policy).command(rid, "pause")  # from "another process"
        gate.set()
        t.join()
        self.assertEqual(result, ["paused"])
        self.assertIsNotNone(om.tree(rid).root["candidate"])  # the task in flight was allowed to finish

    def test_orchestrator_explores_then_splits_using_the_findings(self):
        def policy(role, view):
            if role == "STRATEGIST":
                if "learned.md" not in view:  # first call: nothing known yet
                    return {"submit": {"analysis": "need data", "decision": "explore", "explorations": [
                        {"kind": "ideation", "question": "PROPOSE THREE APPROACHES"},
                        {"kind": "computation", "question": "TABULATE SMALL CASES"},
                        {"kind": "computation", "question": "tabulate   small cases"}]}}  # a duplicate
                return plan(("informed split", 0.9, [("LEMMA FROM FINDINGS", [])]))
            if role == "EXPLORER":
                return {"files": {"findings.md": "PATTERN: f(n) = n^2"}, "submit": {"summary": "found a pattern"}}
            if role == "REFEREE":
                return ACCEPT
            return proved()

        om = self.make(policy, orchestrate_first=True)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "proved")
        kinds = [a["kind"] for a in sorted(om.attempts.find({"run": rid}), key=lambda a: a["started"])]
        self.assertEqual(kinds[:4], ["plan", "explore", "explore", "plan"])  # orchestrated before any proof attempt
        root = om.tree(rid).root
        self.assertEqual([x["status"] for x in root["explorations"]], ["done", "done"])  # the duplicate was dropped
        self.assertEqual(len({x["model"] for x in root["explorations"]}), 2)  # spread over different sub-agents
        self.assertEqual((root["explore_rounds"], root["expansions"]), (1, 1))
        self.assertEqual([n["kind"] for n in root["notes"]], ["finding", "finding"])
        explorer = next(v for _, role, v in self.seen if role == "EXPLORER")
        self.assertIn("Your assignment", explorer)
        self.assertIn("ROOT CLAIM", explorer)
        self.assertEqual(root["proof"]["via"], "strategy")

    def test_orchestrator_may_hand_an_easy_goal_to_one_worker(self):
        def policy(role, view):
            if role == "STRATEGIST":
                return {"submit": {"analysis": "routine", "decision": "direct"}}
            return proved() if role == "PROVER" else ACCEPT

        om = self.make(policy, orchestrate_first=True)
        rid = om.new_run("ROOT CLAIM", difficulty=8)
        self.assertEqual(om.run(rid), "proved")
        root = om.tree(rid).root
        self.assertTrue(root["direct_ok"])
        self.assertEqual(root["proof"]["via"], "direct")

    def test_neon_delegates_to_workers(self):
        om = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT, orchestrate_first=True)
        with patch.object(om, "neon_available", return_value=True):
            rid = om.new_run("ROOT CLAIM", team={"orchestrator": {"model": "neon", "effort": "high"},
                                                 "subagents": [{"model": "m1"}]})
        def delegate(command, cwd, **kwargs):
            self.assertIn("gemini-4-neon-high", command)
            self.assertIn("ROOT CLAIM", Path(cwd, "GOAL.md").read_text())
            decision = plan(("split", 0.9, [("TEAM LEMMA", [])]))["submit"]
            return subprocess.CompletedProcess(command, 0, json.dumps({"status": "SUCCESS",
                                                                       "structured_output": decision}))

        original = subprocess.run
        def dispatch(command, *args, **kwargs):
            if command[0] == "agy":
                return delegate(command, **kwargs)
            return original(command, *args, **kwargs)

        with patch("overmind.neon.subprocess.run", side_effect=dispatch):
            self.assertEqual(om.run(rid), "proved")
        attempts = om.attempts.find({"run": rid})
        self.assertEqual({(a["kind"], a["model"]) for a in attempts},
                         {("plan", "neon"), ("glue", "m1"), ("prove", "m1"), ("verify", "m1")})

    def test_chosen_team_and_efforts_are_respected_and_inherited(self):
        def policy(role, view):
            if role == "STRATEGIST":
                return plan(("split", 0.9, [("TEAM LEMMA", [])]))
            return proved() if role == "PROVER" else ACCEPT

        om = self.make(policy, orchestrate_first=True)
        with self.assertRaises(ValueError):
            om.new_run("X", team={"orchestrator": {"model": "m2", "effort": "ludicrous"}})
        with self.assertRaises(ValueError):
            om.new_run("X", team={"subagents": [{"model": "nope"}]})
        rid = om.new_run("ROOT CLAIM", team={"orchestrator": {"model": "m2", "effort": "high"},
                                             "subagents": [{"model": "m1", "effort": "low"}]})
        self.assertEqual(om.run(rid), "proved")
        attempts = om.attempts.find({"run": rid})
        self.assertEqual({(a["kind"], a["model"], a["effort"]) for a in attempts},
                         {("plan", "m2", "high"), ("glue", "m1", "low"), ("prove", "m1", "low"), ("verify", "m1", "low")})
        self.assertEqual(set(self.brains["m2"].seen_efforts), {"high"})  # the effort reached the model call
        self.assertEqual(set(self.brains["m1"].seen_efforts), {"low"})
        lemma = next(g for g in om.tree(rid).goals.values() if g["statement"] == "TEAM LEMMA")
        self.assertEqual(lemma["models"]["prover"], ["m1"])  # subgoals inherit the team

    def test_shared_subgoal_is_proved_once(self):
        def policy(role, view):
            if role == "STRATEGIST":
                return plan(("route one", 0.9, [("SHARED LEMMA", []), ("EXTRA ONE", [])]),
                            ("route two", 0.8, [("SHARED LEMMA", [])]))
            if role == "REFEREE":
                return ACCEPT
            return STUCK if "ROOT CLAIM" in view else proved()

        om = self.make(policy)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "proved")
        provers = [v for _, role, v in self.seen if role == "PROVER" and "SHARED LEMMA" in v.split("---FILES---")[0]]
        self.assertEqual(len(provers), 1)


if __name__ == "__main__":
    unittest.main()

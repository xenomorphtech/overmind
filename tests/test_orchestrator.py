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

    def test_backlog_dispatch(self):
        from overmind.backlog import dispatch
        from overmind.server import App
        om = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT, workers=1)
        app = App(om.cfg, factory=lambda: Overmind(om.cfg, om.brains, echo=self.log.append))
        self.addCleanup(app.om.db.close)
        self.addCleanup(om.db.close)
        reg = om.research
        reg.reserve()
        for title in ("First claim", "Second claim"):
            reg.graph(action="new", kind="conjecture", title=title)
        item = reg.graph(action="backlog", op="new", source="T1", requires={"any_of":["C1","C2"]},
                         continuation="Follow up")
        rid, = dispatch(app)
        app.drivers[rid].join(timeout=30)
        self.assertEqual(om.runs.get(rid)["status"], "proved")
        follow, = dispatch(app)
        app.drivers[follow].join(timeout=30)
        self.assertEqual(dispatch(app), [])
        self.assertEqual(reg.graph(action="backlog", op="show", key=item["id"])["status"], "satisfied")
        self.assertIn("A complete proof.", om.tree(follow).root["context"])
        self.assertEqual(reg.graph(action="show", key="C1")["status"], "proved")
        self.assertEqual(reg.graph(action="show", key="C2")["status"], "open")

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
        for needle in ("Part 1", "Part 2", "Proof of LEMMA ALPHA holds", "Combine the lemmas"):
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

    def test_a_viewer_probing_the_lock_does_not_block_a_driver(self):
        om = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT)
        rid = om.new_run("ROOT CLAIM")
        stop = threading.Event()

        def probe():  # what the web UI does on every poll
            while not stop.is_set():
                f = om.lock(rid)
                if f:
                    f.close()

        t = threading.Thread(target=probe)
        t.start()
        try:
            for _ in range(20):
                f = om.lock(rid, wait=1.0)
                self.assertIsNotNone(f)
                f.close()
            self.assertEqual(om.run(rid), "proved")
        finally:
            stop.set()
            t.join()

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

    # ------------------------------------------------------------ the library
    def jobs(self, om, rid):
        return om.runs.get(rid)["jobs"]

    def test_a_statement_settled_once_is_settled_from_the_library(self):
        om = self.make(lambda role, view: proved("THE PROOF.") if role == "PROVER" else ACCEPT)
        first = om.new_run("ROOT CLAIM", context="DEFINITIONS")
        self.assertEqual(om.run(first), "proved")
        entry = om.library.find("ROOT CLAIM")[0]
        self.assertEqual((entry["status"], entry["trust"], entry["sources"][0]["run"]), ("proved", "reviewed", first))

        again = om.new_run("ROOT   CLAIM", context="DEFINITIONS")  # whitespace does not matter
        self.assertEqual(om.run(again), "proved")
        self.assertEqual(self.jobs(om, again), 0)
        proof = om.tree(again).root["proof"]
        self.assertEqual((proof["text"], proof["library"], proof["trust"]), ("THE PROOF.", entry["id"], "reviewed"))
        self.assertIn("taken from the library", report(om.tree(again)))

        other = om.new_run("ROOT CLAIM", context="OTHER DEFINITIONS")  # the same words about other objects
        self.assertEqual(om.run(other), "proved")
        self.assertEqual(self.jobs(om, other), 3)
        fresh = om.new_run("ROOT CLAIM", context="DEFINITIONS", fresh=True)
        self.assertEqual(om.run(fresh), "proved")
        self.assertEqual(self.jobs(om, fresh), 3)
        sources = om.library.get(entry["id"])["sources"]
        self.assertEqual([bool(s.get("reused")) for s in sources], [False, True, False])

    def test_a_lemma_proved_for_one_problem_is_not_proved_again_for_the_next(self):
        def policy(role, view):
            if role == "STRATEGIST":
                own = "LEMMA ONE" if "FIRST PROBLEM" in view else "LEMMA TWO"
                return plan(("split", 0.9, [("SHARED LEMMA", []), (own, [])]))
            if role == "REFEREE":
                return ACCEPT
            return STUCK if "PROBLEM" in view else proved()

        om = self.make(policy)
        self.assertEqual(om.run(om.new_run("FIRST PROBLEM")), "proved")
        self.seen.clear()
        second = om.new_run("SECOND PROBLEM")
        self.assertEqual(om.run(second), "proved")
        proved_here = [v.split("# Goal\n\n")[1].split("\n")[0] for _, role, v in self.seen if role == "PROVER"]
        self.assertEqual(sorted(proved_here), ["LEMMA TWO", "SECOND PROBLEM"])
        shared = next(g for g in om.tree(second).goals.values() if g["statement"] == "SHARED LEMMA")
        self.assertTrue(shared["proof"]["library"])
        # A goal proved by splitting is recorded with its whole write-up.
        whole = om.library.find("SECOND PROBLEM")[0]["proof"]
        self.assertEqual(whole["via"], "strategy")
        for needle in ("SHARED LEMMA", "LEMMA TWO", "Combine the lemmas"):
            self.assertIn(needle, whole["text"])

    def test_a_refutation_and_earlier_failures_carry_over(self):
        mode = {"prover": STUCK}
        om = self.make(lambda role, view: mode["prover"] if role == "PROVER" else ACCEPT, max_expansions=0)
        self.assertEqual(om.run(om.new_run("ROOT CLAIM")), "failed")
        entry = om.library.find("ROOT CLAIM")[0]
        self.assertEqual((entry["status"], entry["attempts"][0]["outcome"]), ("open", "stuck"))

        mode["prover"] = {"files": {"counterexample.md": "n = 41"}, "submit": {"outcome": "refuted", "summary": "false"}}
        self.seen.clear()
        second = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(second), "refuted")
        view = next(v for _, role, v in self.seen if role == "PROVER")
        self.assertIn("learned.md", view)  # the first run's dead end reached this run's prover
        notes = om.tree(second).root["notes"]
        self.assertTrue(any(n["kind"] == "library" and "induction fails at the step" in n["text"] for n in notes))

        third = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(third), "refuted")
        self.assertEqual(self.jobs(om, third), 0)
        self.assertEqual(om.tree(third).root["refutation"]["text"], "n = 41")

    def test_runs_that_contradict_each_other_settle_nothing(self):
        mode = {"prover": proved()}
        om = self.make(lambda role, view: mode["prover"] if role == "PROVER" else ACCEPT)
        self.assertEqual(om.run(om.new_run("ROOT CLAIM")), "proved")
        mode["prover"] = {"files": {"counterexample.md": "n = 41"}, "submit": {"outcome": "refuted", "summary": "false"}}
        self.assertEqual(om.run(om.new_run("ROOT CLAIM", fresh=True)), "refuted")
        entry = om.library.find("ROOT CLAIM")[0]
        self.assertTrue(entry["disputed"])
        self.assertEqual(entry["status"], "proved")  # first result kept, flagged
        third = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(third), "refuted")  # worked out again, not taken from the library
        self.assertEqual(self.jobs(om, third), 3)
        self.assertTrue(any("disagree" in n["text"] for n in om.tree(third).root["notes"]))

    def test_goals_settled_before_the_library_can_be_synced_into_it(self):
        om = self.make(lambda role, view: proved() if role == "PROVER" else ACCEPT)
        rid = om.new_run("ROOT CLAIM")
        self.assertEqual(om.run(rid), "proved")
        om.db.execute("DELETE FROM docs WHERE coll='library'")
        tree = om.tree(rid)
        tree.root.update(lib=None, published=False)
        tree.save(tree.root)
        self.assertEqual(om.sync_library(rid), 1)
        self.assertEqual(om.sync_library(rid), 0)
        self.assertEqual(om.library.find("ROOT CLAIM")[0]["status"], "proved")


LEAN_TC = sorted(Path("~/.elan/toolchains").expanduser().glob("*/bin/lean"))


@unittest.skipUnless(shutil.which("bwrap") and LEAN_TC, "needs bubblewrap and a Lean toolchain")
class FormalLibraryTest(unittest.TestCase):
    """The library on goals with a Lean statement: identity is the elaborated proposition."""

    setUp, jobs = OrchestratorTest.setUp, OrchestratorTest.jobs

    def make(self, policy, **search):
        om = OrchestratorTest.make(self, policy, **search)
        om.cfg.data["toolchains"] = {"lean": {"binds": [[str(LEAN_TC[-1].parent.parent), "/opt/lean"]],
                                              "path": ["/opt/lean/bin"]}}
        return Overmind(om.cfg, self.brains, echo=self.log.append)

    PROOF = "theorem overmind_goal : ∀ a b : Nat, 0 < a → a < b → 0 < b := fun _ _ h k => Nat.lt_trans h k\n"

    def policy(self, role, view):
        if role == "PROVER":
            return {"files": {"Proof.lean": self.PROOF, "proof.md": "By transitivity."},
                    "submit": {"outcome": "proved", "summary": "done"}}
        return ACCEPT

    def test_a_kernel_checked_proof_is_reused_for_the_same_proposition_however_it_is_written(self):
        om = self.make(self.policy)
        first = om.new_run("Positivity passes upwards.", formal="∀ a b : Nat, 0 < a → a < b → 0 < b")
        self.assertEqual(om.run(first), "proved")
        self.assertEqual(om.tree(first).trust(), "formal")
        self.assertEqual(self.jobs(om, first), 1)

        # Other words, other variable names, other binder syntax: the same proposition.
        same = om.new_run("If a is positive and below b then b is positive.",
                          formal="∀ (x : Nat) (y : Nat), (0 < x) → (x < y) → 0 < y")
        self.assertEqual(om.run(same), "proved")
        self.assertEqual(self.jobs(om, same), 0)  # no model was asked; the kernel was
        tree = om.tree(same)
        self.assertEqual(tree.trust(), "formal")
        self.assertTrue(tree.root["proof"]["library"].startswith("lean:"))
        self.assertEqual(tree.root["lib"]["lean"], om.tree(first).root["lib"]["lean"])

        # Hypotheses in another order and > for <: not the same term, so no proof for free --
        # but the same normal form, so the prover is handed the proof to adapt.
        self.seen.clear()
        near = om.new_run("Rearranged.", formal="∀ a b : Nat, b > a → a > 0 → b > 0")
        self.assertEqual(om.tree(near).root["lib"], None)
        om.run(near, max_jobs=1)
        root = om.tree(near).root
        self.assertNotEqual(root["lib"]["lean"], tree.root["lib"]["lean"])
        self.assertEqual(root["lib"]["norm"], tree.root["lib"]["norm"])
        view = next(v for _, role, v in self.seen if role == "PROVER")
        self.assertIn("learned.md", view)
        self.assertTrue(any(n["kind"] == "library" and "Nat.lt_trans" in n["text"] for n in root["notes"]))

    def test_a_stored_lean_proof_that_no_longer_checks_is_offered_for_repair_not_believed(self):
        om = self.make(self.policy)
        first = om.new_run("Positivity passes upwards.", formal="∀ a b : Nat, 0 < a → a < b → 0 < b")
        self.assertEqual(om.run(first), "proved")
        key = om.tree(first).root["lib"]["lean"]
        entry = om.library.get(key)
        entry["proof"]["lean"] = "theorem overmind_goal : True := trivial\n"  # as if the environment had moved on
        om.library.c.put(entry)
        self.seen.clear()
        second = om.new_run("Again.", formal="∀ a b : Nat, 0 < a → a < b → 0 < b")
        self.assertEqual(om.run(second), "proved")
        self.assertEqual(self.jobs(om, second), 1)  # a prover had to do it
        view = next(v for _, role, v in self.seen if role == "PROVER")
        self.assertIn("rejected_proof.md", view)
        self.assertNotIn("library", om.tree(second).root["proof"])


if __name__ == "__main__":
    unittest.main()

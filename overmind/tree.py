"""The goal tree: an AND/OR graph of goals and strategies, and folds over it.

  Goal      an OR node.  It is settled by ONE of: a direct proof, a refutation,
            or any one of its strategies.
  Strategy  an AND node.  It proves its goal when ALL its subgoals are proved
            and its "glue" argument (subgoals => goal) has been verified.

Identical subgoals reached along different routes are shared (a transposition
table keyed by statement hash), so the structure is a DAG.

Everything derived -- status, proof numbers, trust, the final write-up -- is
computed by `fold`, a bottom-up catamorphism: each node's value is a function of
the node and its children's values.  Search control is proof-number search: a
goal's proof number estimates the remaining work to prove it (min over its
options; a strategy sums its subgoals), and workers are sent to the frontier
nodes that the smallest proof numbers lead to.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from .store.docdb import DocDB, new_id

OPEN, PROVED, REFUTED, DEAD = "open", "proved", "refuted", "dead"
INF = 10**9
TRUST = {"formal": 2, "reviewed": 1}  # formal: Lean kernel; reviewed: independent model referees


def statement_key(statement: str, assumptions: list[str], formal: str | None) -> str:
    norm = lambda s: re.sub(r"\s+", " ", s).strip()
    blob = "\x00".join([norm(statement), norm(formal or "")] + sorted(norm(a) for a in assumptions))
    return hashlib.sha256(blob.encode()).hexdigest()


@dataclass
class Action:
    kind: str  # "prove" | "verify" | "plan" (orchestrate) | "explore" | "glue"
    goal: str
    strategy: str | None = None

    @property
    def node(self) -> str:
        return self.strategy or self.goal


class Tree:
    def __init__(self, db: DocDB, run: str, limits: dict, readonly: bool = False):
        """`readonly` trees never write: used by viewers while a driver owns the run."""
        self.db, self.run, self.limits, self.readonly = db, run, limits, readonly
        settings = db.coll("runs").get(run) or {}
        self.requirement = settings.get("requirement", "exact")
        self.evidence = settings.get("evidence")
        self.capacity = settings.get("parallelism") or limits["workers"]
        self._goals, self._strats = db.coll("goals"), db.coll("strategies")
        self._memo = db.kv(f"transposition:{run}")
        self.goals = {g["id"]: g for g in self._goals.find({"run": run})}
        self.strats = {s["id"]: s for s in self._strats.find({"run": run})}
        self.pn: dict[str, int] = {}

    # -- construction ------------------------------------------------------
    @property
    def root(self) -> dict:
        return min(self.goals.values(), key=lambda g: g["seq"])

    def save(self, doc: dict) -> None:
        if self.readonly:
            return
        (self._strats if "glue" in doc else self._goals).put(doc)

    def add_goal(self, statement: str, context: str = "", formal: str | None = None,
                 assumptions: list[str] | None = None, depth: int = 0, difficulty: int = 5,
                 models: dict | None = None, efforts: dict | None = None) -> tuple[dict, bool]:
        """Return (goal, created).  An existing goal with the same statement is reused."""
        assumptions = list(assumptions or [])
        key = statement_key(statement, assumptions, formal)
        gid = new_id("g")
        owner = self._memo.setdefault(key, gid)
        if owner != gid:
            g = self.goals[owner]
            if depth < g["depth"]:
                g["depth"] = depth
                self.save(g)
            return g, False
        g = {
            "id": gid, "run": self.run, "seq": len(self.goals), "key": key,
            "statement": statement, "context": context, "formal": formal, "assumptions": assumptions,
            "depth": depth, "difficulty": max(1, min(10, int(difficulty))), "status": OPEN,
            "parents": [], "strategies": [], "direct_attempts": 0, "expansions": 0,
            "candidate": None, "repairable": False, "last_proof": None, "notes": [],
            "proof": None, "refutation": None, "models": models or {}, "efforts": efforts or {},
            # Orchestration: exploration subtasks ordered for this goal, and the verdict "one worker can do it".
            "explorations": [], "explore_rounds": 0, "direct_ok": False,
            # The library: this statement's keys there (set when first consulted), and whether its outcome was recorded.
            "lib": None, "published": False,
        }
        self.goals[gid] = g
        self.save(g)
        return g, True

    def ancestors(self, gid: str) -> set[str]:
        seen, stack = set(), [gid]
        while stack:
            for sid in self.goals[stack.pop()]["parents"]:
                parent = self.strats[sid]["goal"]
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return seen

    def add_strategy(self, goal: dict, title: str, outline: str, glue: str, subgoals: list[dict],
                     author: str, confidence: float = 0.5) -> dict | str:
        """Attach a decomposition to `goal`.  `subgoals` are dicts with statement,
        context, difficulty, uses (indices of earlier subgoals it may assume).
        Returns the strategy, or a string explaining why it was rejected."""
        forbidden = self.ancestors(goal["id"]) | {goal["id"]}
        forbidden_keys = {self.goals[g]["key"] for g in forbidden}
        specs = []
        for i, sg in enumerate(subgoals):
            uses = [u for u in sg.get("uses", []) if isinstance(u, int) and 0 <= u < i]
            assumptions = list(goal["assumptions"]) + [subgoals[u]["statement"] for u in uses]
            key = statement_key(sg["statement"], assumptions, None)
            if key in forbidden_keys:
                return f"circular: subgoal {i + 1} restates the goal or one of its ancestors"
            specs.append((sg, assumptions))
        sid = new_id("s")
        ids = []
        for sg, assumptions in specs:
            ctx = "\n\n".join(c for c in (goal["context"], sg.get("context", "")) if c)
            child, _ = self.add_goal(sg["statement"], ctx, None, assumptions, goal["depth"] + 1,
                                     sg.get("difficulty", 5), goal["models"], goal.get("efforts"))
            if child["id"] in forbidden:
                return "circular: a subgoal is an ancestor of the goal"
            ids.append(child["id"])
        ids = list(dict.fromkeys(ids))
        s = {"id": sid, "run": self.run, "goal": goal["id"], "title": title, "outline": outline, "glue": glue,
             "subgoals": ids, "status": OPEN, "glue_status": "pending",
             "author": author, "confidence": confidence, "why_dead": None}
        for cid in ids:
            self.goals[cid]["parents"].append(sid)
            self.save(self.goals[cid])
        self.strats[sid] = s
        goal["strategies"].append(sid)
        self.save(s)
        self.save(goal)
        return s

    def reopen(self, gid: str) -> None:
        """Give a goal a fresh budget and revive whatever died only because of it."""
        g = self.goals[gid]
        if g["status"] in (PROVED, REFUTED):
            raise ValueError(f"{gid} is {g['status']}; only open or abandoned goals can be reopened")
        g.update(status=OPEN, direct_attempts=0, expansions=0, repairable=bool(g["last_proof"]))
        self.save(g)
        self._revive_parents(g)

    def _revive_parents(self, g: dict) -> None:
        for sid in g["parents"]:
            s = self.strats[sid]
            if s["status"] != DEAD or s["glue_status"] == "rejected":
                continue
            if any(self.goals[c]["status"] in (REFUTED, DEAD) for c in s["subgoals"]):
                continue
            s.update(status=OPEN, why_dead=None)
            self.save(s)
            parent = self.goals[s["goal"]]
            if parent["status"] == DEAD:
                parent["status"] = OPEN
                self.save(parent)
                self._revive_parents(parent)

    # -- folding -----------------------------------------------------------
    def fold(self, on_goal, on_strategy, root: str | None = None):
        """Bottom-up fold.  on_goal(goal, [strategy values]) and
        on_strategy(strategy, [subgoal values]) each return the node's value.
        Shared nodes are evaluated once."""
        memo: dict[str, object] = {}

        def goal(gid):
            if gid not in memo:
                g = self.goals[gid]
                memo[gid] = None  # guards against cycles; add_strategy prevents them
                memo[gid] = on_goal(g, [strat(s) for s in g["strategies"]])
            return memo[gid]

        def strat(sid):
            if sid not in memo:
                s = self.strats[sid]
                memo[sid] = on_strategy(s, [goal(c) for c in s["subgoals"]])
            return memo[sid]

        return goal(root or self.root["id"])

    # -- search policy -----------------------------------------------------
    def can_direct(self, g: dict) -> bool:
        if g["direct_attempts"] >= self.limits["max_direct_attempts"]:
            return False
        # Once the orchestrator has split a goal, no blind attempt at the whole of it
        # competes with the split; that returns as a fallback if every strategy dies.
        if (self.limits.get("orchestrate_first") and not g.get("direct_ok") and not g["repairable"]
                and any(self.strats[s]["status"] == OPEN for s in g["strategies"])):
            return False
        return True

    @staticmethod
    def pending_explorations(g: dict) -> list[dict]:
        return [x for x in g.get("explorations") or [] if x["status"] == "pending"]

    def can_expand(self, g: dict) -> bool:
        return (g["depth"] < self.limits["max_depth"] and g["expansions"] < self.limits["max_expansions"]
                and not self.pending_explorations(g)
                and not any(self.strats[s]["status"] == OPEN for s in g["strategies"]))

    def can_explore(self, g: dict) -> bool:
        """May the orchestrator still order exploration subtasks for this goal?"""
        return g.get("explore_rounds", 0) < self.limits.get("max_explore_rounds", 0)

    def direct_cost(self, g: dict) -> int:
        if g["repairable"]:  # last proof was rejected only for fixable gaps: cheap to finish
            return 1
        if g.get("direct_ok") and not g["direct_attempts"]:  # the orchestrator judged it a one-worker job
            return 1
        return g["difficulty"] * (1 + g["direct_attempts"])

    def expand_cost(self, g: dict) -> int:
        # Orchestrate first: a non-trivial goal goes to the orchestrator (who may split
        # it, order explorations, or hand it to one worker) before any blind attempt.
        if (self.limits.get("orchestrate_first") and not g["expansions"] and not g.get("direct_ok")
                and (g["depth"] == 0 or g["difficulty"] >= 4)):
            return max(1, g["difficulty"] - 1)
        return g["difficulty"] + 2 + 4 * g["expansions"]

    def evaluate(self, busy: set[str] = frozenset()) -> list[tuple[str, dict]]:
        """Fold statuses and proof numbers up the tree.  Returns the nodes whose
        status changed, as (event, doc) pairs.  Nodes in `busy` have a task in
        flight and are never declared dead."""
        changed: list[tuple[str, dict]] = []
        pn: dict[str, int] = {}

        def on_strategy(s, sub_pns):
            if s["status"] == OPEN:
                subs = [self.goals[c] for c in s["subgoals"]]
                bad = next((c for c in subs if c["status"] in (REFUTED, DEAD)), None)
                if s["glue_status"] == "rejected":
                    s["status"], s["why_dead"] = DEAD, s["why_dead"] or "glue argument rejected"
                elif bad:
                    s["status"] = DEAD
                    s["why_dead"] = f"subgoal was {'refuted' if bad['status'] == REFUTED else 'abandoned'}: {bad['statement']}"
                elif s["glue_status"] == "ok" and all(c["status"] == PROVED for c in subs):
                    s["status"] = PROVED
                if s["status"] != OPEN:
                    self.save(s)
                    changed.append((f"strategy_{s['status']}", s))
            if s["status"] == PROVED:
                pn[s["id"]] = 0
            elif s["status"] == DEAD:
                pn[s["id"]] = INF
            else:
                pn[s["id"]] = min(INF, sum(sub_pns) + (1 if s["glue_status"] == "pending" else 0))
            return pn[s["id"]]

        def on_goal(g, strat_pns):
            if g["status"] == OPEN:
                done = next((s for s in g["strategies"] if self.strats[s]["status"] == PROVED), None)
                if done:
                    g["status"], g["candidate"] = PROVED, None
                    g["proof"] = {"via": "strategy", "strategy": done}
                else:
                    opts = [p for p in strat_pns if p < INF]
                    if g["candidate"] or self.pending_explorations(g):
                        opts.append(1)
                    elif self.can_direct(g):
                        opts.append(self.direct_cost(g))
                    if self.can_expand(g):
                        opts.append(self.expand_cost(g))
                    if not opts and g["id"] in busy:
                        opts.append(g["difficulty"])  # its last task is still running
                    pn[g["id"]] = min(opts, default=INF)
                    if not opts:
                        g["status"] = DEAD
                if g["status"] != OPEN:
                    self.save(g)
                    changed.append((f"goal_{g['status']}", g))
            if g["status"] == PROVED:
                pn[g["id"]] = 0
            elif g["status"] != OPEN:
                pn[g["id"]] = INF
            return pn[g["id"]]

        # A status change can enable further changes above nodes already visited
        # through another parent, so fold until nothing moves.
        while True:
            n = len(changed)
            self.fold(on_goal, on_strategy)
            if len(changed) == n:
                break
        self.pn = pn
        return changed

    def select(self, k: int, busy: set[str]) -> list[Action]:
        """Pick up to k tasks, most promising first.  Call evaluate() first."""
        out: list[Action] = []
        seen: set[str] = set()

        def visit_goal(gid: str):
            g = self.goals[gid]
            if len(out) >= k or gid in seen or g["status"] != OPEN:
                return
            seen.add(gid)
            # (proof number, kind, tie-break, what); ties go to the more confident strategy
            opts = [(self.pn.get(s, INF), 2, -self.strats[s]["confidence"], s)
                    for s in g["strategies"] if self.strats[s]["status"] == OPEN]
            if gid not in busy:
                if g["candidate"]:
                    opts.append((0, 0, 0, "verify"))
                elif self.pending_explorations(g):
                    opts.append((0, 0, 0, "explore"))
                else:
                    own = []
                    if self.can_direct(g):
                        own.append((self.direct_cost(g), 0, 0, "prove"))
                    if self.can_expand(g):
                        own.append((self.expand_cost(g), 1, 0, "plan"))
                    opts.extend(sorted(own)[:1])  # one task per goal at a time
            for _, order, _, what in sorted(opts):
                if len(out) >= k:
                    return
                if order == 2:
                    visit_strategy(what)
                else:
                    out.append(Action(what, gid))

        def visit_strategy(sid: str):
            s = self.strats[sid]
            if sid in seen:
                return
            seen.add(sid)
            if s["glue_status"] == "pending":  # check the decomposition before investing in it
                if sid not in busy:
                    out.append(Action("glue", s["goal"], sid))
                return
            # Fail first: attack the hardest subgoal, since one failure kills the strategy.
            for cid in sorted(s["subgoals"], key=lambda c: -self.pn.get(c, 0)):
                visit_goal(cid)

        visit_goal(self.root["id"])
        return out

    # -- derived views -----------------------------------------------------
    def trust(self, gid: str | None = None) -> str | None:
        """Weakest link of a proved goal's proof: 'formal' or 'reviewed'."""

        def on_goal(g, strat_vals):
            if g["status"] != PROVED:
                return None
            if g["proof"]["via"] == "direct":
                return g["proof"]["trust"]
            return strat_vals[g["strategies"].index(g["proof"]["strategy"])]

        def on_strategy(s, sub_vals):
            if s["status"] != PROVED:
                return None
            return min(["reviewed"] + sub_vals, key=lambda t: TRUST[t])  # glue is model-reviewed

        return self.fold(on_goal, on_strategy, gid)

    def render(self) -> str:
        """Indented text view of the tree."""
        lines, shown = [], set()

        def short(text: str, n: int = 110) -> str:
            text = " ".join(text.split())
            return text if len(text) <= n else text[: n - 1] + "…"

        def goal(gid: str, indent: str):
            g = self.goals[gid]
            tag = g["status"].upper()
            if g["status"] == PROVED:
                tag += f"/{self.trust(gid)}"
            elif g["status"] == OPEN:
                extra = "candidate awaiting review" if g["candidate"] else f"attempts {g['direct_attempts']}"
                tag += f" pn={self.pn.get(gid, '?')} {extra}"
            ref = " (shown above)" if gid in shown else ""
            lines.append(f"{indent}[{tag}] {gid} d{g['difficulty']}: {short(g['statement'])}{ref}")
            if gid in shown:
                return
            shown.add(gid)
            for sid in g["strategies"]:
                s = self.strats[sid]
                why = f" -- {short(s['why_dead'], 70)}" if s["why_dead"] else ""
                lines.append(f"{indent}  └ strategy {sid} [{s['status']}, glue {s['glue_status']}, by {s['author']}] "
                             f"{short(s['title'], 60)}{why}")
                for cid in s["subgoals"]:
                    goal(cid, indent + "      ")

        goal(self.root["id"], "")
        return "\n".join(lines)

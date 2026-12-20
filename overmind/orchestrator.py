"""The orchestrator: owns the goal tree, schedules jailed tasks, folds results.

Worker threads run models, store immutable snapshots and transcripts, and
append progress to their run channel. Only the driver mutates the goal tree.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import time
import traceback
from dataclasses import dataclass, field, replace, fields

from . import empirical, lean, library, neon, roles
from .agent import run_agent
from . import operations
from .config import Config
from .live import LiveTask
from .library import Library
from .models import Brain, build
from .report import writeup
from .research import Inbox, Research
from .replica import Remote
from .sandbox import Jail, Toolchain
from .store import VFS, DocDB, ObjectStore
from .store.docdb import new_id
from .tree import DEAD, OPEN, PROVED, REFUTED, Action, Tree


@dataclass
class Job:
    id: str
    kind: str  # prove | verify | plan (orchestrate) | explore | glue
    run: str
    batch: str
    goal: str
    model: str
    system: str
    task: str
    workspace: str  # VFS tree hash
    schema: dict
    submit_check: object = None
    formal: str | None = None
    effort: str | None = None  # thinking effort, for models that take one
    ref: str | None = None  # the exploration this job answers
    requirement: str = "exact"


@dataclass
class JobResult:
    job: Job
    result: dict | None = None
    error: str | None = None
    out_tree: str | None = None
    transcript: str | None = None
    usage: dict = field(default_factory=dict)
    steps: int = 0
    seconds: float = 0.0
    lean_ok: bool | None = None
    lean_log: str | None = None


class Overmind:
    def __init__(self, cfg: Config, brains: dict[str, Brain] | None = None, echo=print, verbose: bool = False):
        self.cfg = cfg
        self.verbose = verbose  # echo every tool call, not just task boundaries
        cfg.home.mkdir(parents=True, exist_ok=True)
        self.db = DocDB(cfg.home / "db.sqlite")
        operations.init(self.db)
        self.operations = self.db.coll("operations")
        self.pending_operations = 0
        self.closing = False
        self.cas = ObjectStore(cfg.home / "objects")
        self.vfs = VFS(self.cas)
        self.runs, self.attempts = self.db.coll("runs"), self.db.coll("attempts")
        self.commands = self.db.coll("commands")
        self.library = Library(self.db)
        self.research = Research(self.db, self.cas, Remote.configured(cfg.home))
        self._lean_env: dict | bool | None = None  # the jails' Lean environment, once probed (False: none)
        for coll, path in (("goals", "run"), ("strategies", "run"), ("attempts", "run"), ("attempts", "goal")):
            self.db.coll(coll).ensure_index(path)
        self.toolchains = [Toolchain.from_config(n, d) for n, d in cfg["toolchains"].items()]
        self.brains = brains if brains is not None else {n: build(n, d, cfg.home) for n, d in cfg["models"].items()}
        self.jail_root = cfg.home / "jails" / f"session-{os.getpid()}-{new_id()}"
        self.sweep_stale_jails()
        self.echo = echo
        self.software = roles.software_blurb(cfg["toolchains"])

    def sweep_stale_jails(self) -> None:
        """Remove jail directories left behind by processes that no longer exist."""
        for d in (self.cfg.home / "jails").glob("session-*"):
            pid = d.name.split("-")[1]
            if not (pid.isdigit() and os.path.exists(f"/proc/{pid}")):
                Jail(d).destroy()

    # ------------------------------------------------------------ runs
    def neon_available(self) -> bool:
        return "neon" not in self.brains and shutil.which("agy") is not None

    def team(self, team: dict | None) -> tuple[dict, dict]:
        """Turn a team choice into a goal's (models, efforts).

            {"orchestrator": {"model": "codex", "effort": "high"},
             "subagents": [{"model": "glm"}, {"model": "codex", "effort": "medium"}]}

        The orchestrator plans; sub-agents prove, referee and explore.  Either part
        may be omitted to keep the configured default.  Subgoals inherit the team."""
        models, efforts = {}, {}
        team = team or {}

        def check(entry: dict, planner=False) -> tuple[str, str | None]:
            name, effort = entry.get("model"), entry.get("effort") or None
            if planner and name == "neon" and self.neon_available():
                if effort and effort not in neon.EFFORTS:
                    raise ValueError(f"Invalid Neon effort {effort!r}")
                return name, effort or "medium"
            if name not in self.brains:
                raise ValueError(f"unknown model {name!r}")
            if effort and effort not in self.brains[name].efforts:
                raise ValueError(f"model {name} does not take effort {effort!r}"
                                 + (f" (choose from {', '.join(self.brains[name].efforts)})" if self.brains[name].efforts
                                    else " (its effort is not adjustable)"))
            return name, effort

        if team.get("orchestrator"):
            name, effort = check(team["orchestrator"], planner=True)
            models["planner"] = [name]
            if effort:
                efforts["planner"] = {name: effort}
        if team.get("subagents"):
            picked = [check(e) for e in team["subagents"]]
            names = list(dict.fromkeys(n for n, _ in picked))
            models.update(prover=names, verifier=names, explorer=names)
            if any(e for _, e in picked):
                efforts["worker"] = {n: e for n, e in picked if e}
        return models, efforts

    def new_run(self, statement: str, context: str = "", formal: str | None = None,
                models: dict | None = None, difficulty: int = 6, plan_first: bool = False,
                team: dict | None = None, fresh: bool = False, *, requirement: str = "exact", parallelism: int | None = None,
                evidence: str = "") -> str:
        """`fresh` runs work everything out again instead of settling goals from the
        library (they still record what they find there)."""
        if requirement not in ("exact", "empirical"):
            raise ValueError("Choose exact or empirical")
        if formal and requirement == "empirical":
            raise ValueError("Lean statements require exact mode")
        limit = max(self.cfg.search["workers"], self.cfg.search["max_jobs"])
        if parallelism is not None and (type(parallelism) is not int or not 1 <= parallelism <= limit):
            raise ValueError(f"Parallel jobs must be between 1 and {limit}")
        if not isinstance(evidence, str) or len(evidence.encode()) > 500_000:
            raise ValueError("Evidence must be UTF-8 text up to 500 KB")
        if evidence and requirement != "empirical":
            raise ValueError("Evidence snapshots require empirical mode")
        snapshot = self.vfs.write(self.vfs.empty(), "evidence.txt", evidence) if evidence else None
        team_models, efforts = self.team(team)
        models = {**(models or {}), **team_models}
        rid = new_id("r")
        self.runs.insert({"id": rid, "statement": statement, "status": "new", "created": time.time(),
                          "requirement": requirement, "parallelism": parallelism, "evidence": snapshot,
                          "jobs": 0, "tokens": {"input": 0, "output": 0}, "team": team or {}, "fresh": bool(fresh)})
        tree = Tree(self.db, rid, self.cfg.search)
        root, _ = tree.add_goal(statement, context, formal, [], 0, difficulty, models, efforts)
        if plan_first:  # skip direct attempts on the root and decompose straight away
            root["direct_attempts"] = self.cfg.search["max_direct_attempts"]
            tree.save(root)
        self.research.sync(tree, self.vfs)
        self.db.log(rid, "run_created", statement=statement)
        return rid

    def delete_run(self, rid: str) -> None:
        """Remove a run and everything recorded for it: goals, strategies, tasks,
        commands, events and telemetry.  Refused while a driver is working on it.
        Stored objects (workspace snapshots, transcripts) are content-addressed and
        may be shared between runs, so they are left in the object store.  What the
        run added to the library stays there too: that is what the library is for."""
        if not self.runs.get(rid):
            raise KeyError(f"no such run: {rid}")
        lock = self.lock(rid, wait=0.3)
        if not lock:
            raise RuntimeError(f"run {rid} is being worked on; stop it before deleting")
        try:
            with self.db._lock:
                self.db.execute("BEGIN")
                self.db.execute("DELETE FROM docs WHERE coll IN ('goals','strategies','attempts','commands','operations') "
                                "AND json_extract(body, '$.run') = ?", (rid,))
                self.db.execute("DELETE FROM docs WHERE coll = 'runs' AND id = ?", (rid,))
                self.db.execute("DELETE FROM events WHERE run = ?", (rid,))
                self.db.execute("DELETE FROM kv WHERE ns IN (?, ?)", (f"transposition:{rid}", f"live:{rid}"))
                self.db.execute("COMMIT")
        finally:
            lock.close()
            (self.cfg.home / "locks" / f"{rid}.lock").unlink(missing_ok=True)

    def tree(self, rid: str) -> Tree:
        if not self.runs.get(rid):
            raise KeyError(f"no such run: {rid}")
        return Tree(self.db, rid, self.cfg.search)

    def emit(self, rid: str, kind: str, msg: str, **data) -> None:
        self.db.log(rid, kind, msg=msg, **data)
        self.echo(f"[{time.strftime('%H:%M:%S')}] {msg}")

    # ------------------------------------------------------------ model choice
    def pick(self, role: str, goal: dict, n: int = 1, avoid: tuple[str, ...] = ()) -> list[str]:
        """Choose n models for a role.  The roster rotates with the goal and its
        history, so different goals -- and successive attempts on one goal -- go to
        different models; models in `avoid` (e.g. the author) are used last."""
        roster = goal["models"].get(role) or self.cfg["roles"].get(role) or list(self.brains)
        roster = [m for m in roster if m in self.brains or (role == "planner" and m == "neon")]
        if not roster:
            raise RuntimeError(f"no model configured for role '{role}'")
        k = (goal["seq"] + goal["direct_attempts"] + goal["expansions"]) % len(roster)
        rot = roster[k:] + roster[:k]
        order = [m for m in rot if m not in avoid] + [m for m in rot if m in avoid]
        return [order[i % len(order)] for i in range(n)]

    @staticmethod
    def effort(goal: dict, kind: str, model: str) -> str | None:
        group = "planner" if kind == "plan" else "worker"
        return ((goal.get("efforts") or {}).get(group) or {}).get(model)

    def referees(self, goal: dict, item: dict, author: str) -> list[str]:
        """Models for the verdicts `item` (a candidate or a strategy) still lacks."""
        have = item.get("referees", [])
        need = max(1, self.cfg.search["verifiers"] - len(have))
        return self.pick("verifier", goal, need, (author, *have))

    def review(self, item: dict, results: list[JobResult]) -> tuple[str, list[dict], list[str]]:
        """Fold a batch of referee results into `item`'s accumulated verdicts.

        Returns (decision, verdicts, referees) with decision one of
          accept  the full panel accepted
          reject  some referee rejected (one rejection is enough)
          retry   referees failed to report; ask replacements for the missing verdicts
          void    no usable verdict after retrying
        A panel left short after one retry is decided on the verdicts it has."""
        item.setdefault("verdicts", []).extend(r.result for r in results if r.result)
        item.setdefault("referees", []).extend(r.job.model for r in results if r.result)
        verdicts, who = item["verdicts"], item["referees"]
        if any(v["verdict"] == "reject" for v in verdicts):
            return "reject", verdicts, who
        if len(verdicts) < self.cfg.search["verifiers"]:
            if results and all(r.result for r in results):
                return "retry", verdicts, who  # a partial panel at the job budget boundary
            item["review_failures"] = item.get("review_failures", 0) + 1
            if item["review_failures"] < 2:
                return "retry", verdicts, who
            if not verdicts:
                return "void", verdicts, who
        return "accept", verdicts, who

    # ------------------------------------------------------------ job creation
    def assignments(self, tree: Tree, a: Action) -> list[tuple[str, str | None]]:
        """One model and optional exploration ID per job. Pure so the UI can preview the same frontier."""
        g, s = tree.goals[a.goal], self.cfg.search
        if a.kind == "prove":
            models = self.pick("prover", g)
        elif a.kind == "plan":
            roster = g["models"].get("planner") or self.cfg["roles"]["planner"] or self.brains
            models = self.pick("planner", g, min(s["planners"], len(roster)))
        elif a.kind == "explore":
            pending = tree.pending_explorations(g)
            return list(zip(self.pick("explorer", g, len(pending)), (x["id"] for x in pending)))
        else:
            item = g["candidate"] if a.kind == "verify" else tree.strats[a.strategy]
            models = self.referees(g, item, item["author"])
        return [(m, None) for m in models]

    def make_jobs(self, tree: Tree, a: Action) -> list[Job]:
        g = tree.goals[a.goal]
        batch = new_id("b")
        assignments = self.assignments(tree, a)
        s = self.cfg.search

        def job(kind, model, system, workspace, schema, check=None, formal=None, ref=None):
            if tree.requirement == "empirical":
                system = empirical.task(kind, schema, self.software, tree.evidence, self.cfg["sandbox"]["network"])
                if tree.evidence:
                    workspace = self.vfs.merge(workspace, tree.evidence)
                if kind == "prove":
                    schema, check = empirical.SCHEMA, empirical.check
            return Job(new_id("a"), kind, tree.run, batch, g["id"], model, system,
                       "Your task is in /work/GOAL.md. Begin.", workspace, schema, check, formal,
                       self.effort(g, kind, model), ref, tree.requirement)

        if a.kind == "prove":
            system = roles.PROVER.format(software=self.software, formal=roles.PROVER_FORMAL if g["formal"] else "")
            model = assignments[0][0]
            return [job("prove", model, system, roles.prove_workspace(self.vfs, g), roles.PROVE_SCHEMA,
                        roles.prove_check(bool(g["formal"])), g["formal"])]
        if a.kind == "plan":
            ws = roles.plan_workspace(self.vfs, g)
            n = s["max_explorations"] if tree.can_explore(g) else 0
            system = roles.ORCHESTRATOR.format(software=self.software, k=s["max_strategies"],
                                               explore=roles.ORCHESTRATOR_EXPLORE.format(n=n) if n else "")
            return [job("plan", m, system, ws, roles.plan_schema(s["max_strategies"], n), roles.plan_check)
                    for m, _ in assignments]
        if a.kind == "explore":
            system = roles.EXPLORER.format(software=self.software)
            pending = {x["id"]: x for x in tree.pending_explorations(g)}
            return [job("explore", m, system, roles.explore_workspace(self.vfs, g, pending[ref]), roles.EXPLORE_SCHEMA,
                        roles.explore_check, ref=ref)
                    for m, ref in assignments]
        if a.kind == "verify":
            cand = g["candidate"]
            refutation = cand["kind"] == "refutation"
            system = roles.VERIFIER.format(software=self.software,
                                           artifact="counterexample.md" if refutation else "proof.md",
                                           what="counterexample" if refutation else "proof")
            ws = roles.verify_workspace(self.vfs, g)
            return [job("verify", m, system, ws, roles.VERIFY_SCHEMA, roles.verify_check)
                    for m, _ in assignments]
        if a.kind == "glue":
            st = tree.strats[a.strategy]
            ws = roles.glue_workspace(self.vfs, g, st, [tree.goals[c]["statement"] for c in st["subgoals"]])
            system = roles.VERIFIER.format(software=self.software, artifact="proof.md", what="proof")
            return [job("glue", m, system, ws, roles.VERIFY_SCHEMA, roles.verify_check)
                    for m, _ in assignments]
        raise ValueError(a.kind)

    # ------------------------------------------------------------ job execution (worker thread)
    def close_driver(self):
        # A stopped run can still have an operation unwinding on another thread.
        with self.db._lock:
            self.closing = True
            if not self.pending_operations:
                self.db.close()

    def run_worker(self, job, permit, done):
        result = None
        try:
            with permit.hold():
                row = self.attempts.get(job.id)
                try:
                    if row["next"] in {"frontier", "reserve_theory", "request_research", "classify_experiment",
                                       "share_progress", "register_theorem"} and not self.research.remote:
                        # Commit local catalog effects and the resulting tool message together.
                        with self.research._write():
                            result = self.execute(job)
                            if result and result.error:
                                raise RuntimeError(result.error)
                    else:
                        result = self.execute(job)
                    status = "failed" if result and result.error else "done"
                except operations.Deferred:
                    status = "deferred"
                except BaseException as exc:
                    result = JobResult(job, error=f"harness error: {type(exc).__name__}: {exc}")
                    status = "failed"
                with self.research._write():
                    after = self.attempts.get(job.id)
                    delivery = None
                    if result and result.result:
                        delivery = self.cas.put_json({f.name:getattr(result, f.name)
                                                      for f in fields(result) if f.name != "job"})
                    self.operations.update(row["operation"], status=status, finished=time.time(),
                                           output=delivery or after.get("checkpoint"),
                                           out_tree=result.out_tree if result else after["tree"])
                    self.attempts.update(job.id, operation=None, slot=None, phase="ready", delivery=delivery)
        except BaseException as exc:
            result = JobResult(job, error=f"harness error: {type(exc).__name__}: {exc}")
        finally:
            done.put((job, result))
            with self.db._lock:
                self.pending_operations -= 1
                if self.closing and not self.pending_operations:
                    self.db.close()

    def execute(self, job: Job) -> JobResult | None:
        """Perform exactly one model turn or one tool against a saved workspace."""
        res = JobResult(job)
        t0 = time.monotonic()
        row = self.attempts.get(job.id)
        state = self.cas.get_json(row["checkpoint"]) if row.get("checkpoint") else {}
        jail = None
        live = LiveTask(self.db.kv(f"live:{job.run}"), job.id, self.cfg.agent["max_steps"])
        if state:
            live.s = state.pop("live")
        elapsed = row.get("elapsed", 0)
        before = state.get("result", {}).get("usage", {}).copy()
        def charge(usage):
            permit = operations.current.get()
            if permit and permit.key:
                permit.record(sum(max(0, usage.get(k, 0)-before.get(k, 0)) for k in ("input", "output")))

        def on_event(kind, *a):
            live.event(kind, *a)
            if kind == "tool":
                self.progress(job, live.s["step"], *a)

        try:
            if row["phase"] == "compute":
                jail = Jail(self.jail_root / job.id, self.toolchains, self.cfg["sandbox"]["network"])
                self.vfs.checkout(row["tree"], jail.work)
            inbox = (Inbox(self.research, job.run, job.goal, row.get("owner", job.id))
                     if job.kind in ("prove", "plan", "explore") else None)
            ag = self.cfg.agent
            if job.kind == "plan" and job.model == "neon" and job.model not in self.brains:
                (jail.work / "research.md").write_text(inbox.poll(), encoding="utf-8")
                live.phase("planning")
                out = neon.plan(job, jail.work, ag["task_timeout"])
            else:
                out = run_agent(self.brains[job.model], job.system, job.task, jail, job.schema, job.submit_check,
                                ag["max_steps"], ag["shell_timeout"], ag["max_shell_timeout"],
                                ag["task_timeout"]-elapsed, on_event, job.effort, inbox, state)
            if out is None:
                charge(state["result"]["usage"])
                tree = self.vfs.commit(jail.work) if jail else row["tree"]
                pending = state["pending"]
                state["live"] = live.s
                self.attempts.update(job.id, checkpoint=self.cas.put_json(state), tree=tree,
                                     elapsed=elapsed+time.monotonic()-t0,
                                     next=pending[0]["name"] if pending else "inference")
                return None
            charge(out.usage)
            live.phase("finishing")
            res.result, res.error, res.usage, res.steps = out.result, out.error, out.usage, out.steps
            res.transcript = self.cas.put_json(out.transcript)
            res.out_tree = self.vfs.commit(jail.work) if jail else row["tree"]
            if job.kind == "prove" and job.formal and out.result and out.result["outcome"] == "proved":
                source = self.vfs.read_text(res.out_tree, "Proof.lean")
                if source:
                    live.phase("lean")
                    res.lean_ok, res.lean_log = self.lean_check(job.id, source, job.formal)
                else:
                    res.lean_ok, res.lean_log = False, "no Proof.lean was written"
        except operations.Deferred:
            raise
        except Exception as e:  # a worker must always report back
            res.error = f"harness error: {type(e).__name__}: {e}\n{traceback.format_exc(limit=4)}"
        finally:
            if jail:
                jail.destroy()
            if res.result or res.error:
                live.close()
        res.seconds = elapsed + time.monotonic() - t0
        return res

    def progress(self, job: Job, step: int, tool: str, arg: str) -> None:
        """Record a worker's tool call (called from worker threads)."""
        msg = f"    {job.id} {job.model} step {step}: {tool} {arg}".rstrip()
        self.db.log(job.run, "step", msg=msg, job=job.id)
        if self.verbose:
            self.echo(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def lean_check(self, job_id: str, source: str, prop: str) -> tuple[bool, str]:
        jail = Jail(self.jail_root / f"{job_id}-lean", self.toolchains, network=False)
        try:
            return lean.check(jail, source, prop, self.cfg.agent["lean_timeout"])
        finally:
            jail.destroy()

    # ------------------------------------------------------------ applying results (main thread)
    def note(self, g: dict, kind: str, text: str, model: str | None = None) -> None:
        g["notes"].append({"kind": kind, "text": text, "model": model})

    def apply(self, tree: Tree, a: Action, results: list[JobResult]) -> None:
        g = tree.goals[a.goal]
        rid = tree.run
        if g["status"] != OPEN:  # settled by another route while this task ran
            return
        if a.kind == "prove":
            self.apply_prove(tree, g, results[0])
        elif a.kind == "plan":
            self.apply_plan(tree, g, results)
        elif a.kind == "explore":
            self.apply_explore(tree, g, results)
        elif a.kind == "verify":
            self.apply_verify(tree, g, *self.review(g["candidate"], results))
        else:
            st = tree.strats[a.strategy]
            decision, verdicts, who = self.review(st, results)
            if decision == "accept":
                st["glue_status"] = "ok"
                self.emit(rid, "glue_ok", f"  strategy {st['id']} glue accepted by {', '.join(who)}")
            elif decision == "reject":
                st["glue_status"] = "rejected"
                st["why_dead"] = "glue argument rejected: " + roles.render_issues(verdicts)
                self.emit(rid, "glue_rejected", f"  strategy {st['id']} glue REJECTED")
            elif decision == "void":
                st["glue_status"], st["why_dead"] = "rejected", "its glue argument could not be reviewed"
            else:
                self.emit(rid, "review_incomplete", f"  strategy {st['id']} glue review incomplete; asking another referee")
            tree.save(st)
        tree.save(g)

    def apply_prove(self, tree: Tree, g: dict, r: JobResult) -> None:
        rid, model = tree.run, r.job.model
        if not r.result:
            g["direct_attempts"] += 1
            self.emit(rid, "prove_failed", f"  {g['id']} attempt by {model} failed: {(r.error or '')[:200]}")
            return
        outcome, summary = r.result["outcome"], r.result["summary"]
        if outcome == "stuck":
            g["direct_attempts"] += 1
            g["repairable"] = False
            self.note(g, "insight", r.result.get("insights", summary), model)
            self.remember(tree, g, r.job, "stuck", r.result.get("insights", summary))
            self.emit(rid, "stuck", f"  {g['id']} {model} is stuck: {summary[:160]}")
            return
        if outcome == "refuted":
            text = self.vfs.read_text(r.out_tree, "counterexample.md") or summary
            g["candidate"] = {"kind": "refutation", "author": model, "attempt": r.job.id, "tree": r.out_tree, "text": text}
            self.emit(rid, "candidate", f"  {g['id']} {model} claims a COUNTEREXAMPLE; sending to referees")
            return
        text = self.vfs.read_text(r.out_tree, "proof.md") or ""
        if tree.requirement == "empirical":
            text += "".join(f"\n\n**{field.title()}**\n\n{r.result[field]}" for field in empirical.FIELDS)
        if g["formal"]:
            source = self.vfs.read_text(r.out_tree, "Proof.lean") or ""
            if r.lean_ok:
                g["status"], g["candidate"] = PROVED, None
                g["proof"] = {"via": "direct", "trust": "formal", "author": model, "attempt": r.job.id,
                              "text": text, "lean": source, "referees": ["lean"]}
                self.emit(rid, "proved", f"  {g['id']} PROVED by {model}, checked by the Lean kernel")
                return
            self.note(g, "review", f"The Lean proof was rejected by the kernel check:\n{r.lean_log}", model)
            self.emit(rid, "lean_failed", f"  {g['id']} Lean check failed for {model}'s proof")
            self.remember(tree, g, r.job, "lean_failed", (r.lean_log or "")[-1500:])
            if self.cfg.search["require_formal"] or not text:
                g["direct_attempts"] += 1
                g["last_proof"], g["repairable"] = (f"```lean\n{source}\n```" if source else None), bool(source)
                return
        g["candidate"] = {"kind": "proof", "author": model, "attempt": r.job.id, "tree": r.out_tree, "text": text}
        self.emit(rid, "candidate", f"  {g['id']} {model} submitted a result for review")

    def apply_verify(self, tree: Tree, g: dict, decision: str, verdicts: list[dict], referees: list[str]) -> None:
        rid, cand = tree.run, g["candidate"]
        if decision == "retry":
            self.emit(rid, "review_incomplete", f"  {g['id']} review incomplete; asking another referee")
            return
        if decision == "void":
            g["candidate"] = None
            g["direct_attempts"] += 1
            self.emit(rid, "review_failed", f"  {g['id']} review produced no verdict; attempt discarded")
            return
        accepted = decision == "accept"
        g["candidate"] = None
        who = ", ".join(referees)
        if cand["kind"] == "proof":
            if accepted:
                g["status"] = PROVED
                g["proof"] = {"via": "direct", "trust": "reviewed", "author": cand["author"],
                              "attempt": cand["attempt"], "text": cand["text"], "referees": referees}
                label = "Empirical result" if tree.requirement == "empirical" else "Proof"
                self.emit(rid, "proved", f"  {g['id']} {label} by {cand['author']}, accepted by {who}")
            else:
                rejecting = [v for v in verdicts if v["verdict"] == "reject"]
                g["direct_attempts"] += 1
                g["last_proof"] = cand["text"]
                g["repairable"] = not any(i["severity"] == "fatal" for v in rejecting for i in v["issues"])
                self.note(g, "review", roles.render_issues(verdicts), cand["author"])
                self.remember(tree, g, cand, "rejected", roles.render_issues(verdicts))
                self.emit(rid, "rejected", f"  {g['id']} proof by {cand['author']} REJECTED "
                          f"({'gaps' if g['repairable'] else 'fatal flaw'}): {rejecting[0]['summary'][:160]}")
        elif accepted:
            g["status"] = REFUTED
            g["refutation"] = {"author": cand["author"], "attempt": cand["attempt"], "text": cand["text"], "referees": referees}
            self.emit(rid, "refuted", f"  {g['id']} REFUTED by {cand['author']}, confirmed by {who}")
        else:
            g["direct_attempts"] += 1
            self.note(g, "review", "A claimed counterexample to this goal was rejected:\n" + roles.render_issues(verdicts),
                      cand["author"])
            self.remember(tree, g, cand, "counterexample_rejected", roles.render_issues(verdicts))
            self.emit(rid, "rejected", f"  {g['id']} counterexample by {cand['author']} rejected")

    def apply_plan(self, tree: Tree, g: dict, results: list[JobResult]) -> None:
        """Fold the orchestrators' decisions into the goal: strategies become AND
        nodes, explorations become pending subtasks, "direct" releases the goal to
        a single worker."""
        rid, s = tree.run, self.cfg.search
        per_author, questions, direct = [], [], []
        for r in results:
            if not r.result:
                self.emit(rid, "plan_failed", f"  {g['id']} orchestrator {r.job.model} failed: {(r.error or '')[:200]}")
                continue
            decision = r.result["decision"]
            self.emit(rid, "decision", f"  {g['id']} orchestrator {r.job.model} decides: {decision.upper()} -- "
                      f"{' '.join(r.result['analysis'].split())[:150]}")
            if decision == "decompose":
                ranked = sorted(r.result["strategies"], key=lambda x: -x.get("confidence", 0.5))
                per_author.append([(r.job.model, x) for x in ranked])
            elif decision == "explore":
                questions += [(r.job.model, x) for x in r.result["explorations"]]
            else:
                direct.append(r.job.model)
        # Interleave authors so the kept strategies stay diverse.
        merged = [p for rank in range(max(map(len, per_author), default=0)) for lst in per_author for p in lst[rank:rank + 1]]
        added = 0
        for model, x in merged[: s["max_strategies"]]:
            subgoals = [{**sg, "uses": [u - 1 for u in sg.get("uses", []) if isinstance(u, int)]} for sg in x["subgoals"]]
            st = tree.add_strategy(g, x["title"], x.get("outline", ""), x["glue"], subgoals, model, x.get("confidence", 0.5))
            if isinstance(st, str):
                self.emit(rid, "strategy_invalid", f"  {g['id']} strategy '{x['title'][:50]}' discarded: {st}")
                continue
            added += 1
            self.emit(rid, "strategy", f"  {g['id']} strategy {st['id']} by {model}: {x['title'][:70]} "
                      f"({len(st['subgoals'])} subgoals)")
        asked = set()
        if questions and tree.can_explore(g):
            g["explore_rounds"] = g.get("explore_rounds", 0) + 1
            g.setdefault("explorations", [])
            for model, x in questions:
                key = " ".join(x["question"].lower().split())
                if key in asked or len(asked) >= s["max_explorations"]:
                    continue
                asked.add(key)
                g["explorations"].append({"id": new_id("x"), "kind": x["kind"], "question": x["question"].strip(),
                                          "by": model, "round": g["explore_rounds"], "status": "pending",
                                          "model": None, "summary": None, "attempt": None})
                self.emit(rid, "exploration", f"  {g['id']} exploration ordered ({x['kind']}): {' '.join(x['question'].split())[:110]}")
        if added or not asked:
            g["expansions"] += 1  # a round that only orders explorations does not use up a planning round
        if direct and not added and not asked:
            g["direct_ok"] = True
        if not (added or asked or direct):
            self.emit(rid, "plan_empty", f"  {g['id']} orchestration produced nothing usable")

    def apply_explore(self, tree: Tree, g: dict, results: list[JobResult]) -> None:
        """Findings are recorded as notes on the goal: unrefereed leads that the
        orchestrator (called next) and later workers on this goal will see."""
        rid = tree.run
        by_id = {x["id"]: x for x in g.get("explorations") or []}
        for r in results:
            x = by_id.get(r.job.ref)
            if not x:
                continue
            x.update(model=r.job.model, attempt=r.job.id)
            text = self.vfs.read_text(r.out_tree, "findings.md") if r.result and r.out_tree else None
            if not text:
                x["status"] = "failed"
                self.emit(rid, "explore_failed", f"  {g['id']} exploration by {r.job.model} failed: {(r.error or 'no findings')[:160]}")
                continue
            x.update(status="done", summary=r.result["summary"])
            if len(text) > 12000:
                text = text[:12000] + "\n… [truncated]"
            self.note(g, "finding", f"Question ({x['kind'].replace('_', ' ')}): {x['question']}\n\n"
                      f"Findings (from an exploratory sub-agent; not refereed):\n\n{text}", r.job.model)
            self.emit(rid, "finding", f"  {g['id']} finding from {r.job.model}: {' '.join(r.result['summary'].split())[:150]}")

    # ------------------------------------------------------------ the library (main thread)
    def lean_env(self) -> dict | None:
        """The Lean + Mathlib environment of this session's jails, or None without Lean."""
        if self._lean_env is None:
            self._lean_env = False
            try:
                jail = Jail(self.jail_root / f"env-{new_id()}", self.toolchains, network=False)
                try:
                    self._lean_env = lean.environment(jail) or False
                finally:
                    jail.destroy()
            except Exception:  # no Lean is not an error: formal goals are then known by their text only
                pass
        return self._lean_env or None

    def enroll(self, rid: str, g: dict) -> tuple[dict, dict | None]:
        """Work out a goal's library keys, store them on the goal, and return its
        entries (by text, by Lean proposition), creating them if they are new."""
        ids = {"text": library.text_key(g["statement"], g["context"], g["assumptions"], g["formal"]),
               "lean": None, "norm": None, "env": None}
        about = {"statement": g["statement"], "context": g["context"], "formal": g["formal"],
                 "assumptions": g["assumptions"]}
        by_lean = None
        env = self.lean_env() if g["formal"] else None
        if env:
            fp, log = None, ""
            try:
                jail = Jail(self.jail_root / f"fp-{new_id()}", self.toolchains, network=False)
                try:
                    fp, log = lean.fingerprint(jail, g["formal"], self.cfg.agent["lean_timeout"])
                finally:
                    jail.destroy()
            except Exception as e:
                log = f"{type(e).__name__}: {e}"
            if fp:
                ids.update(lean=library.lean_key(env["id"], fp["exact"]), norm=fp["norm"], env=env["id"])
                by_lean = self.library.open(ids["lean"], statement=g["statement"], formal=g["formal"], env=env["id"],
                                            env_label=env["label"], exact=fp["exact"], norm=fp["norm"])
            else:
                self.emit(rid, "library", f"  {g['id']} has a Lean statement that does not elaborate on its own "
                          f"({env['label']}); the library knows it by its text only: {' '.join(log.split())[:200]}")
        g["lib"] = ids
        return self.library.open(ids["text"], **about), by_lean

    def consult(self, tree: Tree, reuse: bool) -> None:
        """Look up every goal not yet looked up.  With `reuse`, a goal the library
        has settled is settled here (a Lean proof only after the kernel has checked
        it against this goal), and what it knows short of that becomes a note."""
        if tree.requirement == "empirical":
            return
        for g in list(tree.goals.values()):
            if g["status"] != OPEN or g.get("lib"):
                continue
            by_text, by_lean = self.enroll(tree.run, g)
            if reuse:
                self.reuse(tree, g, by_text, by_lean)
            tree.save(g)

    def reuse(self, tree: Tree, g: dict, by_text: dict, by_lean: dict | None) -> None:
        rid, ids = tree.run, g["lib"]
        leads = []
        # A kernel-checked proof of this proposition: check it again, against this goal, in this environment.
        formal = next((e for e in (by_lean, by_text) if e and e["status"] == PROVED and e["trust"] == "formal"
                       and e["proof"].get("lean")), None) if g["formal"] else None
        if formal:
            p = formal["proof"]
            ok, log = self.lean_check(f"lib-{new_id()}", p["lean"], g["formal"])
            if ok:
                g["status"] = PROVED
                g["proof"] = {"via": "direct", "trust": "formal", "author": p["author"], "attempt": p.get("attempt"),
                              "text": p.get("text") or "", "lean": p["lean"], "referees": ["lean"], "library": formal["id"]}
                self.emit(rid, "proved", f"  {g['id']} PROVED from the library: the stored Lean proof by {p['author']} "
                          f"passes the kernel check ({formal['id']})")
                return
            g["last_proof"], g["repairable"] = f"```lean\n{p['lean']}\n```", True
            leads.append(f"A Lean proof of this statement was kernel-checked under {formal.get('env_label') or 'an earlier environment'} "
                         f"but fails here. It is in notes/rejected_proof.md; repairing it is probably the shortest "
                         f"route.\n\n{log[-1500:]}")
            self.emit(rid, "library", f"  {g['id']} the library's Lean proof no longer checks; offered for repair")
        elif by_text["disputed"]:
            leads.append("Earlier runs disagree about this statement: it has been both 'proved' and 'refuted' on model "
                         "review. Treat both possibilities as live and be especially careful.")
        elif by_text["status"] == PROVED and by_text["trust"] == "reviewed" and not (
                g["formal"] and self.cfg.search["require_formal"]):
            p = by_text["proof"]
            g["status"] = PROVED
            g["proof"] = {"via": "direct", "trust": "reviewed", "author": p["author"], "attempt": p.get("attempt"),
                          "text": p.get("text") or "", "referees": p.get("referees") or [], "library": by_text["id"]}
            self.emit(rid, "proved", f"  {g['id']} PROVED from the library: proved by {p['author']} in an earlier run, "
                      f"on model review ({by_text['id']})")
            return
        elif by_text["status"] == REFUTED:
            p = by_text["refutation"]
            g["status"] = REFUTED
            g["refutation"] = {"author": p["author"], "attempt": p.get("attempt"), "text": p.get("text") or "",
                               "referees": p.get("referees") or [], "library": by_text["id"]}
            self.emit(rid, "refuted", f"  {g['id']} REFUTED from the library: counterexample by {p['author']} in an "
                      f"earlier run ({by_text['id']})")
            return
        # Not settled: pass on what is known.  The same proposition written another way, already proved:
        if ids["norm"] and not formal:
            for e in self.library.similar(ids["env"], ids["norm"], ids["lean"])[:2]:
                leads.append("A Lean statement that differs from this goal only by a routine rearrangement (order of "
                             "hypotheses or binders, `>` for `<`, sides of an equation) has a kernel-checked proof. "
                             f"Adapt it.\n\nThat statement:\n```lean\n{e['formal']}\n```\n\nIts proof:\n"
                             f"```lean\n{e['proof']['lean']}\n```")
                g["direct_ok"] = True  # adapting a proof is one worker's job
                self.emit(rid, "library", f"  {g['id']} matches a proved Lean statement up to rearrangement ({e['id']})")
        past = [a for e in (by_text, by_lean) if e for a in e["attempts"] if a["run"] != rid]
        past = list({a["attempt"]: a for a in past}.values())[-6:]
        if past:
            leads.append("Earlier runs worked on this same statement without settling it:\n\n" + "\n\n".join(
                f"- {a['model']} ({a['outcome'].replace('_', ' ')}): {a['detail']}" for a in past))
            self.emit(rid, "library", f"  {g['id']} was attempted before: {len(past)} earlier attempts passed on as notes")
        for text in leads:
            self.note(g, "library", text, "library")

    def remember(self, tree: Tree, g: dict, by: object, outcome: str, detail: str) -> None:
        """Record in the library an attempt that did not settle `g`.  `by` is the
        job, or the candidate that was turned down."""
        if not g.get("lib"):
            return
        job = by if isinstance(by, Job) else None
        model = job.model if job else by["author"]
        rec = {"run": tree.run, "goal": g["id"], "attempt": job.id if job else by["attempt"], "model": model,
               "effort": self.effort(g, "prove", model), "outcome": outcome, "detail": (detail or "")[:2000],
               "at": time.time()}
        for key in (g["lib"]["text"], g["lib"]["lean"]):
            if key:
                self.library.attempt(key, rec)

    def publish(self, tree: Tree) -> int:
        """Write every newly settled goal to the library.  Returns how many."""
        if tree.requirement == "empirical":
            return 0
        n = 0
        for g in tree.goals.values():
            if g["status"] not in (PROVED, REFUTED) or g.get("published"):
                continue
            if not g.get("lib"):  # settled before the library existed
                self.enroll(tree.run, g)
            ids, source = g["lib"], {"run": tree.run, "goal": g["id"]}
            if (g["proof"] or g["refutation"]).get("library"):
                source["reused"] = True  # taken from the library, not found again
            if g["status"] == PROVED:
                p, trust = g["proof"], tree.trust(g["id"])
                if p["via"] == "strategy":
                    st = tree.strats[p["strategy"]]
                    body = {"via": "strategy", "author": st["author"], "attempt": None, "lean": None,
                            "referees": st.get("referees") or [], "text": writeup(tree, g["id"])}
                else:
                    body = {"via": "direct", **{k: p.get(k) for k in ("author", "attempt", "text", "lean", "referees")}}
                self.library.settle(ids["text"], PROVED, trust, body, source)
                if ids["lean"] and trust == "formal" and body["lean"]:
                    self.library.settle(ids["lean"], PROVED, "formal", body, source)
            else:
                r = g["refutation"]
                self.library.settle(ids["text"], REFUTED, "reviewed",
                                    {k: r.get(k) for k in ("author", "attempt", "text", "referees")}, source)
            g["published"] = True
            tree.save(g)
            n += 1
        return n

    def sync_library(self, rid: str) -> int | None:
        """Record a run's settled goals in the library (for runs older than it).
        Returns how many were added, or None if the run is being worked on."""
        lock = self.lock(rid, wait=0.3)
        if not lock:
            return None
        try:
            return self.publish(self.tree(rid))
        finally:
            lock.close()
            shutil.rmtree(self.jail_root, ignore_errors=True)

    # ------------------------------------------------------------ main loop
    def run(self, rid: str, max_jobs: int | None = None, max_minutes: float | None = None) -> str:
        """Work on a run until it is settled or the budget is spent.
        Returns the run status: proved | refuted | failed | paused."""
        steps = self.drive(rid, max_jobs, max_minutes)
        try:
            while True:
                streams = next(steps)
                if streams.finished.empty():
                    time.sleep(.01 if streams.running else .05)
        except StopIteration as end:
            return end.value
        finally:
            steps.close()

    def drive(self, rid, max_jobs=None, max_minutes=None):
        s = self.cfg.search
        max_jobs = max_jobs or s["max_jobs"]
        deadline = time.monotonic() + 60 * (max_minutes or s["max_minutes"])
        lock = self.lock(rid, wait=1.0)
        if not lock:
            raise RuntimeError(f"run {rid} is already being worked on by another overmind process")
        try:
            return (yield from self._run(rid, max_jobs, deadline))
        finally:
            lock.close()

    def lock(self, rid: str, wait: float = 0.0):
        """Take the run's driver lock (one writer per run).  Returns the open lock
        file, or None if another driver holds it.  Close the file to release.

        Viewers probe this lock for an instant to learn whether a run is being
        driven, so anyone who means to hold it passes `wait` (seconds) to outlast
        such a probe instead of mistaking it for a driver."""
        (self.cfg.home / "locks").mkdir(exist_ok=True)
        deadline = time.monotonic() + wait
        while True:
            f = open(self.cfg.home / "locks" / f"{rid}.lock", "w")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return f
            except OSError:
                f.close()
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)

    # ------------------------------------------------------------ operator commands
    def command(self, rid: str, op: str, **args) -> str:
        """Queue an operator command for a run.  A live driver picks it up within a
        second; if none is running it is applied here and now."""
        if not self.runs.get(rid):
            raise KeyError(f"no such run: {rid}")
        cid = self.commands.insert({"run": rid, "op": op, "args": args, "status": "pending", "created": time.time()})
        lock = self.lock(rid, wait=0.3)
        if lock:
            try:
                tree = self.tree(rid)
                self.apply_commands(tree)
                tree.evaluate()
                self.research.sync(tree, self.vfs)
                if tree.root["status"] == OPEN and self.runs.get(rid)["status"] in ("failed", "running"):
                    self.runs.update(rid, status="paused")
            finally:
                lock.close()
        return cid

    def apply_commands(self, tree: Tree) -> str | None:
        """Apply pending commands in order.  Returns "pause" or "stop" if asked to."""
        control, rid = None, tree.run
        for c in self.commands.find({"run": rid, "status": "pending"}, order="created"):
            try:
                if c["op"] in ("pause", "stop"):
                    control, msg = c["op"], f"{c['op']} requested"
                else:
                    msg = self.apply_command(tree, c["op"], c["args"])
                self.commands.update(c["id"], status="done")
                self.emit(rid, "operator", f"operator: {msg}")
            except (KeyError, ValueError, TypeError) as e:
                self.commands.update(c["id"], status="error", error=str(e))
                self.emit(rid, "operator_error", f"operator command {c['op']} failed: {e}")
        return control

    def apply_command(self, tree: Tree, op: str, a: dict) -> str:
        if a.get("goal") not in tree.goals:
            raise KeyError(f"no such goal: {a.get('goal')}")
        g = tree.goals[a["goal"]]
        if op == "hint":
            if not str(a.get("text", "")).strip():
                raise ValueError("empty hint")
            self.note(g, "hint", a["text"].strip(), "operator")
            msg = f"hint added to {g['id']}"
        elif op == "abandon":
            if g["status"] != OPEN:
                raise ValueError(f"{g['id']} is already {g['status']}")
            g["status"], g["candidate"] = DEAD, None
            msg = f"{g['id']} abandoned"
        elif op == "reopen":
            tree.reopen(g["id"])
            msg = f"{g['id']} reopened with a fresh budget"
        elif op == "set":
            if a.get("difficulty") is not None:
                g["difficulty"] = max(1, min(10, int(a["difficulty"])))
            if a.get("models") is not None:
                for role, names in a["models"].items():
                    if role not in ("prover", "planner", "verifier", "explorer") or any(n not in self.brains for n in names):
                        raise ValueError(f"bad model assignment {role}={names}")
                g["models"] = {r: n for r, n in a["models"].items() if n}
            if a.get("team") is not None:  # orchestrator / sub-agents / efforts, as at run creation
                g["models"], g["efforts"] = self.team(a["team"])
            msg = f"{g['id']} updated (difficulty {g['difficulty']}, models {g['models'] or 'default'})"
        elif op == "add_strategy":
            if g["status"] != OPEN:
                raise ValueError(f"{g['id']} is {g['status']}")
            subs = [{"statement": str(x["statement"]).strip(), "context": x.get("context", ""),
                     "difficulty": int(x.get("difficulty", 5)), "uses": [u - 1 for u in x.get("uses", [])]}
                    for x in a.get("subgoals", []) if str(x.get("statement", "")).strip()]
            if not subs or not str(a.get("glue", "")).strip() or not str(a.get("title", "")).strip():
                raise ValueError("a strategy needs a title, at least one subgoal, and a glue argument")
            st = tree.add_strategy(g, a["title"].strip(), a.get("outline", ""), a["glue"].strip(), subs, "operator", 1.0)
            if isinstance(st, str):
                raise ValueError(st)
            msg = f"strategy {st['id']} added to {g['id']} ({len(st['subgoals'])} subgoals); its glue will be refereed"
        else:
            raise ValueError(f"unknown command {op}")
        tree.save(g)
        return msg

    def _run(self, rid: str, max_jobs: int, deadline: float):
        s = self.cfg.search
        tree = self.tree(rid)
        run = self.runs.get(rid)
        streams = operations.Streams(self, rid)
        for c in self.commands.find({"run": rid, "status": "pending", "op": {"$in": ["pause", "stop"]}}):
            self.commands.update(c["id"], status="done")  # left over from before this start
        self.db.execute("DELETE FROM kv WHERE ns=?", (f"live:{rid}",))  # telemetry of tasks that died with a driver
        self.runs.update(rid, status="running")
        seen = {}
        reuse = bool(self.cfg["library"]["reuse"]) and not run.get("fresh")
        self.emit(rid, "run_started", f"run {rid}: {' '.join(tree.root['statement'].split())[:120]}")

        batches: dict[str, dict] = {}  # batch id -> {action, waiting, results}
        busy: set[str] = set()
        started = 0
        status = "paused"
        pausing = False
        try:
            while True:
                control = self.apply_commands(tree)
                if control == "stop":
                    self.emit(rid, "stopped", "stopped by operator; in-flight tasks are abandoned")
                    break
                if control == "pause" and not pausing:
                    pausing = True
                    self.emit(rid, "pausing", "pausing: no new tasks; waiting for tasks in flight")
                timed_out = time.monotonic() > deadline
                spent = pausing or started >= max_jobs or timed_out
                if pausing or timed_out:
                    for task in list(streams.ready.values()):
                        current = self.attempts.get(task.id)
                        if timed_out or current["phase"].startswith("waiting_"):
                            streams.ready.pop(task.id)
                            batches[task.batch]["waiting"] -= 1
                            self.attempts.update(task.id, status="parked")
                if spent:
                    # Fold partial batches before pausing. Unstarted explorations
                    # and missing referees are still eligible on resume.
                    for key, b in list(batches.items()):
                        if not b["waiting"]:
                            del batches[key]
                            busy.discard(b["action"].node)
                            if b["results"]:
                                self.apply(tree, b["action"], b["results"])
                self.consult(tree, reuse)
                for event, doc in tree.evaluate(busy):
                    self.on_change(tree, event, doc)
                self.publish(tree)
                self.research.sync(tree, self.vfs, seen)
                root = tree.root
                if root["status"] != OPEN:
                    status = {PROVED: "proved", REFUTED: "refuted", DEAD: "failed"}[root["status"]]
                    break
                # A tick admits individual jobs. A multi-job action keeps its node
                # reserved until all its results can be folded together.
                slots = min(tree.capacity - sum(b["waiting"] for b in batches.values()), max_jobs - started)
                if not spent and slots > 0:
                    reserved = sum(len(b["queue"]) for b in batches.values())
                    for a in tree.select(max(0, slots - reserved), busy):
                        if reserved >= slots:
                            break
                        jobs = self.make_jobs(tree, a)
                        busy.add(a.node)
                        batches[jobs[0].batch] = {"action": a, "waiting": 0, "queue": jobs, "results": []}
                        reserved += len(jobs)
                    for b in batches.values():
                        a = b["action"]
                        while slots and b["queue"]:
                            j = b["queue"].pop(0)
                            slots -= 1
                            b["waiting"] += 1
                            started += 1
                            streams.admit(j, a.node)
                            self.emit(rid, "job_started", f"{j.kind:<7} {a.node} -> {j.model}"
                                      + (f" ({j.effort})" if j.effort else ""), job=j.id)
                    self.db.kv(f"live:{rid}").set("queued", [
                        {"id": j.id, "goal": j.goal, "node": b["action"].node,
                         "kind": j.kind, "model": j.model, "ref": j.ref}
                        for b in batches.values() for j in b["queue"]])
                if not batches:
                    if pausing:
                        self.emit(rid, "paused", "paused by operator")
                    elif spent:
                        self.emit(rid, "budget", "budget spent; resume the run to continue")
                    else:  # nothing running and nothing to do: evaluate() will settle the root
                        status = "failed"
                    break
                until = time.monotonic() + .5
                r = streams.poll()
                while r is None and time.monotonic() < until:
                    yield streams
                    r = streams.poll()
                if r is None:
                    continue
                run["jobs"] += 1
                for k in ("input", "output"):
                    run["tokens"][k] += r.usage.get(k, 0)
                self.runs.update(rid, jobs=run["jobs"], tokens=run["tokens"])
                self.attempts.update(r.job.id, status="done" if r.result else "failed", result=r.result, error=r.error,
                                     delivery=None,
                                     out_tree=r.out_tree, transcript=r.transcript, usage=r.usage, steps=r.steps,
                                     seconds=round(r.seconds, 1), lean_ok=r.lean_ok, lean_log=r.lean_log)
                self.emit(rid, "job_done", f"{r.job.kind:<7} {batches[r.job.batch]['action'].node} <- {r.job.model} "
                          f"({r.steps} steps, {r.seconds:.0f}s): {self.brief(r)}", job=r.job.id)
                b = batches[r.job.batch]
                transient = (r.error or "").startswith(("model error:", "harness error:", "task timed out"))
                if (transient and not r.result and r.job.kind not in ("verify", "glue")
                        and r.job.id not in b.get("retries", ()) and not pausing
                        and started < max_jobs and time.monotonic() < deadline):
                    retry = replace(r.job, id=new_id("a"))
                    b.setdefault("retries", set()).add(retry.id)
                    b["queue"].append(retry)
                    self.attempts.update(r.job.id, replacement=retry.id)
                    self.emit(rid, "worker_retry", f"Retrying {r.job.id} with a fresh worker", job=retry.id)
                elif r.job.kind == "explore":
                    # Share each finding while its siblings are still working.
                    self.apply(tree, b["action"], [r])
                else:
                    b["results"].append(r)
                b["waiting"] -= 1
                if not b["waiting"] and not b["queue"]:
                    del batches[r.job.batch]
                    busy.discard(b["action"].node)
                    if b["results"]:
                        self.apply(tree, b["action"], b["results"])
        except KeyboardInterrupt:
            self.emit(rid, "interrupted", "interrupted; resume the run to continue")
        finally:
            self.db.kv(f"live:{rid}").delete("queued")
            # Tasks still in flight are abandoned: their threads are daemons and
            # their jails die with this process.
            for b in batches.values():
                self.emit(rid, "job_abandoned", f"abandoned in-flight {b['action'].kind} on {b['action'].node}")
            for stale in self.attempts.find({"run": rid, "status": "running"}):
                self.attempts.update(stale["id"], status="aborted")
            shutil.rmtree(self.jail_root, ignore_errors=True)
        self.runs.update(rid, status=status, finished=time.time())
        label = "ACCEPTED" if status == "proved" and tree.requirement == "empirical" else status.upper()
        self.emit(rid, "run_" + status, f"run {rid} {label}"
                  + (f" (trust: {tree.trust()})" if status == "proved" else ""))
        return status

    @staticmethod
    def brief(r: JobResult) -> str:
        if not r.result:
            return "FAILED " + (r.error or "").splitlines()[0][:120]
        res = r.result
        if "outcome" in res:
            if r.job.requirement == "empirical" and res["outcome"] == "proved":
                return "empirical result"
            return res["outcome"]
        if "verdict" in res:
            return res["verdict"]
        if "decision" in res:
            n = len(res.get("strategies") or []) if res["decision"] == "decompose" else len(res.get("explorations") or [])
            return res["decision"] + (f" ({n})" if res["decision"] != "direct" else "")
        return "findings reported"

    def on_change(self, tree: Tree, event: str, doc: dict) -> None:
        rid = tree.run
        if event == "strategy_dead":
            g = tree.goals[doc["goal"]]
            self.note(g, "failed_strategy", f"Strategy \"{doc['title']}\" ({doc['outline']}) failed: {doc['why_dead']}")
            tree.save(g)
            self.emit(rid, event, f"  strategy {doc['id']} is dead: {doc['why_dead'][:140]}")
        elif event == "strategy_proved":
            self.emit(rid, event, f"  strategy {doc['id']} complete: all subgoals accepted")
        elif event == "goal_proved":
            self.emit(rid, event, f"  {doc['id']} settled by strategy {doc['proof']['strategy']}")
        elif event == "goal_dead":
            self.emit(rid, event, f"  {doc['id']} abandoned: every option exhausted")

"""Roles: what each kind of worker is told, what it may see, what it must return.

Four roles, five task kinds:
  prover    prove      settle one goal directly: proof, counterexample, or "stuck"
  planner   plan       the orchestrator: split a goal into subgoals, order explorations, or delegate it whole
  explorer  explore    a sub-agent on one ideation / experiment question; reports findings, proves nothing
  verifier  verify     referee a candidate proof or counterexample
            glue       referee a strategy's argument that its subgoals imply the goal

A worker's entire view of the project is the files placed in its /work:
GOAL.md plus whatever the builders below grant.  It never sees other workers'
reasoning, other goals, or who wrote what.
"""

from __future__ import annotations

from .store.vfs import VFS

# ---------------------------------------------------------------- prompts
COMMON = """You are one worker inside a system that works on hard problems. Most are mathematical (prove or
refute a statement, including open problems), but a goal may be any problem that can be settled with the tools
here: an analysis, an algorithm or program, a design, a computation, a reasoned answer to a question.
You work alone in a private sandbox. Your task is described in /work/GOAL.md; read it first.

Tools: shell (bash in /work, no network), write_file, read_file, and submit (call it last, exactly once).
{software}
Use the sandbox freely to experiment: compute small cases, search for counterexamples, check algebra, run code.
Experiments guide and sanity-check an argument; they do not replace it.

Reading the goal:
- A goal may be stated informally or by name ("prove the Riemann hypothesis", "find a faster algorithm for
  X"). Fix its precise meaning before working: for a named problem, the standard statement; otherwise the most
  natural reading. State that interpretation explicitly at the top of whatever you write. Settling a weaker,
  narrower or different reading does not settle the goal.
- If the goal is a claim, it is settled by a proof or a refutation. If it is a task, it is settled by a
  deliverable that demonstrably does what was asked (or by a demonstration that it cannot be done).

Standards:
- Rigor over optimism. Every claim must follow from definitions, earlier steps, the facts listed under
  "You may assume" in GOAL.md, a standard named result whose hypotheses you check explicitly, or evidence
  you produced in the sandbox and that others can reproduce.
- Never write "clearly", "obviously" or "similarly" in place of an argument.
- Be honest about what you did not establish. A wrong claim of success wastes far more than an honest
  "stuck"; a famous open problem will not fall to a short argument, and claiming so helps nobody.
"""

PROVER = COMMON + """
ROLE: PROVER. Settle the goal in GOAL.md. First form a view: if it is a claim, test whether you believe it;
if it is a task, work out what would count as done. Then one of:

1. outcome "proved": the goal is settled. Write the complete result to /work/proof.md (Markdown with LaTeX).
   For a claim this is a self-contained rigorous proof. For a task it is the solution itself: the answer or
   deliverable (put code and data in /work/artifacts/ and say how to run them), followed by the evidence that
   it meets every part of the goal. Independent referees who see only GOAL.md, this file and artifacts/
   will try to break it.
2. outcome "refuted": the goal is false or impossible as stated. Write an explicit counterexample or
   impossibility argument, fully verified, to /work/counterexample.md.
3. outcome "stuck": you could not settle it. In `insights` record what is worth keeping: approaches tried and
   exactly where each breaks, partial results you fully established, and how the goal might be split up.

If notes/ exists it holds material about this same goal: hints from the project lead and findings from
exploratory sub-agents (weigh both seriously, but verify them: findings are unrefereed), a rejected attempt
and the referees' objections, and what the library of earlier runs holds on this statement or a nearly
identical one (earlier failures, or a proof to adapt; check that it fits THIS goal). Repair a rejected attempt
if its idea is sound; otherwise take a different route.
Put supporting scripts in /work/artifacts/ so referees can rerun them.
{formal}"""

PROVER_FORMAL = """
This goal has a formal Lean 4 statement (see GOAL.md). Also write /work/Proof.lean defining exactly
    theorem overmind_goal : <the formal statement> := ...
The harness will check it with the Lean kernel; a kernel-checked proof settles the goal outright.
The harness elaborates the formal statement itself, directly after your `import` lines and before any of
your code, so your imports must suffice to state it and nothing you define can alter its meaning.
Check your file first with `lean Proof.lean`. No `sorry`, no new axioms.
"""

VERIFIER = COMMON + """
ROLE: REFEREE. /work/{artifact} is a proposed {what} for the goal in GOAL.md. You did not write it.
Assume it may contain subtle errors and try hard to find them:
- Check every step. Where a step makes a concrete claim, test it on examples in the sandbox.
- Check that what is established is exactly the goal: the right interpretation of an informally stated goal,
  the same quantifiers, no extra hypotheses, no special case passed off as the general one, no part of a
  task left undone. Check edge cases (zero, empty, equality, small n, unusual inputs).
- Check every cited result is real and that its hypotheses hold where it is applied.
- Check nothing is circular and that nothing beyond GOAL.md's "You may assume" list is taken for granted.
- Rerun anything in artifacts/ that the argument relies on; do not trust reported outputs. For a deliverable,
  exercise it yourself with your own tests, not only the author's.
- Be especially sceptical of a short settlement of a famous open problem: find the step that carries the
  whole difficulty and check it hardest.

Verdict:
- "accept" only if a careful expert would regard it as complete and correct. Presentation problems, and
  gaps you can close yourself in a line or two, are "minor" issues and do not block acceptance.
- "reject" otherwise. Mark a step that is wrong as "fatal" and a missing argument as "gap".
For each issue say where it is and why, precisely enough for the author to act on it.
"""

PLANNING_TASK = """
ROLE: ORCHESTRATOR. You direct the attack on the goal in GOAL.md. You do not prove it yourself: you decide how
the work is divided among sub-agents (other models, each alone in its own sandbox) and you are called again
when their results are in. notes/, if present, holds what is known so far: findings from explorations you
ordered, failed proof attempts with referees' objections, and strategies that already died (do not repeat them).

Your default is to SPLIT. A hard goal handed whole to one worker is usually wasted effort; the same goal cut
into the right pieces is often routine. If the goal is stated informally or by name, part of your job is to
make it precise: whatever the goal says, every subgoal and exploration question you write must be exact and
self-contained. For an open or very hard problem, be realistic: prefer explorations and intermediate results
that are genuinely within reach and genuinely advance the goal over a "decomposition" that merely restates
the difficulty. Choose one decision:

{explore}"decompose" - commit to up to {k} genuinely different strategies. Each is
  - subgoals: 1 to 5 parts (lemmas for a claim; components or sub-tasks for a task). Each goes to a separate sub-agent who sees ONLY that statement, its `context`,
    and the statements of the earlier subgoals you list in `uses` (1-based positions). So each statement must
    be precise and self-contained: define every object, state every quantifier and hypothesis.
  - glue: a complete rigorous argument that the goal is settled once the subgoals are (for a task: how the
    parts are assembled into the deliverable, and why the result then meets the goal). It is refereed before anyone works on
    the subgoals, so a sketch will be rejected.
  Work backwards from the goal and find the crux. Consider generalising, specialising, strengthening an
  induction hypothesis, introducing an auxiliary object, or reducing to a known theorem. Offer strategies of
  different kinds, so that one failing says little about the others.

"direct" - only if the goal is routine enough that one competent worker will finish it in a single sitting.
  Say why in `analysis`.

Requirements for a decomposition:
- Every subgoal must be TRUE. Test each one in the sandbox on small cases before proposing it.
- Every subgoal must be strictly easier than the goal, and none may restate it.
- Put the difficulty where it belongs: the glue should be routine and the subgoals should carry the content.
- Rate each subgoal's difficulty 1 (routine) to 10 (research-level) and your confidence in the strategy.
"""

ORCHESTRATOR = COMMON + PLANNING_TASK

ORCHESTRATOR_EXPLORE = """"explore" - you do not yet know enough to commit to a decomposition. Order up to {n} exploration subtasks,
  run in parallel by independent sub-agents; their findings come back to you in notes/ and you decide again.
  Use this freely for ideation and evidence, for example:
    ideation             "Propose five substantially different proof approaches; for each, the key lemma it
                          needs and the most likely point of failure."
    computation          "Tabulate f(n) for n up to 200 and look for a closed form or recurrence."
    counterexample_search "Search exhaustively for a counterexample among graphs with at most 8 vertices."
    lemma_test           "Is it true that ...? Test it, and report the smallest failure or the pattern."
  Make each question specific and self-contained, and make the questions DIFFERENT from each other: several
  sub-agents asked the same thing is waste, several asked complementary things is the point.

"""

EXPLORER = COMMON + """
ROLE: EXPLORER. You are a sub-agent on an exploration subtask. GOAL.md states the goal the project is working
towards and, under "Your assignment", the one question you are to investigate. You are NOT asked to prove
the goal. Investigate the question and report what you find; the orchestrator will use it to plan.

Write your report to /work/findings.md. Make it useful to someone deciding how to split the proof:
- Lead with the answer or the most important finding.
- Give the evidence: data, tables, the scripts that produced them (keep scripts in /work/artifacts/).
- State any conjecture or candidate lemma PRECISELY, and say how far you tested it.
- Label every claim as one of: proved (with the argument), tested (say on what range), or speculative.
- Record dead ends and why they fail; that saves others from repeating them.
For an ideation assignment, favour breadth and distinctness over polish.
"""

# ---------------------------------------------------------------- schemas
PROVE_SCHEMA = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["proved", "refuted", "stuck"]},
        "summary": {"type": "string", "minLength": 1, "description": "two or three sentences"},
        "insights": {"type": "string", "description": "for 'stuck': what was learned"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["outcome", "summary"],
}

VERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["accept", "reject"]},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["fatal", "gap", "minor"]},
                    "where": {"type": "string"},
                    "description": {"type": "string", "minLength": 1},
                },
                "required": ["severity", "description"],
            },
        },
        "summary": {"type": "string", "minLength": 1},
    },
    "required": ["verdict", "issues", "summary"],
}


EXPLORE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "minLength": 1, "description": "the answer or main finding, in a few sentences"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["summary"],
}

EXPLORATION_KINDS = ["ideation", "computation", "counterexample_search", "lemma_test", "other"]


def plan_schema(k: int, explorations: int = 0) -> dict:
    """What an orchestrator submits.  `explorations` = how many exploration
    subtasks it may order (0 removes the "explore" decision)."""
    decisions = (["explore"] if explorations else []) + ["decompose", "direct"]
    return {
        "type": "object",
        "properties": {
            "analysis": {"type": "string", "minLength": 1, "description": "what makes the goal hard; the crux; why this decision"},
            "decision": {"type": "string", "enum": decisions},
            "explorations": {
                "type": "array", "maxItems": max(explorations, 0),
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": EXPLORATION_KINDS},
                        "question": {"type": "string", "minLength": 1},
                    },
                    "required": ["kind", "question"],
                },
            },
            "strategies": {
                "type": "array", "maxItems": k,
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "minLength": 1},
                        "outline": {"type": "string"},
                        "subgoals": {
                            "type": "array", "minItems": 1, "maxItems": 5,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "statement": {"type": "string", "minLength": 1},
                                    "context": {"type": "string"},
                                    "difficulty": {"type": "integer", "minimum": 1, "maximum": 10},
                                    "uses": {"type": "array", "items": {"type": "integer"}},
                                },
                                "required": ["statement", "difficulty"],
                            },
                        },
                        "glue": {"type": "string", "minLength": 1},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["title", "subgoals", "glue"],
                },
            },
        },
        "required": ["analysis", "decision"],
    }


def plan_check(result: dict, jail) -> str | None:
    if result["decision"] == "decompose" and not result.get("strategies"):
        return "decision is 'decompose' but `strategies` is empty."
    if result["decision"] == "explore" and not result.get("explorations"):
        return "decision is 'explore' but `explorations` is empty."
    return None


def explore_check(result: dict, jail) -> str | None:
    return None if _exists(jail, "findings.md") else "Write your report to /work/findings.md before submitting."


# ---------------------------------------------------------------- submit checks
def _exists(jail, name: str) -> bool:
    p = jail.work / name
    return p.is_file() and not p.is_symlink() and p.stat().st_size > 0


def prove_check(formal: bool):
    def check(result: dict, jail) -> str | None:
        if result["outcome"] == "proved" and not (_exists(jail, "proof.md") or (formal and _exists(jail, "Proof.lean"))):
            return "outcome is 'proved' but /work/proof.md is missing or empty. Write the full proof there."
        if result["outcome"] == "refuted" and not _exists(jail, "counterexample.md"):
            return "outcome is 'refuted' but /work/counterexample.md is missing or empty."
        if result["outcome"] == "stuck" and not result.get("insights", "").strip():
            return "outcome is 'stuck': fill in `insights` with what you learned."
        return None

    return check


def verify_check(result: dict, jail) -> str | None:
    if result["verdict"] == "reject" and not any(i["severity"] != "minor" for i in result["issues"]):
        return "verdict is 'reject' but no issue is marked 'fatal' or 'gap'. List the blocking issue, or accept."
    return None


# ---------------------------------------------------------------- workspaces
def goal_md(statement: str, context: str, assumptions: list[str], formal: str | None, heading: str = "Goal") -> str:
    parts = [f"# {heading}\n\n{statement.strip()}\n"]
    if context.strip():
        parts.append(f"## Context and definitions\n\n{context.strip()}\n")
    if formal:
        parts.append(f"## Formal statement (Lean 4)\n\n```lean\n{formal.strip()}\n```\n")
    if assumptions:
        items = "\n".join(f"{i}. {a.strip()}" for i, a in enumerate(assumptions, 1))
        parts.append("## You may assume\n\nThese statements are established; use them freely, citing them by "
                     f"number.\n\n{items}\n")
    return "\n".join(parts)


def _notes(vfs: VFS, tree: str, goal: dict, kinds: tuple[str, ...]) -> str:
    notes = [n for n in goal["notes"] if n["kind"] in kinds]
    if notes:
        body = "\n\n".join(f"## {n['kind'].replace('_', ' ').title()} {i}\n\n{n['text']}" for i, n in enumerate(notes, 1))
        tree = vfs.write(tree, "notes/learned.md", "# Notes from earlier work on this goal\n\n" + body + "\n")
    return tree


def prove_workspace(vfs: VFS, goal: dict) -> str:
    t = vfs.write(vfs.empty(), "GOAL.md", goal_md(goal["statement"], goal["context"], goal["assumptions"], goal["formal"]))
    t = _notes(vfs, t, goal, ("hint", "finding", "review", "insight", "library"))
    if goal["last_proof"]:
        t = vfs.write(t, "notes/rejected_proof.md", goal["last_proof"])
    return t


def plan_workspace(vfs: VFS, goal: dict) -> str:
    t = vfs.write(vfs.empty(), "GOAL.md", goal_md(goal["statement"], goal["context"], goal["assumptions"], goal["formal"]))
    return _notes(vfs, t, goal, ("hint", "finding", "review", "insight", "library", "failed_strategy"))


def explore_workspace(vfs: VFS, goal: dict, exploration: dict) -> str:
    """An explorer sees the goal, the hints and earlier findings on it, and its one question."""
    md = goal_md(goal["statement"], goal["context"], goal["assumptions"], goal["formal"], "Goal the project is working towards")
    md += f"\n## Your assignment ({exploration['kind'].replace('_', ' ')})\n\n{exploration['question'].strip()}\n"
    return _notes(vfs, vfs.write(vfs.empty(), "GOAL.md", md), goal, ("hint", "finding"))


def verify_workspace(vfs: VFS, goal: dict) -> str:
    """Referees get the claim, the candidate text and the author's artifacts/ --
    not the author's scratch files, transcript or identity."""
    cand = goal["candidate"]
    refutation = cand["kind"] == "refutation"
    heading = "Claim under review" if not refutation else "Statement claimed to be FALSE"
    t = vfs.write(vfs.empty(), "GOAL.md", goal_md(goal["statement"], goal["context"], goal["assumptions"], goal["formal"], heading))
    t = vfs.write(t, "counterexample.md" if refutation else "proof.md", cand["text"])
    artifacts = vfs.subtree(cand["tree"], "artifacts") if cand.get("tree") else None
    return vfs.mount(t, "artifacts", artifacts) if artifacts else t


def glue_workspace(vfs: VFS, goal: dict, strategy: dict, subgoal_statements: list[str]) -> str:
    md = goal_md(goal["statement"], goal["context"], goal["assumptions"] + subgoal_statements, None, "Claim under review")
    t = vfs.write(vfs.empty(), "GOAL.md", md)
    return vfs.write(t, "proof.md", strategy["glue"])


def software_blurb(toolchains: dict) -> str:
    docs = [f"- {tc['doc']}" for tc in toolchains.values() if tc.get("doc")]
    return "Software in the sandbox: python3 (standard library)" + (
        " and:\n" + "\n".join(docs) + "\n" if docs else ".\n")


def render_issues(verdicts: list[dict]) -> str:
    out = []
    for n, v in enumerate(verdicts, 1):
        out.append(f"Referee {n}: {v['verdict'].upper()}. {v['summary']}")
        for i in v.get("issues", []):
            where = f" ({i['where']})" if i.get("where") else ""
            out.append(f"- [{i['severity']}]{where} {i['description']}")
    return "\n".join(out)

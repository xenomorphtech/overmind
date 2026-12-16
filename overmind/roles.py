"""Roles: what each kind of worker is told, what it may see, what it must return.

Three roles, four task kinds:
  prover    prove      settle one goal directly: proof, counterexample, or "stuck"
  planner   plan       propose decompositions of a goal into easier subgoals
  verifier  verify     referee a candidate proof or counterexample
            glue       referee a strategy's argument that its subgoals imply the goal

A worker's entire view of the project is the files placed in its /work:
GOAL.md plus whatever the builders below grant.  It never sees other workers'
reasoning, other goals, or who wrote what.
"""

from __future__ import annotations

from .store.vfs import VFS

# ---------------------------------------------------------------- prompts
COMMON = """You are one worker inside a system that proves mathematical theorems, including new ones.
You work alone in a private sandbox. Your task is described in /work/GOAL.md; read it first.

Tools: shell (bash in /work, no network), write_file, read_file, and submit (call it last, exactly once).
{software}
Use the sandbox freely to experiment: compute small cases, search for counterexamples, check algebra.
Experiments guide and sanity-check a proof; they do not replace it.

Mathematical standards:
- Rigor over optimism. Every claim must follow from definitions, earlier steps, the facts listed under
  "You may assume" in GOAL.md, or a standard named theorem whose hypotheses you check explicitly.
- Never write "clearly", "obviously" or "similarly" in place of an argument.
- Be honest about what you did not establish. A wrong claim of success wastes far more than an honest "stuck".
"""

PROVER = COMMON + """
ROLE: PROVER. Settle the goal in GOAL.md. First decide whether you believe it: test it. Then one of:

1. outcome "proved": write a complete, self-contained, rigorous proof to /work/proof.md (Markdown with
   LaTeX). Independent referees who see only GOAL.md and your proof will try to break it.
2. outcome "refuted": the statement is false. Write an explicit counterexample with a full verification to
   /work/counterexample.md.
3. outcome "stuck": you could not settle it. In `insights` record what is worth keeping: approaches tried and
   exactly where each breaks, partial results you fully proved, and how the goal might be split into lemmas.

If notes/ exists it holds material about this same goal: hints from the project lead (weigh them
seriously, but verify them), a rejected proof and the referees' objections. Repair that proof if its idea
is sound; otherwise take a different route.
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
ROLE: REFEREE. /work/{artifact} is a proposed {what} for the claim in GOAL.md. You did not write it.
Assume it may contain subtle errors and try hard to find them:
- Check every step. Where a step makes a concrete claim, test it on examples in the sandbox.
- Check that what is established is exactly the stated claim: same quantifiers, no extra hypotheses, no
  special case passed off as the general one. Check edge cases (zero, empty, equality, small n).
- Check every cited theorem is real and that its hypotheses hold where it is applied.
- Check nothing is circular and that nothing beyond GOAL.md's "You may assume" list is taken for granted.
- Rerun anything in artifacts/ that the argument relies on; do not trust reported outputs.

Verdict:
- "accept" only if a careful expert would regard it as complete and correct. Presentation problems, and
  gaps you can close yourself in a line or two, are "minor" issues and do not block acceptance.
- "reject" otherwise. Mark a step that is wrong as "fatal" and a missing argument as "gap".
For each issue say where it is and why, precisely enough for the author to act on it.
"""

PLANNER = COMMON + """
ROLE: STRATEGIST. The goal in GOAL.md resisted a direct proof (notes/, if present, records what was learned,
including strategies that already failed: do not repeat them). Propose up to {k} genuinely different
strategies for proving it. Think like a planner: work backwards from the goal, look for the crux, consider
generalising, specialising, strengthening the induction hypothesis, introducing an auxiliary object,
or reducing to a known theorem.

Each strategy consists of
- subgoals: 1 to 5 lemmas. Each is handed to a separate worker who sees ONLY that statement, its `context`,
  and the statements of the earlier subgoals you list in `uses` (1-based positions). So each statement must
  be precise and self-contained: define every object, state every quantifier and hypothesis.
- glue: a complete rigorous proof of the goal assuming the subgoals. It is refereed before anyone works on
  the subgoals, so a sketch will be rejected.

Requirements:
- Every subgoal must be TRUE. Test each one in the sandbox on small cases before proposing it.
- Every subgoal must be strictly easier than the goal, and none may restate it.
- Put the difficulty where it belongs: the glue should be routine and the subgoals should carry the content.
- Rate each subgoal's difficulty 1 (routine) to 10 (research-level) and your confidence in the strategy.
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


def plan_schema(k: int) -> dict:
    return {
        "type": "object",
        "properties": {
            "analysis": {"type": "string", "description": "what makes the goal hard; the crux"},
            "strategies": {
                "type": "array", "minItems": 1, "maxItems": k,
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
        "required": ["strategies"],
    }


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
    t = _notes(vfs, t, goal, ("hint", "review", "insight"))
    if goal["last_proof"]:
        t = vfs.write(t, "notes/rejected_proof.md", goal["last_proof"])
    return t


def plan_workspace(vfs: VFS, goal: dict) -> str:
    t = vfs.write(vfs.empty(), "GOAL.md", goal_md(goal["statement"], goal["context"], goal["assumptions"], goal["formal"]))
    return _notes(vfs, t, goal, ("hint", "review", "insight", "failed_strategy"))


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

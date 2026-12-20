"""Fold a settled goal tree into a single written proof (Markdown)."""

from __future__ import annotations

from .tree import PROVED, REFUTED, Tree


def report(tree: Tree) -> str:
    if tree.requirement == "empirical":
        return empirical_report(tree)
    root = tree.root
    out = ["# Goal\n", root["statement"].strip(), ""]
    if root["context"].strip():
        out += ["**Context.** " + root["context"].strip(), ""]
    if root["status"] == REFUTED:
        r = root["refutation"]
        out += [f"**Status: refuted** (counterexample by `{r['author']}`, confirmed by "
                f"{', '.join(f'`{m}`' for m in r['referees'])}).", "", r["text"].strip(), ""]
        return "\n".join(out)
    if root["status"] != PROVED:
        out += [f"**Status: {root['status']}.** Not settled yet. Current tree:", "", "```", tree.render(), "```", ""]
        return "\n".join(out)

    trust = tree.trust()
    out += [{"formal": "**Status: settled, checked by the Lean kernel.**",
             "reviewed": "**Status: settled, accepted by independent model referees.** No part below has "
                         "been checked by a human; steps not marked as Lean-checked rest on model review."}[trust], ""]
    out.append(writeup(tree, root["id"]))
    return "\n".join(out)


def writeup(tree: Tree, gid: str, depth: int = 1) -> str:
    """The proof of one proved goal as Markdown: the parts it was split into, in
    order, then the argument that settles the goal itself."""
    top = gid
    out: list[str] = []
    labels: dict[str, str] = {}

    def label(gid: str) -> str:
        if gid not in labels:
            labels[gid] = "Goal" if gid == top else f"Part {len(labels)}"
        return labels[gid]

    label(top)
    written: set[str] = set()

    def write(gid: str, depth: int) -> None:
        g = tree.goals[gid]
        if gid in written:
            return
        written.add(gid)
        p = g["proof"]
        if p["via"] == "strategy":
            s = tree.strats[p["strategy"]]
            for c in s["subgoals"]:
                label(c)
            for c in s["subgoals"]:
                write(c, depth + 1)
        if gid != top:
            out.append(f"{'#' * min(6, depth + 1)} {label(gid)}\n")
            out.append(g["statement"].strip() + "\n")
            if g["assumptions"]:
                out.append("*Assuming:* " + "; ".join(a.strip() for a in g["assumptions"]) + "\n")
        else:
            out.append(f"{'#' * min(6, depth + 1)} The goal\n")
        if p["via"] == "strategy":
            refs = ", ".join(label(c) for c in s["subgoals"])
            out.append(f"*Settled from {refs}* (strategy \"{s['title']}\" by `{s['author']}`; reviewed).\n")
            out.append(s["glue"].strip() + " ∎\n")
        else:
            checked = "Lean kernel" if p["trust"] == "formal" else ", ".join(f"`{m}`" for m in p["referees"])
            reused = "; taken from the library" if p.get("library") else ""
            out.append(f"*Proof or solution* (by `{p['author']}`; checked by {checked}{reused}).\n")
            if p.get("text"):
                out.append(p["text"].strip() + " ∎\n")
            if p.get("lean"):
                out.append(f"```lean\n{p['lean'].strip()}\n```\n")

    write(top, depth)
    return "\n".join(out)

def empirical_report(tree: Tree) -> str:
    """Present only the accepted route, with provenance and no theorem claim."""
    root = tree.root
    lines = ["# Empirical result", root["statement"], root["context"]]
    if root["status"] != PROVED:
        lines += ["No accepted result yet.", "```\n" + tree.render() + "\n```"]
        for note in root["notes"]:
            if note["kind"] in ("insight", "finding"):
                lines += ["### Unreviewed finding", note["text"]]
    else:
        lines.append("Accepted by model reviewers within the documented scope.")
        seen = set()

        def visit(goal):
            if goal["id"] in seen:
                return
            seen.add(goal["id"])
            proof = goal["proof"]
            if proof["via"] == "strategy":
                strategy = tree.strats[proof["strategy"]]
                for child in strategy["subgoals"]:
                    visit(tree.goals[child])
                lines.extend(["## " + strategy["title"], strategy["glue"]])
            else:
                if goal != root:
                    lines.append("## " + goal["statement"])
                lines.extend([proof["text"], "Reviewed by " + ", ".join(proof["referees"])])

        visit(root)
    return "\n\n".join(line.strip() for line in lines if line.strip()) + "\n"

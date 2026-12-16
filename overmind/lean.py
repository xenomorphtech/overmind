"""Mechanical proof checking with the Lean 4 kernel.

The harness never trusts a model's claim that its Lean file compiles.  It builds
its own file around the model's source and runs Lean in a fresh jail:

    <imports hoisted from the model's file>
    def OvermindGoal_<nonce> : Prop := <the goal's formal statement>
    <the model's source, which must define `theorem overmind_goal`>
    theorem overmind_check_<nonce> : _root_.OvermindGoal_<nonce> := _root_.overmind_goal
    #print axioms overmind_check_<nonce>

The goal is elaborated *before* any model-written code, so notation, instances
or macros defined by the model cannot change what is being proved, and the
random nonce stops the model from forging the axiom report.  The proof passes
only if Lean exits cleanly and the theorem rests on nothing beyond Lean's three
standard axioms.
"""

from __future__ import annotations

import re
import secrets

from .sandbox import Jail

ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
BANNED = re.compile(r"\b(sorry|admit|axiom|unsafe|implemented_by|extern|run_cmd|run_elab|run_meta|initialize)\b")


def build_check_file(source: str, prop: str, nonce: str) -> str:
    imports, body, in_header = [], [], True
    for line in source.splitlines():
        stripped = line.strip()
        if in_header and (stripped.startswith("import ") or not stripped or stripped.startswith("--")):
            if stripped.startswith("import "):
                imports.append(stripped)
            continue
        in_header = False
        body.append(line)
    return "\n".join(
        imports
        + ["", f"def OvermindGoal_{nonce} : Prop :=", f"  {prop}", ""]
        + body
        + ["", f"theorem overmind_check_{nonce} : _root_.OvermindGoal_{nonce} := _root_.overmind_goal",
           f"#print axioms overmind_check_{nonce}", ""]
    )


def check(jail: Jail, source: str, prop: str, timeout: int = 600) -> tuple[bool, str]:
    """Return (passed, log).  `jail` must be fresh and have a Lean toolchain."""
    bad = BANNED.search(re.sub(r"--.*", "", source))
    if bad:
        return False, f"forbidden token in Lean source: {bad.group(0)}"
    if not re.search(r"\b(theorem|lemma)\s+overmind_goal\b", source):
        return False, "Lean source does not define `theorem overmind_goal`"
    nonce = secrets.token_hex(6)
    (jail.work / "Check.lean").write_text(build_check_file(source, prop, nonce))
    r = jail.run(["lean", "Check.lean"], timeout=timeout)
    log = r.render(6000)
    if not r.ok:
        return False, log
    name = f"overmind_check_{nonce}"
    if f"'{name}' does not depend on any axioms" in r.stdout:
        return True, log
    m = re.search(rf"'{name}' depends on axioms:\s*\[([^\]]*)\]", r.stdout)
    if not m:
        return False, "could not find the axiom report in Lean's output\n" + log
    used = {a.strip() for a in m.group(1).replace("\n", " ").split(",") if a.strip()}
    extra = used - ALLOWED_AXIOMS
    return (not extra), (f"proof depends on non-standard axioms: {sorted(extra)}\n" if extra else "") + log

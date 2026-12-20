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

`fingerprint` gives a formal statement its identity for the library (see
library.py): two digests of the *elaborated* proposition, so that how it was
typed does not matter.

  exact   the term itself, ignoring binder names, binder kinds and metadata
  norm    the same after normalising: abbreviations unfolded (`>`, `≥`, `≠`),
          beta and zeta reduced, leading binders and hypotheses put in a
          canonical order, the two sides of `=`, `∧`, `∨`, `↔` ordered

Equal `exact` digests mean the same proposition, so a stored proof can be
re-checked against the new goal as it stands.  Equal `norm` digests mean
"equivalent by a routine rearrangement": a lead for a prover, never a proof.
Normalisation is best effort: it can miss an equivalence, which only costs a
cache miss.  Digests depend on the Lean and Mathlib versions, named by
`environment`.
"""

from __future__ import annotations

import hashlib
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


# ---------------------------------------------------------------- statement fingerprints
FINGERPRINT = r"""
namespace OvermindFP_NONCE
open Lean Meta

abbrev Dg := UInt64 × UInt64

def leaf (tag a b : UInt64) : Dg := (mixHash tag a, mixHash (mixHash b tag) 0x9e3779b97f4a7c15)

def mix (tag : UInt64) (xs : List Dg) : Dg :=
  xs.foldl (fun (a, b) (x, y) => (mixHash a x, mixHash (mixHash b y) 0x51ed270b0badc0de)) (leaf tag 1 2)

def dgName (n : Name) : Dg := leaf 11 (hash n) (hash n.toString)

def dgLevel (l : Level) : Dg := let l := l.normalize; leaf 12 (hash l) (hash (Level.succ l))

def dgLt (a b : Dg) : Bool := a.1 < b.1 || (a.1 == b.1 && a.2 < b.2)

structure St where
  dg : Std.HashMap Expr Dg := {}
  canon : Std.HashMap Expr Expr := {}

/-- Merkle digest of a term: binder names, binder kinds and metadata do not count. -/
partial def digest (e : Expr) : StateM St Dg := do
  if let some d := (← get).dg[e]? then return d
  let d ← match e with
    | .bvar i => pure (leaf 1 (hash i) (hash (i + 7919)))
    | .sort l => pure (mix 2 [dgLevel l])
    | .const n ls => pure (mix 3 (dgName n :: ls.map dgLevel))
    | .app f a => do pure (mix 4 [← digest f, ← digest a])
    | .lam _ t b _ => do pure (mix 5 [← digest t, ← digest b])
    | .forallE _ t b _ => do pure (mix 6 [← digest t, ← digest b])
    | .letE _ t v b _ => do pure (mix 7 [← digest t, ← digest v, ← digest b])
    | .lit (.natVal n) => pure (leaf 8 (hash n) (hash (n + 7919)))
    | .lit (.strVal s) => pure (leaf 9 (hash s) (hash (s ++ "!")))
    | .mdata _ b => digest b
    | .proj s i b => do pure (mix 10 [dgName s, leaf 1 (hash i) (hash (i + 7919)), ← digest b])
    | .fvar id => pure (mix 13 [dgName id.name])
    | .mvar id => pure (mix 14 [dgName id.name])
  modify fun s => { s with dg := s.dg.insert e d }
  return d

/-- Order the arguments of symmetric connectives by digest. -/
partial def canon (e : Expr) : StateM St Expr := do
  if let some r := (← get).canon[e]? then return r
  let r ← match e with
    | .app f a => do
        let e' := Expr.app (← canon f) (← canon a)
        let fn := e'.getAppFn
        let args := e'.getAppArgs
        let n := args.size
        let sym := fn.isConst && ((n == 2 && [``And, ``Or, ``Iff].contains fn.constName!) || (n == 3 && fn.constName! == ``Eq))
        if sym then
          let a := args[n - 2]!
          let b := args[n - 1]!
          if dgLt (← digest b) (← digest a) then
            pure (mkAppN fn ((args.set! (n - 2) b).set! (n - 1) a))
          else pure e'
        else pure e'
    | .lam n t b bi => do pure (.lam n (← canon t) (← canon b) bi)
    | .forallE n t b bi => do pure (.forallE n (← canon t) (← canon b) bi)
    | .letE n t v b nd => do pure (.letE n (← canon t) (← canon v) (← canon b) nd)
    | .mdata _ b => canon b
    | .proj s i b => do pure (.proj s i (← canon b))
    | _ => pure e
  modify fun s => { s with canon := s.canon.insert e r }
  return r

def run (x : StateM St α) : α := (x.run {}).1

/-- Reducible normal form of every subterm: unfolds `>`, `≥`, `≠` and other abbreviations, beta, zeta. -/
def reduceAll (e : Expr) : MetaM Expr :=
  Meta.transform e (pre := fun e => do
    let e' ← whnfR e
    if e' == e then return .continue else return .visit e')

/-- Free variables of `e` in order of first occurrence. -/
def firstOcc (e : Expr) : Array FVarId :=
  (go e |>.run (#[], ({} : Std.HashSet Expr))).2.1
where
  go (e : Expr) : StateM (Array FVarId × Std.HashSet Expr) Unit := do
    if !e.hasFVar || (← get).2.contains e then return
    modify fun (a, s) => (a, s.insert e)
    match e with
    | .fvar id => modify fun (a, s) => (if a.contains id then a else a.push id, s)
    | .app f a => go f; go a
    | .lam _ t b _ => go t; go b
    | .forallE _ t b _ => go t; go b
    | .letE _ t v b _ => go t; go v; go b
    | .mdata _ b => go b
    | .proj _ _ b => go b
    | _ => pure ()

/-- Reorder the leading binders and hypotheses canonically: variables in order of first
use in the conclusion, then the rest by the digest of their types. -/
def sortTelescope (e : Expr) : MetaM Expr :=
  forallTelescope e fun xs body => do
    let occ := firstOcc body
    let rank (x : Expr) : Nat := (occ.idxOf? x.fvarId!).getD occ.size
    let mut placed : Array Expr := #[]
    let mut rest := xs.toList
    while !rest.isEmpty do
      let mut best : Option (Nat × Dg × Expr) := none
      for x in rest do
        let t ← instantiateMVars (← inferType x)
        if rest.any (fun y => t.containsFVar y.fvarId!) then continue
        let key := (rank x, run (digest (t.abstract placed)))
        match best with
        | some (r, d, _) => if key.1 < r || (key.1 == r && dgLt key.2 d) then best := some (key.1, key.2, x)
        | none => best := some (key.1, key.2, x)
      let x := match best with
        | some (_, _, x) => x
        | none => rest.head!
      placed := placed.push x
      rest := rest.erase x
    mkForallFVars placed body

def hex (d : Dg) : String :=
  let h (n : UInt64) := let s := (Nat.toDigits 16 n.toNat); String.ofList (List.replicate (16 - s.length) '0' ++ s)
  h d.1 ++ h d.2

def fingerprint (declName : Name) (tag : String) : MetaM Unit := do
  let ci ← getConstInfo declName
  let e := ci.value!
  -- universe parameters are renamed in order of first occurrence
  let ps := (collectLevelParams {} e).params
  let e := e.instantiateLevelParams ps.toList (ps.toList.zipIdx.map fun (_, i) => Level.param (Name.mkSimple s!"u{i}"))
  let exact := hex (run (digest e))
  let norm ← try
      let n ← reduceAll e
      let n ← sortTelescope n.eta
      let n := run (canon n)
      pure (hex (run (digest n)))
    catch _ => pure "-"
  IO.println s!"{tag} exact={exact} norm={norm}"

end OvermindFP_NONCE
"""


def environment(jail: Jail) -> dict | None:
    """Identify the Lean environment a jail offers: the toolchain version and the
    git revision of every package on LEAN_PATH.  Returns {"id", "label"}, or None
    if the jail has no Lean."""
    r = jail.sh(r'''lean --version || exit 1
IFS=:
for p in $LEAN_PATH; do
  d=${p%/.lake/build/lib/lean}
  h=$(cat "$d/.git/HEAD" 2>/dev/null)
  case "$h" in "ref: "*) h=$(cat "$d/.git/${h#ref: }" 2>/dev/null);; esac
  echo "pkg $(basename "$d") $h"
done | sort''', timeout=60)
    if not r.ok or not r.stdout.strip():
        return None
    lines = r.stdout.strip().splitlines()
    version = re.search(r"version (\S+?),?(\s|$)", lines[0])
    label = "Lean " + (version.group(1) if version else "?")
    for line in lines[1:]:
        parts = line.split()
        if len(parts) == 3 and parts[1].lower() == "mathlib":
            label += f", Mathlib {parts[2][:10]}"
    return {"id": hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16], "label": label}


def fingerprint(jail: Jail, prop: str, timeout: int = 300) -> tuple[dict | None, str]:
    """Return ({"exact": hex, "norm": hex or None}, log) for a Lean proposition, or
    (None, log) if it does not elaborate.  `jail` must be fresh and have Lean.

    The statement is pasted into a Lean file, so a hostile one could print a
    digest of its choosing.  That buys nothing: a library hit is only ever a
    reason to run the kernel check against the real goal."""
    nonce = secrets.token_hex(6)
    body = "\n".join([
        "", f"def OvermindGoal_{nonce} : Prop :=", f"  {prop}", FINGERPRINT.replace("NONCE", nonce),
        "set_option maxHeartbeats 400000 in",
        f'#eval OvermindFP_{nonce}.fingerprint ``OvermindGoal_{nonce} "OVERMIND_FP_{nonce}"', ""])
    log = ""
    for imports in ("import Mathlib", "import Lean"):  # Mathlib if the toolchain has it
        (jail.work / "Fingerprint.lean").write_text(imports + "\n" + body)
        r = jail.run(["lean", "Fingerprint.lean"], timeout=timeout)
        log = r.render(3000)
        m = re.search(rf"OVERMIND_FP_{nonce} exact=([0-9a-f]{{32}}) norm=([0-9a-f]{{32}}|-)", r.stdout)
        if m and r.ok:
            return {"exact": m.group(1), "norm": None if m.group(2) == "-" else m.group(2)}, log
        if not re.search(r"unknown module prefix|object file .* does not exist|unknown package", r.stdout + r.stderr):
            break
    return None, log

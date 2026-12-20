"""The library: what is known about each statement, kept across runs.

A run's transposition table makes one node of a statement reached twice in that
run.  The library does the same between runs: every goal is looked up when it is
created and written back when it is settled, so a lemma proved for one problem
is not paid for again by the next, and a dead end is not walked twice.

Entries are content-addressed, in the manner of Unison's codebase: the key is a
hash of what the statement *is*, and names, runs and goals are metadata hung on
it.  For a theorem that means the statement only.  Whatever proves it is
interchangeable, so an entry keeps one proof, the most trusted it has seen.

Two kinds of key:

  text:<sha>   the goal as written: statement, context, assumptions and Lean
               text, whitespace-normalised.  Holds any outcome at the trust it
               was reached with (formal or reviewed).
  lean:<sha>   the elaborated Lean proposition (`lean.fingerprint`), under one
               Lean + Mathlib environment.  Holds kernel-checked proofs only.
               Each entry also carries the proposition's normalised digest, so
               rearrangements of one statement can be found (`similar`).

The library is a cache and is never trusted.  A stored Lean proof is run through
the kernel again against the goal in front of it; a reviewed result is reused at
the trust it was given and no higher; a statement that runs have both proved and
refuted on model review alone is marked disputed and settles nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from .store.docdb import DocDB

OPEN, PROVED, REFUTED = "open", "proved", "refuted"  # as in tree.py; an entry is never "dead"
TRUST = {"formal": 2, "reviewed": 1, None: 0}
MAX_ATTEMPTS = 50  # failed attempts remembered per entry, most recent kept


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def text_key(statement: str, context: str, assumptions: list[str], formal: str | None) -> str:
    """Unlike a run's transposition key this includes the context: within a run
    the definitions are shared, between runs the same words may mean other things."""
    blob = "\x00".join([_norm(statement), _norm(context), _norm(formal)] + sorted(_norm(a) for a in assumptions))
    return "text:" + hashlib.sha256(blob.encode()).hexdigest()[:32]


def lean_key(env: str, exact: str) -> str:
    return "lean:" + hashlib.sha256(f"{env}\x00{exact}".encode()).hexdigest()[:32]


class Library:
    def __init__(self, db: DocDB):
        self.db, self.c = db, db.coll("library")
        for path in ("norm", "status"):
            self.c.ensure_index(path)

    def get(self, key: str) -> dict | None:
        return self.c.get(key)

    def _edit(self, key: str, fn) -> dict | None:
        """Read-modify-write one entry atomically (several runs may share the library)."""
        with self.db._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                e = self.c.get(key)
                if e is not None:
                    fn(e)
                    e["updated"] = time.time()
                    self.c.put(e)
                self.db.execute("COMMIT")
                return e
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def open(self, key: str, **fields) -> dict:
        """Return the entry for `key`, creating an open one from `fields` if there is none."""
        now = time.time()
        with self.db._lock:
            self.db.execute(
                "INSERT OR IGNORE INTO docs(coll, id, body) VALUES ('library', ?, ?)",
                (key, json.dumps({
                    "id": key, "kind": key.split(":")[0], "status": OPEN, "trust": None, "proof": None,
                    "refutation": None, "attempts": [], "sources": [], "disputed": False, "disputes": [],
                    "env": None, "env_label": None, "exact": None, "norm": None,
                    "created": now, "updated": now, **fields}, ensure_ascii=False)))
            return self.c.get(key)

    def attempt(self, key: str, rec: dict) -> None:
        """Remember an attempt that did not settle the statement."""
        self._edit(key, lambda e: e.update(attempts=(e["attempts"] + [rec])[-MAX_ATTEMPTS:]))

    def settle(self, key: str, status: str, trust: str, body: dict, source: dict) -> None:
        """Record that a run proved or refuted the statement.  `body` is the proof
        or refutation, `source` says which run and goal.  The most trusted result
        wins; contradicting results of equal trust mark the entry disputed."""

        def fn(e: dict) -> None:
            if not any(s["run"] == source["run"] and s["goal"] == source["goal"] for s in e["sources"]):
                e["sources"].append({**source, "status": status, "trust": trust, "at": time.time()})
            field = "proof" if status == PROVED else "refutation"
            if e["status"] == OPEN or (e["status"] == status and TRUST[trust] > TRUST[e["trust"]]):
                e.update(status=status, trust=trust)
                e[field] = body
            elif e["status"] != status:
                e["disputes"].append({**source, "status": status, "trust": trust, "at": time.time()})
                if TRUST[trust] > TRUST[e["trust"]]:  # a kernel-checked proof overrules a reviewed refutation
                    e.update(status=status, trust=trust, proof=None, refutation=None, disputed=False)
                    e[field] = body
                elif TRUST[trust] == TRUST[e["trust"]]:
                    e["disputed"] = True

        self._edit(key, fn)

    def similar(self, env: str, norm: str, exclude: str | None = None) -> list[dict]:
        """Proved Lean statements in `env` that normalise to the same form."""
        return [e for e in self.c.find({"kind": "lean", "norm": norm, "status": PROVED}, order="created")
                if e["env"] == env and e["id"] != exclude]

    def find(self, query: str | None = None, status: str | None = None, limit: int = 200) -> list[dict]:
        """Entries, most recently touched first; `query` matches the statement or Lean text."""
        where = {"status": status} if status else {}
        out = self.c.find(where, order="-updated")
        if query:
            q = query.lower()
            out = [e for e in out if q in (e.get("statement") or "").lower() or q in (e.get("formal") or "").lower()
                   or e["id"].startswith(query)]
        return out[:limit]

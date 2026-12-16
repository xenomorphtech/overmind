"""A small NoSQL layer on SQLite: JSON document collections, hashtables, an event log.

    db = DocDB(path)
    goals = db.coll("goals")
    gid = goals.insert({"statement": "...", "status": "open"})
    goals.update(gid, status="proved")
    goals.find({"run": rid, "status": {"$in": ["open", "proved"]}}, order="seq")

    memo = db.kv("statements")          # persistent hashtable
    owner = memo.setdefault(key, gid)   # atomic: returns the existing value if any

Documents are plain dicts with a string "id".  Queries use dotted JSON paths and
the operators $in, $ne, $gt, $gte, $lt, $lte.  One connection is shared behind a
lock, so a DocDB may be used from several threads.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_OPS = {"$ne": "!=", "$gt": ">", "$gte": ">=", "$lt": "<", "$lte": "<="}


def _expr(path: str) -> str:
    if not _PATH_RE.match(path):
        raise ValueError(f"bad field path: {path!r}")
    return f"json_extract(body, '$.{path}')"


def new_id(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:12]


class DocDB:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._c = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._c.execute("PRAGMA journal_mode=WAL")
        self._c.execute("PRAGMA synchronous=NORMAL")
        self._c.executescript(
            """
            CREATE TABLE IF NOT EXISTS docs(
                coll TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (coll, id));
            CREATE TABLE IF NOT EXISTS kv(
                ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY (ns, key));
            CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                run TEXT, kind TEXT NOT NULL, body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_run ON events(run, seq);
            """
        )

    def execute(self, sql: str, args=()) -> list[tuple]:
        with self._lock:
            return self._c.execute(sql, args).fetchall()

    def coll(self, name: str) -> "Collection":
        return Collection(self, name)

    def kv(self, ns: str) -> "KV":
        return KV(self, ns)

    def log(self, run: str | None, kind: str, **body) -> None:
        self.execute(
            "INSERT INTO events(ts, run, kind, body) VALUES (?,?,?,?)",
            (time.time(), run, kind, json.dumps(body, ensure_ascii=False, default=str)),
        )

    def events(self, run: str, after: int = 0) -> list[dict]:
        rows = self.execute(
            "SELECT seq, ts, kind, body FROM events WHERE run=? AND seq>? ORDER BY seq", (run, after)
        )
        return [{"seq": s, "ts": t, "kind": k, **json.loads(b)} for s, t, k, b in rows]

    def close(self) -> None:
        with self._lock:
            self._c.close()


class Collection:
    def __init__(self, db: DocDB, name: str):
        self.db, self.name = db, name

    def insert(self, doc: dict) -> str:
        doc.setdefault("id", new_id())
        self.db.execute(
            "INSERT INTO docs(coll, id, body) VALUES (?,?,?)",
            (self.name, doc["id"], json.dumps(doc, ensure_ascii=False)),
        )
        return doc["id"]

    def put(self, doc: dict) -> None:
        self.db.execute(
            "INSERT INTO docs(coll, id, body) VALUES (?,?,?) "
            "ON CONFLICT(coll, id) DO UPDATE SET body=excluded.body",
            (self.name, doc["id"], json.dumps(doc, ensure_ascii=False)),
        )

    def get(self, id: str) -> dict | None:
        rows = self.db.execute("SELECT body FROM docs WHERE coll=? AND id=?", (self.name, id))
        return json.loads(rows[0][0]) if rows else None

    def update(self, id: str, **fields) -> None:
        """Shallow-merge top-level fields into a document."""
        self.db.execute(
            "UPDATE docs SET body=json_patch(body, ?) WHERE coll=? AND id=?",
            (json.dumps(fields, ensure_ascii=False), self.name, id),
        )

    def delete(self, id: str) -> None:
        self.db.execute("DELETE FROM docs WHERE coll=? AND id=?", (self.name, id))

    def find(self, where: dict | None = None, order: str | None = None, limit: int | None = None) -> list[dict]:
        sql, args = ["SELECT body FROM docs WHERE coll=?"], [self.name]
        for path, cond in (where or {}).items():
            e = _expr(path)
            if isinstance(cond, dict):
                for op, val in cond.items():
                    if op == "$in":
                        sql.append(f"AND {e} IN ({','.join('?' * len(val))})")
                        args.extend(val)
                    elif op in _OPS:
                        sql.append(f"AND {e} {_OPS[op]} ?")
                        args.append(val)
                    else:
                        raise ValueError(f"unknown operator {op}")
            elif cond is None:
                sql.append(f"AND {e} IS NULL")
            else:
                sql.append(f"AND {e} = ?")
                args.append(cond)
        if order:
            desc = order.startswith("-")
            sql.append(f"ORDER BY {_expr(order.lstrip('-'))} {'DESC' if desc else 'ASC'}")
        if limit:
            sql.append(f"LIMIT {int(limit)}")
        return [json.loads(r[0]) for r in self.db.execute(" ".join(sql), args)]

    def ensure_index(self, path: str) -> None:
        name = f"ix_{self.name}_{path.replace('.', '_')}"
        self.db.execute(
            f"CREATE INDEX IF NOT EXISTS {name} ON docs({_expr(path)}) WHERE coll='{self.name}'"
        )


class KV:
    """A persistent hashtable namespace.  Values are any JSON-serialisable object."""

    def __init__(self, db: DocDB, ns: str):
        self.db, self.ns = db, ns

    def get(self, key: str, default=None):
        rows = self.db.execute("SELECT value FROM kv WHERE ns=? AND key=?", (self.ns, key))
        return json.loads(rows[0][0]) if rows else default

    def set(self, key: str, value) -> None:
        self.db.execute(
            "INSERT INTO kv(ns, key, value) VALUES (?,?,?) "
            "ON CONFLICT(ns, key) DO UPDATE SET value=excluded.value",
            (self.ns, key, json.dumps(value)),
        )

    def setdefault(self, key: str, value):
        with self.db._lock:
            self.db.execute(
                "INSERT OR IGNORE INTO kv(ns, key, value) VALUES (?,?,?)", (self.ns, key, json.dumps(value))
            )
            return self.get(key)

    def delete(self, key: str) -> None:
        self.db.execute("DELETE FROM kv WHERE ns=? AND key=?", (self.ns, key))

    def items(self) -> list[tuple[str, object]]:
        return [(k, json.loads(v)) for k, v in self.db.execute("SELECT key, value FROM kv WHERE ns=?", (self.ns,))]

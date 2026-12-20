"""Exchange immutable research revisions with a trusted Overmind installation over SSH.

Only the catalog and its referenced UTF-8 objects cross the connection. Local
sequence numbers are notification cursors, never revision identities.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

from .research import KINDS, Research, valid_filename
from .store import DocDB, ObjectStore


def revision(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def snapshot(reg, run=None, path=None):
    rows = reg.find(run, after=0, prefix=path, limit=-1)
    owners = {key: owner for key, owner in reg.db.execute("SELECT key,owner FROM theory_slots")}
    result = {}
    for row in rows:
        if path and row["path"] != path:
            continue
        del row["seq"]
        if row["path"].startswith("breakthroughs/imports/"):
            row["owner"] = owners.get(row["path"].split("/")[-1])
        result[revision(row)] = row
    return result


def hashes(row):
    return [row["sha256"], *row["files"].values()] if row["sha256"] else []


def inventory(reg, rows):
    objects = {h for row in rows.values() for h in hashes(row)}
    return {"revisions": list(rows), "objects": [h for h in objects if reg.cas.has(h)]}


def pack(reg, rows, known):
    seen = set(known["revisions"])
    have = set(known["objects"])
    batch = {}
    objects = {}
    for rid, row in rows.items():
        missing = set(hashes(row)) - have
        if rid not in seen or missing:
            batch[rid] = row
            for h in missing - objects.keys():
                objects[h] = reg.cas.get(h).decode()
    return {"rows": batch, "objects": objects}


def check_row(row):
    if (row["kind"] not in KINDS or not re.fullmatch(r"[A-Za-z0-9_-]+", row["run"])
            or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", row["path"])
            or not math.isfinite(row["created"])
            or any(not valid_filename(name) for name in row["files"])):
        raise ValueError("Malformed research revision")
    if row["kind"] == "slot":
        if row["sha256"] or row["files"] or not row.get("owner") or row["status"] != "reserved":
            raise ValueError("Malformed reservation")
    elif not row["sha256"]:
        raise ValueError("Missing description hash")


def merge_slot(reg, row):
    path = row["path"]
    if not path.startswith("breakthroughs/imports/"):
        if row["kind"] == "slot":
            raise ValueError("Invalid slot path")
        return
    key = path.split("/")[-1]
    reg.check_identity(key, row["run"], path)
    canonical = reg.canonical(key)
    owner = row.get("owner")
    slot = reg.db.execute("SELECT run,owner FROM theory_slots WHERE key=?", (canonical,))
    if slot:
        if key != canonical or slot[0] != (row["run"], owner):
            raise ValueError(f"Reservation conflict for {key}. No revisions merged.")
    elif owner:
        if row["kind"] != "slot" or canonical != key or reg.db.execute(
                "SELECT 1 FROM research WHERE upper(path)=upper(?) LIMIT 1", (path,)):
            raise ValueError(f"Reservation conflict for {key}. No revisions merged.")
        reg.db.execute("INSERT INTO theory_slots VALUES (?,?,?)", (key, row["run"], owner))


def receive(reg, batch, run=None, path=None):
    """Validate the entire transfer and publish metadata in one transaction."""
    rows, objects = batch["rows"], batch["objects"]
    for rid, row in rows.items():
        if revision(row) != rid or (run and row["run"] != run) or (path and row["path"] != path):
            raise ValueError("Revision mismatch or out of scope")
        check_row(row)
    required = {h for row in rows.values() for h in hashes(row)}
    if not objects.keys() <= required:
        raise ValueError("Unexpected object")
    for h, text in objects.items():
        if hashlib.sha256(text.encode()).hexdigest() != h:
            raise ValueError(f"Object hash mismatch for {h}")
        reg.cas.put(text.encode())
    count = 0
    if rows:
        with reg._write():
            seen = snapshot(reg, run, path)
            for rid, row in rows.items():
                if rid in seen:
                    continue
                merge_slot(reg, row)
                tags = json.dumps(row["tags"], ensure_ascii=False)
                files = json.dumps(row["files"], sort_keys=True)
                texts = [reg.cas.get(h).decode() for h in hashes(row)]
                search = "\n".join([row["path"], row["summary"], tags, *row["files"], *texts]).casefold()
                reg.db.execute("""INSERT INTO research
                    (created,run,path,kind,status,summary,tags,digest,files,search_text)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (row["created"], row["run"], row["path"], row["kind"], row["status"],
                     row["summary"], tags, row["sha256"], files, search))
                count += 1
    return {"revisions": count, "objects": len(objects)}


def dispatch(reg, op, run=None, path=None, **data):
    if op == "graph":
        return reg.graph(**data["request"])
    if op == "reserve":
        slot = reg.reserve(run, **data)
        rows = snapshot(reg, slot["run"], slot["path"])
        return slot, pack(reg, rows, {"revisions": [], "objects": []})
    if op == "receive":
        return receive(reg, data["batch"], run, path)
    rows = snapshot(reg, run, path)
    if op == "inventory":
        return inventory(reg, rows)
    if op == "export":
        return pack(reg, rows, data["known"])
    raise ValueError("Unknown sync operation")


class Remote:
    """The destination is trusted user configuration, never project configuration."""

    @classmethod
    def configured(cls, home):
        file = home / "remote.toml"
        if not file.exists():
            return None
        with file.open("rb") as f:
            return cls(**tomllib.load(f))

    def __init__(self, host, directory, home, user=None, auto_push=True):
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", host):
            raise ValueError("Invalid Overmind SSH host")
        if not Path(directory).is_absolute() or not Path(home).is_absolute():
            raise ValueError("Remote directory and home must be absolute paths")
        self.auto_push = auto_push
        cmd = ["runuser", "-u", user, "--"] if user else []
        cmd += ["python3", "-m", "overmind.replica", home]
        self.cmd = ["ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=10", "-oStrictHostKeyChecking=yes",
                    "-oServerAliveInterval=15", "-oServerAliveCountMax=3", host,
                    "cd " + shlex.quote(directory) + " && exec " + shlex.join(cmd)]

    def call(self, **request):
        try:
            result = subprocess.run(self.cmd, input=json.dumps(request).encode(), stdout=subprocess.PIPE,
                                    timeout=180, check=True)
            reply = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise RuntimeError("Remote catalog unavailable. Check SSH and remote.toml.") from exc
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["result"]

    def reserve(self, reg, run, namespace, start_at, attempt):
        slot, batch = self.call(op="reserve", run=run, namespace=namespace, start_at=start_at, attempt=attempt)
        receive(reg, batch, slot["run"], slot["path"])
        return slot

    def transfer(self, reg, direction, run=None, path=None):
        scope = dict(run=run, path=path)
        result = {}
        rows = snapshot(reg, **scope)
        if direction in ("push", "sync"):
            known = self.call(op="inventory", **scope)
            batch = pack(reg, rows, known)
            result["push"] = (self.call(op="receive", batch=batch, **scope) if batch["rows"]
                              else {"revisions": 0, "objects": 0})
        if direction in ("pull", "sync"):
            batch = self.call(op="export", known=inventory(reg, rows), **scope)
            result["pull"] = receive(reg, batch, **scope)
        return result


def main():
    home = Path(sys.argv[1])
    if not (home / "db.sqlite").is_file():
        raise SystemExit("Remote Overmind database not found")
    reg = Research(DocDB(home / "db.sqlite"), ObjectStore(home / "objects"))
    try:
        response = {"result": dispatch(reg, **json.load(sys.stdin))}
    except (ValueError, TypeError, KeyError, OSError) as exc:
        response = {"error": str(exc)}
    print(json.dumps(response))


if __name__ == "__main__":
    main()

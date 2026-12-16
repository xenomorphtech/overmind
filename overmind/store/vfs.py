"""Virtual filesystems: immutable Merkle directory trees stored in the object store.

A tree is a JSON object {"t": "tree", "e": {name: [kind, hash, mode]}} where kind
is "f" (file), "d" (directory) or "l" (symlink, blob holds the target).  Like git
trees, identical content is stored once and a whole filesystem is named by one
hash.  The orchestrator assembles a worker's filesystem *virtually* (write/merge
on hashes, no disk involved), materialises it into a jail with checkout(), and
snapshots the result with commit().
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from .cas import ObjectStore

MAX_FILE = 64 * 1024 * 1024


def _parts(path: str) -> list[str]:
    parts = [p for p in path.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"path escapes the tree: {path!r}")
    return parts


class VFS:
    def __init__(self, cas: ObjectStore):
        self.cas = cas

    # -- tree objects ------------------------------------------------------
    def _load(self, tree: str) -> dict:
        obj = self.cas.get_json(tree)
        if obj.get("t") != "tree":
            raise ValueError(f"{tree} is not a tree")
        return obj["e"]

    def _store(self, entries: dict) -> str:
        return self.cas.put_json({"t": "tree", "e": entries})

    def empty(self) -> str:
        return self._store({})

    # -- pure operations on hashes ----------------------------------------
    def write(self, tree: str, path: str, data: bytes | str, mode: int = 0o644) -> str:
        if isinstance(data, str):
            data = data.encode()
        return self._set(tree, _parts(path), ["f", self.cas.put(data), mode])

    def mount(self, tree: str, path: str, subtree: str) -> str:
        """Return a tree with `subtree` placed at `path`."""
        return self._set(tree, _parts(path), ["d", subtree, 0o755])

    def _set(self, tree: str, parts: list[str], entry: list) -> str:
        if not parts:
            raise ValueError("empty path")
        entries = dict(self._load(tree))
        head, rest = parts[0], parts[1:]
        if rest:
            cur = entries.get(head)
            sub = cur[1] if cur and cur[0] == "d" else self.empty()
            entry = ["d", self._set(sub, rest, entry), 0o755]
        entries[head] = entry
        return self._store(entries)

    def remove(self, tree: str, path: str) -> str:
        parts = _parts(path)
        entries = dict(self._load(tree))
        head, rest = parts[0], parts[1:]
        if head not in entries:
            return tree
        if rest:
            if entries[head][0] != "d":
                return tree
            entries[head] = ["d", self.remove(entries[head][1], "/".join(rest)), entries[head][2]]
        else:
            del entries[head]
        return self._store(entries)

    def lookup(self, tree: str, path: str) -> list | None:
        """Return [kind, hash, mode] for a path, or None."""
        entry = ["d", tree, 0o755]
        for p in _parts(path):
            if entry[0] != "d":
                return None
            entry = self._load(entry[1]).get(p)
            if entry is None:
                return None
        return entry

    def read(self, tree: str, path: str) -> bytes | None:
        """File contents, or None if the path is missing or not a regular file."""
        e = self.lookup(tree, path)
        return self.cas.get(e[1]) if e and e[0] == "f" else None

    def read_text(self, tree: str, path: str) -> str | None:
        data = self.read(tree, path)
        return None if data is None else data.decode("utf-8", "replace")

    def subtree(self, tree: str, path: str) -> str | None:
        e = self.lookup(tree, path)
        return e[1] if e and e[0] == "d" else None

    def walk(self, tree: str, prefix: str = ""):
        """Yield (path, kind, hash, mode) for every non-directory entry."""
        for name, (kind, h, mode) in sorted(self._load(tree).items()):
            p = f"{prefix}{name}"
            if kind == "d":
                yield from self.walk(h, p + "/")
            else:
                yield p, kind, h, mode

    def merge(self, base: str, overlay: str) -> str:
        """Union of two trees; entries of `overlay` win on conflict."""
        a, b = dict(self._load(base)), self._load(overlay)
        for name, e in b.items():
            if e[0] == "d" and name in a and a[name][0] == "d":
                a[name] = ["d", self.merge(a[name][1], e[1]), e[2]]
            else:
                a[name] = e
        return self._store(a)

    def diff(self, a: str, b: str) -> dict[str, str]:
        """Map path -> 'added' | 'removed' | 'modified' going from a to b."""
        fa = {p: h for p, _, h, _ in self.walk(a)}
        fb = {p: h for p, _, h, _ in self.walk(b)}
        out = {p: "removed" for p in fa.keys() - fb.keys()}
        out.update({p: "added" for p in fb.keys() - fa.keys()})
        out.update({p: "modified" for p in fa.keys() & fb.keys() if fa[p] != fb[p]})
        return out

    # -- disk <-> store ----------------------------------------------------
    def commit(self, directory: str | Path, max_total: int = 512 * 1024 * 1024) -> str:
        """Snapshot a directory.  Symlinks are recorded, never followed; devices,
        sockets and oversized files are skipped."""
        budget = [max_total]
        return self._commit(Path(directory), budget)

    def _commit(self, d: Path, budget: list[int]) -> str:
        entries = {}
        with os.scandir(d) as it:
            for de in sorted(it, key=lambda e: e.name):
                st = de.stat(follow_symlinks=False)
                mode = stat.S_IMODE(st.st_mode)
                if stat.S_ISLNK(st.st_mode):
                    entries[de.name] = ["l", self.cas.put(os.readlink(de.path).encode()), 0o777]
                elif stat.S_ISDIR(st.st_mode):
                    entries[de.name] = ["d", self._commit(Path(de.path), budget), mode]
                elif stat.S_ISREG(st.st_mode) and st.st_size <= MAX_FILE and st.st_size <= budget[0]:
                    budget[0] -= st.st_size
                    with open(de.path, "rb") as f:
                        entries[de.name] = ["f", self.cas.put(f.read()), mode]
        return self._store(entries)

    def checkout(self, tree: str, directory: str | Path) -> None:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        for name, (kind, h, mode) in self._load(tree).items():
            if "/" in name or name in ("", ".", ".."):
                raise ValueError(f"bad entry name {name!r}")
            p = d / name
            if kind == "d":
                self.checkout(h, p)
            elif kind == "l":
                os.symlink(self.cas.get(h).decode(), p)
            else:
                p.write_bytes(self.cas.get(h))
                os.chmod(p, mode | 0o600)

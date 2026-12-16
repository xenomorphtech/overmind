"""Content-addressed object store: a persistent hashtable sha256(data) -> data.

Everything immutable lives here: file contents, directory trees (see vfs.py),
model transcripts.  Objects are zlib-compressed and written atomically, so the
store is safe to use from many threads and processes at once.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zlib
from pathlib import Path


class ObjectStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, h: str) -> Path:
        if len(h) != 64 or not all(c in "0123456789abcdef" for c in h):
            raise ValueError(f"not an object hash: {h!r}")
        return self.root / h[:2] / h[2:]

    def put(self, data: bytes) -> str:
        h = hashlib.sha256(data).hexdigest()
        p = self._path(h)
        if p.exists():
            return h
        p.parent.mkdir(exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(zlib.compress(data, 3))
            os.replace(tmp, p)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return h

    def get(self, h: str) -> bytes:
        try:
            raw = self._path(h).read_bytes()
        except FileNotFoundError:
            raise KeyError(h) from None
        data = zlib.decompress(raw)
        if hashlib.sha256(data).hexdigest() != h:
            raise IOError(f"object {h} is corrupt")
        return data

    def has(self, h: str) -> bool:
        return self._path(h).exists()

    def put_json(self, obj) -> str:
        return self.put(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode())

    def get_json(self, h: str):
        return json.loads(self.get(h))

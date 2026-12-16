import os
import tempfile
import unittest
from pathlib import Path

from overmind.store import VFS, DocDB, ObjectStore


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cas = ObjectStore(self.dir / "objects")
        self.vfs = VFS(self.cas)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cas_roundtrip_and_dedupe(self):
        h = self.cas.put(b"hello")
        self.assertEqual(self.cas.put(b"hello"), h)
        self.assertEqual(self.cas.get(h), b"hello")
        self.assertTrue(self.cas.has(h))
        with self.assertRaises(KeyError):
            self.cas.get("0" * 64)
        with self.assertRaises(ValueError):
            self.cas.get("../etc/passwd")

    def test_vfs_pure_operations(self):
        t = self.vfs.write(self.vfs.empty(), "a/b/c.txt", "one")
        t2 = self.vfs.write(t, "a/d.txt", "two")
        self.assertEqual(self.vfs.read_text(t2, "a/b/c.txt"), "one")
        self.assertIsNone(self.vfs.read(t, "a/d.txt"))  # the old snapshot is unchanged
        self.assertEqual([p for p, *_ in self.vfs.walk(t2)], ["a/b/c.txt", "a/d.txt"])
        self.assertEqual(self.vfs.diff(t, t2), {"a/d.txt": "added"})
        self.assertEqual(self.vfs.remove(t2, "a/d.txt"), t)
        merged = self.vfs.merge(t2, self.vfs.write(self.vfs.empty(), "a/d.txt", "three"))
        self.assertEqual(self.vfs.read_text(merged, "a/d.txt"), "three")
        self.assertEqual(self.vfs.read_text(merged, "a/b/c.txt"), "one")
        with self.assertRaises(ValueError):
            self.vfs.write(t, "../escape", "x")

    def test_vfs_disk_roundtrip_never_follows_symlinks(self):
        secret = self.dir / "secret"
        secret.write_text("host secret")
        src = self.dir / "src"
        (src / "sub").mkdir(parents=True)
        (src / "sub" / "f.txt").write_text("data")
        os.symlink(secret, src / "link")
        t = self.vfs.commit(src)
        self.assertIsNone(self.vfs.read(t, "link"))  # a link is not a file
        self.assertNotIn(self.cas.put(b"host secret"), [h for _, _, h, _ in self.vfs.walk(t)])
        out = self.dir / "out"
        self.vfs.checkout(t, out)
        self.assertEqual((out / "sub" / "f.txt").read_text(), "data")
        self.assertTrue((out / "link").is_symlink())
        self.assertEqual(self.vfs.commit(out), t)

    def test_docdb(self):
        db = DocDB(self.dir / "db.sqlite")
        c = db.coll("goals")
        a = c.insert({"run": "r1", "status": "open", "seq": 2, "meta": {"d": 3}})
        b = c.insert({"run": "r1", "status": "proved", "seq": 1, "meta": {"d": 7}})
        c.insert({"run": "r2", "status": "open", "seq": 0})
        c.ensure_index("run")
        self.assertEqual([d["id"] for d in c.find({"run": "r1"}, order="seq")], [b, a])
        self.assertEqual([d["id"] for d in c.find({"run": "r1", "meta.d": {"$gt": 5}})], [b])
        self.assertEqual(len(c.find({"status": {"$in": ["open", "proved"]}})), 3)
        c.update(a, status="dead")
        self.assertEqual(c.get(a)["status"], "dead")
        self.assertEqual(c.get(a)["meta"], {"d": 3})
        with self.assertRaises(ValueError):
            c.find({"run'; DROP TABLE docs; --": 1})
        kv = db.kv("memo")
        self.assertEqual(kv.setdefault("k", "first"), "first")
        self.assertEqual(kv.setdefault("k", "second"), "first")
        db.log("r1", "note", msg="hello")
        self.assertEqual(db.events("r1")[0]["msg"], "hello")


if __name__ == "__main__":
    unittest.main()

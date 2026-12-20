"""Short-lived operation permits. Locks die with the process, usage survives it."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from contextlib import contextmanager
from contextvars import ContextVar

from .routing import provider

DEFAULT = {"rpm": 60, "inflight": 4, "tpm": 0}
current = ContextVar("model_permit", default=None)


class Deferred(Exception):
    """Return control to the scheduler when a transport retry needs a new permit."""


def limits(cfg, update=None):
    path = cfg.home / "limits.json"
    if update is not None:
        if not isinstance(update, dict) or set(update) != {"compute", "providers"}:
            raise ValueError("Specify compute and provider limits")
        keys = {provider(name, m) for name, m in cfg["models"].items()}
        if not isinstance(update["providers"], dict) or set(update["providers"]) != keys:
            raise ValueError("Supply limits for every configured provider")
        def check(n, low, high):
            if type(n) is not int or not low <= n <= high:
                raise ValueError(f"Use an integer between {low} and {high}")
        check(update["compute"], 1, 1024)
        for row in update["providers"].values():
            if not isinstance(row, dict) or row.keys() != DEFAULT.keys():
                raise ValueError("Supply rpm, inflight and tpm")
            check(row["rpm"], 1, 1000000)
            check(row["inflight"], 1, 1024)
            check(row["tpm"], 0, 10**10)
        with tempfile.NamedTemporaryFile(mode="w", dir=cfg.home, delete=False) as f:
            json.dump(update, f)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        data = {}
    groups = {provider(n, m) for n, m in cfg["models"].items()}
    return {"compute":data.get("compute", cfg.search["workers"]),
            "providers":{k:data.get("providers", {}).get(k, DEFAULT.copy()) for k in sorted(groups)}}


def usage(db, key, now):
    return db.execute("""SELECT count(*),coalesce(sum(tokens),0) FROM traffic
                         WHERE provider=? AND started>?""", (key, now-60))[0]


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS traffic(
        id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, started REAL, tokens INTEGER DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS traffic_window ON traffic(provider,started)")


class Permit:
    def __init__(self, db, key, policy, slot, lease):
        self.db, self.key, self.policy = db, key, policy
        self.slot, self.lease = slot, lease
        self.first = True
        self.row = None

    def charge(self):
        # A single statement serializes check-and-consume across CLI and server.
        now = time.time()
        rows = self.db.execute("""INSERT INTO traffic(provider,started)
            SELECT ?,? WHERE (SELECT count(*) FROM traffic WHERE provider=? AND started>?) < ?
            AND (?=0 OR (SELECT coalesce(sum(tokens),0) FROM traffic
                         WHERE provider=? AND started>?) < ?) RETURNING id""",
            (self.key, now, self.key, now-60, self.policy["rpm"], self.policy["tpm"],
             self.key, now-60, self.policy["tpm"]))
        if not rows:
            return False
        self.row = rows[0][0]
        if self.row % 100 == 0:
            self.db.execute("DELETE FROM traffic WHERE started<?", (now-3600,))
        return True

    def before_http(self):
        if not self.first and not self.charge():
            raise Deferred()
        self.first = False

    def record(self, tokens):
        if self.row:
            self.db.execute("UPDATE traffic SET tokens=? WHERE id=?", (tokens, self.row))

    @contextmanager
    def hold(self):
        token = current.set(self)
        try:
            yield
        finally:
            current.reset(token)
            self.lease.close()


def acquire(om, key):
    policy = limits(om.cfg)
    group = "compute" if key is None else "provider-" + hashlib.sha256(key.encode()).hexdigest()
    quota = policy["providers"].get(key, DEFAULT)
    count = policy["compute"] if key is None else quota["inflight"]
    for slot in range(1, count+1):
        lock = om.lock(f"{group}-{slot}")
        if lock:
            permit = Permit(om.db, key, quota, slot, lock)
            try:
                if key is None or permit.charge():
                    return permit
            except BaseException:
                lock.close()
                raise
            lock.close()
            break
    return None


class Streams:
    """A run's ready list. Only an admitted operation gets an OS thread."""
    def __init__(self, om, rid):
        import queue
        self.om = om
        self.ready = {}
        self.finished = queue.Queue()
        self.running = set()
        self.next_check = 0
        self.restore = om.attempts.find({"run": rid, "status": {"$in":["running","parked"]}})
        for a in self.restore:
            if a.get("operation"):
                om.operations.update(a["operation"], status="interrupted", finished=time.time())
            om.attempts.update(a["id"], status="parked")

    def admit(self, job, node):
        om = self.om
        for old in list(self.restore):
            if (old.get("stream") and old["workspace"] == job.workspace and old["model"] == job.model
                    and old["node"] == node and old["kind"] == job.kind and old.get("ref") == job.ref):
                job.id = old["id"]
                self.restore.remove(old)
                om.attempts.update(job.id, status="running", operation=None, slot=None, phase="ready")
                if old.get("delivery"):
                    from .orchestrator import JobResult
                    self.finished.put((job, JobResult(job, **om.cas.get_json(old["delivery"]))))
                    return
                break
        else:
            key = provider(job.model, om.cfg["models"].get(job.model, {}))
            om.attempts.insert(dict(id=job.id, stream="W"+job.id[1:], run=job.run, goal=job.goal,
                                    node=node, kind=job.kind, model=job.model, effort=job.effort, ref=job.ref,
                                    provider=key, status="running", started=time.time(), phase="ready",
                                    workspace=job.workspace, tree=job.workspace, next="inference"))
            previous = om.attempts.find({"run":job.run, "replacement":job.id})
            if previous and previous[0].get("checkpoint"):
                prior = previous[0]
                om.attempts.update(job.id, checkpoint=prior["checkpoint"], tree=prior["tree"],
                                   next=prior["next"], stream=prior["stream"],
                                   owner=prior.get("owner", prior["id"]))
        self.ready[job.id] = job
        self.next_check = 0

    def pump(self):
        import threading
        from .store.docdb import new_id
        om = self.om
        if not self.ready or time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + .25
        for job in list(self.ready.values()):
            row = om.attempts.get(job.id)
            op = row["next"]
            key = row["provider"] if op == "inference" and job.model in om.brains else None
            permit = acquire(om, key)
            if not permit:
                waiting = "waiting_provider" if key else "waiting_compute"
                if row["phase"] != waiting:
                    om.attempts.update(job.id, phase=waiting)
                continue
            oid = new_id("O")
            try:
                with om.research._write():
                    om.operations.insert(dict(id=oid, run=job.run, stream=row["stream"], attempt=job.id,
                                              kind=op, provider=key, slot=permit.slot, started=time.time(),
                                              status="running", input=row.get("checkpoint"), tree=row["tree"]))
                    om.attempts.update(job.id, phase="inference" if key else "compute", slot=permit.slot,
                                       operation=oid)
                del self.ready[job.id]
                self.running.add(job.id)
                with om.db._lock:
                    om.pending_operations += 1
                    try:
                        threading.Thread(target=om.run_worker, args=(job, permit, self.finished),
                                         name=f"{op}-{oid}", daemon=True).start()
                    except BaseException:
                        om.pending_operations -= 1
                        raise
            except BaseException:
                permit.lease.close()
                raise

    def poll(self):
        while not self.finished.empty():
            job, result = self.finished.get_nowait()
            self.running.discard(job.id)
            if result is not None:
                return result
            self.ready[job.id] = job
            self.next_check = 0
        self.pump()
        return None


class Driver:
    """Completion handle for a cooperative run, compatible with the dashboard."""
    def __init__(self, iterator):
        import threading
        self.iterator = iterator
        self.finished = threading.Event()

    def join(self, timeout=None):
        self.finished.wait(timeout)

    def is_alive(self):
        return not self.finished.is_set()


class Hub:
    """One dispatcher thread for all dashboard runs. No blocked thread per context."""
    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self.active = []

    def add(self, iterator):
        import threading
        driver = Driver(iterator)
        with self.lock:
            self.active.append(driver)
            if len(self.active) == 1:
                threading.Thread(target=self.loop, name="workstreams", daemon=True).start()
        return driver

    def loop(self):
        import logging
        while True:
            with self.lock:
                batch = self.active[:]
            for driver in batch:
                try:
                    next(driver.iterator)
                    continue
                except StopIteration:
                    pass
                except Exception:
                    logging.exception("Driver failed")
                driver.iterator = None
                driver.finished.set()
                with self.lock:
                    self.active.remove(driver)
                    if not self.active:
                        return
            time.sleep(.01)

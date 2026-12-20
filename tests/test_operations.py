import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from overmind import operations
from overmind.config import Config
from overmind.models import Mock, Reply, ToolCall
from overmind.models.base import http_post
from overmind.orchestrator import Overmind
from overmind.tree import Action


class OperationsTest(unittest.TestCase):
    def setUp(self):
        base = Path.home()/".cache"/"overmind-tests"
        base.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        self.cfg = Config.load(home=Path(tmp.name))
        self.cfg.data["models"] = {"a":{"provider":"shared"}, "b":{"provider":"shared"},
                                   "c":{"provider":"other"}}
        self.cfg.search.update(orchestrate_first=False)
        self.cfg.data["roles"]["prover"] = ["a"]
        self.limits = operations.limits(self.cfg)
        self.limits["compute"] = 1
        self.limits["providers"]["shared"] = {"rpm":2, "inflight":1, "tpm":0}
        operations.limits(self.cfg, self.limits)
        self.om = self.make()
        self.other = self.make()

    def make(self):
        om = Overmind(self.cfg, brains={}, echo=lambda _: None)
        self.addCleanup(om.db.close)
        return om

    def test_independent_permits_and_rolling_window(self):
        with patch("overmind.operations.time.time",return_value=100):
            with operations.acquire(self.om, "shared").hold():
                self.assertIsNone(operations.acquire(self.other, "shared"))
                with operations.acquire(self.other, None).hold():
                    self.assertIsNone(operations.acquire(self.om, None))
                    with operations.acquire(self.other,"other").hold():
                        pass
            with operations.acquire(self.other, "shared").hold():
                pass
        with patch("overmind.operations.time.time",return_value=159):
            self.assertIsNone(operations.acquire(self.om, "shared"))
        with patch("overmind.operations.time.time",return_value=160):
            with operations.acquire(self.om,"shared").hold():
                pass

    def test_retries_count(self):
        with operations.acquire(self.om, "shared").hold(), patch("time.sleep"), \
                patch("overmind.routing.open_request", side_effect=TimeoutError) as transport:
            with self.assertRaises(operations.Deferred):
                http_post("https://example.invalid", {}, {}, attempts=4)
            self.assertEqual(transport.call_count, 2)

    def test_token_gate(self):
        self.limits["providers"]["shared"]["tpm"] = 100
        operations.limits(self.cfg, self.limits)
        permit = operations.acquire(self.om, "shared")
        with permit.hold():
            permit.record(101)
        self.assertIsNone(operations.acquire(self.other, "shared"))
        self.limits["providers"]["shared"]["tpm"] = 0
        operations.limits(self.cfg, self.limits)
        with operations.acquire(self.other, "shared").hold():
            pass

    def test_restart_between_tools(self):
        calls = []
        def decide(system, messages, tools):
            calls.append(len(messages))
            return Reply(tool_calls=[
                ToolCall("1","write_file",{"path":"proof.md","content":"saved proof"}),
                ToolCall("2","read_file",{"path":"proof.md"}),
                ToolCall("3","submit",{"outcome":"proved","summary":"done"})])
        for om in (self.om, self.other):
            om.brains["a"] = Mock("a", decide)
        rid = self.om.new_run("Some statement")
        def open_stream(om):
            tree = om.tree(rid)
            action = Action("prove", tree.root["id"])
            job, = om.make_jobs(tree, action)
            streams = operations.Streams(om, rid)
            streams.admit(job, action.node)
            return streams, job
        def step(streams):
            streams.pump()
            job, result = streams.finished.get(timeout=5)
            if result is None:
                streams.ready[job.id] = job
                streams.next_check = 0
            return result
        first, job = open_stream(self.om)
        self.assertIsNone(step(first))
        self.assertIsNone(step(first))
        restored, resumed = open_stream(self.other)
        self.assertEqual(job.id, resumed.id)
        self.assertIsNone(step(restored))
        result = step(restored)
        self.assertEqual(calls,[1])
        self.assertEqual(result.result["outcome"],"proved")
        entries = self.other.cas.get_json(result.transcript)
        self.assertTrue(any(e.get("name")=="read_file" and "saved proof" in e["output"] for e in entries))
        self.assertEqual(len(self.om.operations.find({"run":rid,"status":"done"})),4)
        delivered, _ = open_stream(self.om)
        self.assertEqual(delivered.poll().result,result.result)

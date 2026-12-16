import unittest

from overmind.live import LiveTask


class FakeKV(dict):
    set = dict.__setitem__

    def delete(self, key):
        self.pop(key, None)


class LiveTaskTest(unittest.TestCase):
    def test_a_turn_as_the_ui_sees_it(self):
        kv = FakeKV()
        live = LiveTask(kv, "a1", 40)
        self.assertEqual(kv["a1"]["phase"], "starting")
        live.event("turn", 1)
        live.event("stream", "reasoning", "let me think " * 10)
        live.event("stream", "text", "The proof ")
        live.event("stream", "text", "follows.")
        live.flush(True)
        s = kv["a1"]
        self.assertEqual((s["phase"], s["step"], s["tail_kind"], s["tail"]), ("model", 1, "text", "The proof follows."))
        self.assertEqual(s["stream"], {"reasoning": 130, "text": 18, "tool": 0})
        live.event("stream", "reset", "")  # the stream broke and restarted
        self.assertEqual(sum(live.s["stream"].values()), 0)
        live.event("turn_done", {"input": 900, "output": 50}, "The proof follows.", [{"name": "shell", "arguments": {"command": "ls"}}])
        live.event("tool", "shell", "ls")
        self.assertEqual((kv["a1"]["phase"], kv["a1"]["tool"]), ("tool", {"name": "shell", "arg": "ls"}))
        live.event("tool_done", "shell", "x" * 10000)
        s = kv["a1"]
        self.assertEqual((s["tok_in"], s["tok_out"], s["turns"][0]["tools"][0]["name"]), (900, 50, "shell"))
        self.assertLess(len(s["recent"][-1]["output"]), 3100)  # long outputs are clipped
        live.close()
        self.assertEqual(kv, {})


if __name__ == "__main__":
    unittest.main()

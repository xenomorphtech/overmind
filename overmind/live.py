"""Live telemetry for a running task: what a worker is doing right now.

The worker thread feeds events here; the state is flushed to a KV namespace at
most a few times a second, where any process (the web UI, a CLI) can read it.

    phase     starting | model | tool | lean | finishing
    since     when the current phase began
    step      current model turn (1-based)
    stream    characters received in the turn in progress, by kind
              (reasoning, text, tool arguments), and the tail of that text
    tok_in / tok_out   exact totals over finished turns
    turns     per-turn timings and token counts
    recent    the transcript so far (clipped), for the live detail view
"""

from __future__ import annotations

import time

FLUSH_EVERY = 0.4  # seconds between writes while text is streaming
TAIL = 700  # characters of the stream kept for display
CLIP = 3000  # characters kept per transcript entry
KEEP = 40  # transcript entries / turns kept


def clip(text: str, n: int = CLIP) -> str:
    return text if len(text) <= n else text[:n] + f"\n… [{len(text) - n} more characters]"


class LiveTask:
    def __init__(self, kv, job_id: str, max_steps: int):
        self.kv, self.id = kv, job_id
        now = time.time()
        self.s = {"phase": "starting", "since": now, "started": now, "step": 0, "max_steps": max_steps,
                  "tok_in": 0, "tok_out": 0, "stream": {"reasoning": 0, "text": 0, "tool": 0},
                  "tail": "", "tail_kind": None, "tool": None, "turns": [], "recent": [], "updated": now}
        self._last = 0.0
        self.flush(True)

    def flush(self, force: bool = False) -> None:
        now = time.time()
        if force or now - self._last >= FLUSH_EVERY:
            self._last = self.s["updated"] = now
            self.kv.set(self.id, self.s)

    def phase(self, name: str, **extra) -> None:
        self.s.update(phase=name, since=time.time(), **extra)
        self.flush(True)

    def _remember(self, entry: dict) -> None:
        self.s["recent"] = (self.s["recent"] + [entry])[-KEEP:]

    def event(self, kind: str, *a) -> None:
        """Called by the agent loop (see agent.run_agent)."""
        s = self.s
        if kind == "turn":  # a model turn begins
            s["step"] = a[0]
            s["stream"] = {"reasoning": 0, "text": 0, "tool": 0}
            s["tail"], s["tail_kind"], s["tool"] = "", None, None
            self.phase("model")
        elif kind == "stream":  # text arriving from the model
            what, text = a
            if what == "reset":  # the stream broke and is being retried
                s["stream"] = {"reasoning": 0, "text": 0, "tool": 0}
                s["tail"], s["tail_kind"] = "", None
            else:
                s["stream"][what] = s["stream"].get(what, 0) + len(text)
                s["tail"] = (text if what != s["tail_kind"] else s["tail"] + text)[-TAIL:]
                s["tail_kind"] = what
            self.flush()
        elif kind == "turn_done":
            usage, text, calls = a
            s["tok_in"] += usage.get("input", 0)
            s["tok_out"] += usage.get("output", 0)
            s["turns"] = (s["turns"] + [{"step": s["step"], "model_s": round(time.time() - s["since"], 1),
                                         "in": usage.get("input", 0), "out": usage.get("output", 0),
                                         "tools": []}])[-KEEP:]
            self._remember({"kind": "assistant", "text": clip(text),
                            "calls": [{"name": c["name"], "arguments": {k: clip(str(v)) for k, v in c["arguments"].items()}}
                                      for c in calls]})
            self.flush(True)
        elif kind == "tool":  # a tool call begins
            self.phase("tool", tool={"name": a[0], "arg": a[1]})
        elif kind == "tool_done":
            name, output = a
            if s["turns"]:
                s["turns"][-1]["tools"].append({"name": name, "s": round(time.time() - s["since"], 1)})
            self._remember({"kind": "tool", "name": name, "output": clip(output)})
            self.flush(True)

    def close(self) -> None:
        self.kv.delete(self.id)

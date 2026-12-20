"""OpenAI-compatible /chat/completions backend (z.ai GLM and similar)."""

from __future__ import annotations

import json
import os
import time

from ..config import read_env_file
from .base import Brain, ModelError, Reply, ToolCall, http_post, parse_arguments


class OpenAIChat(Brain):
    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.model = cfg["model"]
        self.cfg = cfg
        self.extra = dict(cfg.get("extra_body", {}))
        # Effort is adjustable only if the config says how: `efforts` lists the levels
        # and `effort_param` names the request field that carries one.
        self.effort_param = cfg.get("effort_param")
        self.efforts = list(cfg.get("efforts", [])) if self.effort_param else []
        self.default_effort = cfg.get("default_effort")
        self.idle_timeout = cfg.get("idle_timeout", 120)  # max seconds of silence mid-stream
        self.call_timeout = cfg.get("call_timeout", 600)  # max seconds for one completion

    def _setting(self, key: str) -> str:
        """Resolve `key` from cfg[key], or from the variable named by cfg[key + '_env'],
        looked up in the environment and then in cfg['env_file']."""
        if self.cfg.get(key):
            return self.cfg[key]
        var = self.cfg.get(key + "_env")
        if not var:
            raise ModelError(f"model {self.name}: set {key} or {key}_env")
        if os.environ.get(var):
            return os.environ[var]
        env_file = self.cfg.get("env_file")
        if env_file:
            val = read_env_file(env_file).get(var)
            if val:
                return val
        raise ModelError(f"model {self.name}: {var} is not set in the environment or {env_file}")

    def complete(self, system, messages, tools, on_progress=None, effort=None):
        wire = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                wire.append({"role": "user", "content": m["text"]})
            elif m["role"] == "assistant":
                msg = {"role": "assistant", "content": m["text"] or ""}
                if m["tool_calls"]:
                    msg["tool_calls"] = [
                        {"id": c.id, "type": "function",
                         "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)}}
                        for c in m["tool_calls"]
                    ]
                wire.append(msg)
            else:
                wire.append({"role": "tool", "tool_call_id": m["call_id"], "content": m["output"]})
        body = {"model": self.model, "messages": wire, "stream": True, **self.extra}
        level = effort if effort in self.efforts else self.default_effort
        if self.effort_param and level:
            body[self.effort_param] = level
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        url = self._setting("base_url").rstrip("/") + "/chat/completions"
        headers = {"Authorization": "Bearer " + self._setting("api_key"), "Accept": "text/event-stream"}
        last = None
        for attempt in range(3):  # a stream that stalls or breaks is retried from scratch
            try:
                if on_progress and attempt:
                    on_progress("reset", "")
                return self._stream(url, headers, body, on_progress or (lambda kind, text: None))
            except (OSError, ValueError) as e:  # socket timeout, reset, truncated stream
                last = ModelError(f"{self.name}: stream failed: {type(e).__name__}: {e}")
                time.sleep(5 * (attempt + 1))
        raise last

    def _stream(self, url: str, headers: dict, body: dict, progress) -> Reply:
        """Read a streamed completion.  `idle_timeout` bounds the silence between
        chunks, so a hung connection is detected without capping thinking time."""
        text, calls, usage, finished = [], {}, {}, False
        deadline = time.monotonic() + self.call_timeout
        with http_post(url, headers, body, self.idle_timeout, route=self.route) as r:
            for raw in r:
                if time.monotonic() > deadline:  # runaway generation
                    raise ModelError(f"{self.name}: completion exceeded {self.call_timeout}s and was cut off")
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    finished = True
                    break
                ev = json.loads(payload)
                if ev.get("error"):
                    raise ModelError(f"{self.name}: {str(ev['error'])[:500]}")
                usage = ev.get("usage") or usage
                for choice in ev.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("reasoning_content"):
                        progress("reasoning", delta["reasoning_content"])
                    if delta.get("content"):
                        text.append(delta["content"])
                        progress("text", delta["content"])
                    for c in delta.get("tool_calls") or []:
                        slot = calls.setdefault(c.get("index", 0), {"id": None, "name": "", "arguments": ""})
                        fn = c.get("function") or {}
                        slot["id"] = c.get("id") or slot["id"]
                        slot["name"] += fn.get("name") or ""
                        slot["arguments"] += fn.get("arguments") or ""
                        progress("tool", (fn.get("name") or "") + (fn.get("arguments") or ""))
                    if choice.get("finish_reason"):
                        finished = True
        if not finished:
            raise ValueError("stream ended before the completion finished")
        out = []
        for i, slot in sorted(calls.items()):
            args, err = parse_arguments(slot["arguments"])
            out.append(ToolCall(slot["id"] or f"call_{i}", slot["name"], args, err))
        return Reply("".join(text), out,
                     {"input": usage.get("prompt_tokens", 0), "output": usage.get("completion_tokens", 0)})

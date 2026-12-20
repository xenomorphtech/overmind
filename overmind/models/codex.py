"""Codex models through a ChatGPT subscription.

Uses the Responses API endpoint the Codex CLI itself talks to, authenticated
with the CLI's OAuth login (~/.codex/auth.json).  This backend only ever reads
that file: it never refreshes or rewrites tokens, so it cannot disturb the CLI's
own session.  If the access token has expired, run any `codex` command (it
refreshes its login) and retry.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .base import Brain, ModelError, Reply, ToolCall, http_post, parse_arguments

URL = "https://chatgpt.com/backend-api/codex/responses"


class Codex(Brain):
    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.model = cfg["model"]
        self.efforts = list(cfg.get("efforts", ["low", "medium", "high", "xhigh", "max"]))
        self.effort = self.default_effort = cfg.get("reasoning_effort", "high")
        self.auth_file = Path(cfg.get("auth_file", "~/.codex/auth.json")).expanduser()
        self.url = cfg.get("url", URL)
        self.timeout = cfg.get("idle_timeout", 300)  # max seconds of silence mid-stream
        self.call_timeout = cfg.get("call_timeout", 1200)  # max seconds for one response

    def _headers(self) -> dict:
        try:
            tokens = json.loads(self.auth_file.read_text())["tokens"]
            access, account = tokens["access_token"], tokens["account_id"]
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as e:
            raise ModelError(f"{self.name}: no ChatGPT login in {self.auth_file} ({e}); run `codex login`") from None
        return {
            "Authorization": f"Bearer {access}",
            "chatgpt-account-id": account,
            "originator": "codex_cli_rs",
            "User-Agent": "codex_cli_rs/0.0.0 (overmind)",
            "OpenAI-Beta": "responses=experimental",
            "Accept": "text/event-stream",
        }

    def complete(self, system, messages, tools, on_progress=None, effort=None):
        items = []
        for m in messages:
            if m["role"] == "user":
                items.append({"type": "message", "role": "user",
                              "content": [{"type": "input_text", "text": m["text"]}]})
            elif m["role"] == "assistant":
                if m.get("opaque"):
                    items.extend(m["opaque"])  # replay output items verbatim (incl. reasoning)
                else:
                    if m["text"]:
                        items.append({"type": "message", "role": "assistant",
                                      "content": [{"type": "output_text", "text": m["text"]}]})
                    for c in m["tool_calls"]:
                        items.append({"type": "function_call", "call_id": c.id, "name": c.name,
                                      "arguments": json.dumps(c.arguments, ensure_ascii=False)})
            else:
                items.append({"type": "function_call_output", "call_id": m["call_id"], "output": m["output"]})
        body = {
            "model": self.model,
            "instructions": system,
            "input": items,
            "tools": [{"type": "function", "strict": False, **t} for t in tools],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "store": False,
            "stream": True,
            "include": ["reasoning.encrypted_content"],
            "reasoning": {"effort": effort if effort in self.efforts else self.effort, "summary": "auto"},
        }
        last = None
        for attempt in range(3):  # a stream that stalls or breaks is retried from scratch
            try:
                if on_progress and attempt:
                    on_progress("reset", "")
                return self._stream(body, on_progress or (lambda kind, text: None))
            except OSError as e:
                last = ModelError(f"{self.name}: stream failed: {type(e).__name__}: {e}")
                time.sleep(5 * (attempt + 1))
        raise last

    def _stream(self, body: dict, progress) -> Reply:
        final, error = None, None
        deadline = time.monotonic() + self.call_timeout
        with http_post(self.url, self._headers(), body, self.timeout, on_401=self._headers, route=self.route) as r:
            for raw in r:
                if time.monotonic() > deadline:
                    raise ModelError(f"{self.name}: response exceeded {self.call_timeout}s and was cut off")
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    ev = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                kind = ev.get("type", "")
                if kind.endswith(".delta") and isinstance(ev.get("delta"), str):
                    progress("reasoning" if "reasoning" in kind else "tool" if "function_call" in kind else "text",
                             ev["delta"])
                    continue
                if kind in ("response.completed", "response.incomplete"):
                    final = ev["response"]
                elif kind in ("response.failed", "error"):
                    error = ev.get("response", {}).get("error") or ev.get("error") or ev
        if error or final is None:
            raise ModelError(f"{self.name}: response failed: {str(error or 'stream ended early')[:600]}")
        text, calls, opaque = [], [], []
        for item in final.get("output", []):
            kind = item.get("type")
            if kind == "message":
                text.extend(p.get("text", "") for p in item.get("content", []) if p.get("type") == "output_text")
            elif kind == "function_call":
                args, err = parse_arguments(item.get("arguments"))
                calls.append(ToolCall(item["call_id"], item["name"], args, err))
            elif kind != "reasoning":
                continue
            # Nothing is stored server-side, so replayed items must not point at
            # server ids; reasoning items keep theirs (it keys the encrypted content).
            drop = {"status"} if kind == "reasoning" else {"status", "id"}
            opaque.append({k: v for k, v in item.items() if k not in drop})
        u = final.get("usage") or {}
        return Reply("".join(text), calls,
                     {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0)}, opaque)

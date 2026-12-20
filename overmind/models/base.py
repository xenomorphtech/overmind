"""Model-agnostic conversation types.

A conversation is a list of dict messages in one neutral shape:

    {"role": "user", "text": str}
    {"role": "assistant", "text": str, "tool_calls": [ToolCall...], "opaque": backend data}
    {"role": "tool", "call_id": str, "name": str, "output": str}

Each backend translates this to its wire format.  `opaque` carries whatever the
backend must see again on the next turn (e.g. encrypted reasoning items).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class ModelError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    error: str | None = None  # set when the model's arguments were not valid JSON


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)  # {"input": int, "output": int}
    opaque: object = None

    def as_message(self) -> dict:
        return {"role": "assistant", "text": self.text, "tool_calls": self.tool_calls, "opaque": self.opaque}


class Brain:
    """One configured model.  Stateless: the full conversation is passed every call."""

    route = None
    name: str = "?"
    efforts: list[str] = []  # thinking-effort levels this model accepts; empty = not adjustable
    default_effort: str | None = None

    def complete(self, system: str, messages: list[dict], tools: list[dict], on_progress=None,
                 effort: str | None = None) -> Reply:
        """`tools` is a list of {"name", "description", "parameters": JSON schema}.
        `effort` is one of `self.efforts`; anything else means the default.
        `on_progress(kind, text)` receives text as it streams: kind is "reasoning",
        "text" or "tool" (tool-call arguments), or "reset" when a stream restarts."""
        raise NotImplementedError


def parse_arguments(raw: str | dict | None) -> tuple[dict, str | None]:
    if isinstance(raw, dict):
        return raw, None
    try:
        val = json.loads(raw or "{}")
    except json.JSONDecodeError as e:
        return {}, f"arguments were not valid JSON: {e}"
    return (val, None) if isinstance(val, dict) else ({}, "arguments must be a JSON object")


RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}


def http_post(url: str, headers: dict, body: dict, timeout: float = 900, attempts: int = 5, on_401=None, route=None):
    """POST JSON and return the open response.  Retries transient failures with
    backoff.  `on_401`, if given, returns fresh headers to retry once with."""
    data = json.dumps(body).encode()
    delay, last = 3.0, None
    for i in range(attempts):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers})
        try:
            from ..routing import open_request
            from ..operations import current
            if current.get() is not None:
                current.get().before_http()
            return open_request(req, timeout, route() if route else "system")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:800]
            last = ModelError(f"HTTP {e.code} from {url}: {detail}")
            if e.code == 401 and on_401:
                headers, on_401 = on_401(), None
                continue
            if e.code not in RETRY_STATUS:
                raise last from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = ModelError(f"network error calling {url}: {e}")
        if i < attempts - 1:
            time.sleep(delay)
            delay = min(delay * 2, 60)
    raise last

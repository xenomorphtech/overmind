"""A scripted model for tests and dry runs: wraps a Python function."""

from __future__ import annotations

from .base import Brain


class Mock(Brain):
    def __init__(self, name: str, fn):
        """`fn(system, messages, tools) -> Reply`."""
        self.name, self.fn = name, fn
        self.efforts, self.default_effort = ["low", "high"], "low"
        self.seen_efforts: list = []  # the effort of every call, for tests

    def complete(self, system, messages, tools, on_progress=None, effort=None):
        self.seen_efforts.append(effort)
        return self.fn(system, messages, tools)

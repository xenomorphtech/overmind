"""A scripted model for tests and dry runs: wraps a Python function."""

from __future__ import annotations

from .base import Brain


class Mock(Brain):
    def __init__(self, name: str, fn):
        """`fn(system, messages, tools) -> Reply`."""
        self.name, self.fn = name, fn

    def complete(self, system, messages, tools, on_progress=None):
        return self.fn(system, messages, tools)

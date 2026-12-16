from .base import Brain, ModelError, Reply, ToolCall
from .codex import Codex
from .mock import Mock
from .openai_chat import OpenAIChat

BACKENDS = {"openai_chat": OpenAIChat, "codex": Codex}


def build(name: str, cfg: dict) -> Brain:
    backend = cfg.get("backend")
    if backend not in BACKENDS:
        raise ModelError(f"model {name}: unknown backend {backend!r} (known: {', '.join(BACKENDS)})")
    return BACKENDS[backend](name, cfg)


__all__ = ["Brain", "ModelError", "Reply", "ToolCall", "Mock", "build", "BACKENDS"]

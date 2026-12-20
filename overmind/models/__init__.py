from .base import Brain, ModelError, Reply, ToolCall
from .codex import Codex
from .mock import Mock
from .openai_chat import OpenAIChat

BACKENDS = {"openai_chat": OpenAIChat, "codex": Codex}


def build(name: str, cfg: dict, home=None) -> Brain:
    backend = cfg.get("backend")
    if backend not in BACKENDS:
        raise ModelError(f"model {name}: unknown backend {backend!r} (known: {', '.join(BACKENDS)})")
    brain = BACKENDS[backend](name, cfg)
    if home is not None:
        from ..routing import route_for
        brain.route = route_for(home, name, cfg)
    return brain


__all__ = ["Brain", "ModelError", "Reply", "ToolCall", "Mock", "build", "BACKENDS"]

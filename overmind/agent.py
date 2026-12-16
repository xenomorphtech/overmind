"""The agent loop: a model thinks outside the jail, its tool calls run inside it.

Tools given to every worker:
  shell(command, timeout)       run bash in the jail (cwd /work)
  write_file(path, content)     create/overwrite a file in the jail
  read_file(path)               read a file in the jail
  submit(...)                   finish the task with a structured result

File tools are executed *by processes inside the jail*, never by the harness
opening paths itself, so a symlink planted in the workspace cannot be used to
read or write host files.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .models import Brain, ModelError
from .sandbox import Jail

TOOL_OUTPUT_LIMIT = 8000

BASE_TOOLS = [
    {
        "name": "shell",
        "description": "Run a bash command in your private sandbox (working directory /work). "
        "No network. Each call is a fresh shell; files persist.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "description": "seconds (default 120)"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a text file. Relative paths are relative to /work.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a text file. Relative paths are relative to /work.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
]


def validate(value, schema: dict, where: str = "result") -> list[str]:
    """Check a value against the small JSON-schema subset used for submit()."""
    errs: list[str] = []
    t = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}
    if t and (not isinstance(value, types[t]) or (t in ("integer", "number") and isinstance(value, bool))):
        return [f"{where}: expected {t}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{where}: must be one of {schema['enum']}")
    if t in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{where}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{where}: must be <= {schema['maximum']}")
    if t == "string" and len(value.strip()) < schema.get("minLength", 0):
        errs.append(f"{where}: must not be empty")
    if t == "object":
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{where}: missing required field '{k}'")
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                errs.extend(validate(value[k], sub, f"{where}.{k}"))
    if t == "array":
        if len(value) < schema.get("minItems", 0):
            errs.append(f"{where}: needs at least {schema['minItems']} item(s)")
        if len(value) > schema.get("maxItems", 10**9):
            errs.append(f"{where}: at most {schema['maxItems']} item(s)")
        for i, v in enumerate(value):
            errs.extend(validate(v, schema.get("items", {}), f"{where}[{i}]"))
    return errs


@dataclass
class AgentResult:
    result: dict | None = None  # validated submit() arguments, or None on failure
    error: str | None = None
    steps: int = 0
    usage: dict = field(default_factory=lambda: {"input": 0, "output": 0})
    transcript: list = field(default_factory=list)


def run_agent(
    brain: Brain,
    system: str,
    task: str,
    jail: Jail,
    submit_schema: dict,
    submit_check=None,
    max_steps: int = 40,
    shell_timeout: int = 120,
    max_shell_timeout: int = 900,
    task_timeout: float = 2400,
    on_event=None,
    effort: str | None = None,
) -> AgentResult:
    """Drive `brain` until it calls submit() with a valid result.

    `submit_check(result, jail) -> str | None` may reject a submission with a
    message for the model (e.g. "proof.md is missing").
    `on_event(kind, *args)` reports progress as it happens:
      ("turn", step)                      a model turn begins
      ("stream", kind, text)              text streaming from the model
      ("turn_done", usage, text, calls)   the turn finished
      ("tool", name, short argument)      a tool call begins
      ("tool_done", name, output)         it finished
    """
    tools = BASE_TOOLS + [
        {"name": "submit", "description": "Finish the task and report your result. Call exactly once, last.",
         "parameters": submit_schema}
    ]
    messages: list[dict] = [{"role": "user", "text": task}]
    out = AgentResult()
    deadline = time.monotonic() + task_timeout
    nudges = 0

    def emit(kind: str, *a):
        if on_event:
            on_event(kind, *a)

    def log(kind: str, **kw):
        out.transcript.append({"t": round(time.time(), 2), "kind": kind, **kw})

    log("system", text=system)
    log("user", text=task)
    while out.steps < max_steps:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            out.error = "task timed out"
            break
        out.steps += 1
        try:
            emit("turn", out.steps)
            reply = brain.complete(system, messages, tools, lambda kind, text: emit("stream", kind, text), effort)
        except ModelError as e:
            out.error = f"model error: {e}"
            break
        for k in ("input", "output"):
            out.usage[k] += reply.usage.get(k, 0)
        messages.append(reply.as_message())
        emit("turn_done", reply.usage, reply.text, [{"name": c.name, "arguments": c.arguments} for c in reply.tool_calls])
        log("assistant", text=reply.text,
            calls=[{"name": c.name, "arguments": c.arguments} for c in reply.tool_calls])

        if not reply.tool_calls:
            nudges += 1
            if nudges > 3:
                out.error = "model stopped without calling submit"
                break
            messages.append({"role": "user", "text": "Continue working with the tools. When you are done you "
                             "must call the submit tool; a plain-text answer is not recorded."})
            continue

        left = max_steps - out.steps
        for call in reply.tool_calls:
            arg = call.arguments.get("command") or call.arguments.get("path") or ""
            emit("tool", call.name, " ".join(str(arg).split())[:100])
            if call.error:
                result = f"error: {call.error}"
            elif call.name == "submit":
                errs = validate(call.arguments, submit_schema)
                if not errs and submit_check:
                    msg = submit_check(call.arguments, jail)
                    errs = [msg] if msg else []
                if not errs:
                    out.result = call.arguments
                    log("submit", result=call.arguments)
                    return out
                result = "submission rejected:\n" + "\n".join(errs) + "\nFix this and call submit again."
            elif call.name == "shell":
                cmd = call.arguments.get("command")
                if not isinstance(cmd, str) or not cmd.strip():
                    result = "error: 'command' must be a non-empty string"
                else:
                    try:
                        t = int(call.arguments.get("timeout") or shell_timeout)
                    except (TypeError, ValueError):
                        t = shell_timeout
                    t = max(1, min(t, max_shell_timeout, int(deadline - time.monotonic()) + 1))
                    result = jail.sh(cmd, timeout=t).render(TOOL_OUTPUT_LIMIT)
            elif call.name == "write_file":
                path, content = call.arguments.get("path"), call.arguments.get("content")
                if not isinstance(path, str) or not isinstance(content, str) or not path:
                    result = "error: 'path' and 'content' must be strings"
                else:
                    r = jail.run(["/bin/bash", "-c", 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"', "sh", path],
                                 timeout=30, stdin=content.encode())
                    result = f"wrote {len(content)} characters to {path}" if r.ok else r.render()
            elif call.name == "read_file":
                path = call.arguments.get("path")
                if not isinstance(path, str) or not path:
                    result = "error: 'path' must be a string"
                else:
                    r = jail.run(["/usr/bin/cat", "--", path], timeout=30)
                    result = r.stdout[:TOOL_OUTPUT_LIMIT * 4] if r.ok else r.render()
            else:
                result = f"error: unknown tool {call.name!r}"
            if left <= 3:
                result += f"\n\n[harness] Only {left} step(s) left. Call submit now with what you have."
            messages.append({"role": "tool", "call_id": call.id, "name": call.name, "output": result})
            log("tool", name=call.name, output=result)
            emit("tool_done", call.name, result)
    if out.error is None:
        out.error = "step limit reached without a valid submit"
    log("error", text=out.error)
    return out

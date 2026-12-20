"""Configuration: built-in defaults, overlaid by $OVERMIND_HOME/config.toml,
then ./overmind.toml, then an explicit --config file."""

from __future__ import annotations

import copy
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS: dict = {
    "models": {},
    # Which models may play each role, in preference order.  The scheduler rotates
    # through the list per goal and per attempt, and never lets a model review its
    # own work while another model is available.
    "roles": {"planner": [], "prover": [], "verifier": [], "explorer": []},
    "toolchains": {},
    "search": {
        "backlog": True,  # dispatch requested work in spare server slots
        "workers": 4,  # concurrent jailed tasks
        "max_depth": 3,  # decomposition depth below the root
        "max_direct_attempts": 3,  # prove / repair attempts per goal
        "max_expansions": 2,  # planning rounds per goal
        "orchestrate_first": True,  # non-trivial goals go to the orchestrator before any blind proof attempt
        "max_explore_rounds": 2,  # rounds of exploration subtasks the orchestrator may order per goal
        "max_explorations": 4,  # exploration subtasks per round
        "planners": 2,  # independent orchestrators per planning round (when several are allowed)
        "max_strategies": 4,  # strategies kept per planning round
        "verifiers": 2,  # independent referees per proof; all must accept
        "max_jobs": 80,  # budget: model tasks per run invocation
        "max_minutes": 180,  # budget: wall clock per run invocation
        "require_formal": False,  # goals with a Lean statement need a Lean proof
    },
    "agent": {
        "max_steps": 40,  # model turns per task
        "shell_timeout": 120,  # default seconds per shell command
        "max_shell_timeout": 900,
        "task_timeout": 2400,  # seconds per task
        "lean_timeout": 600,  # seconds for the harness's own Lean check
    },
    "sandbox": {"network": False},
    "library": {
        "reuse": True,  # settle goals from what earlier runs proved or refuted (a Lean proof is always re-checked)
    },
}


def _merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def default_home() -> Path:
    return Path(os.environ.get("OVERMIND_HOME", "~/.overmind")).expanduser()


@dataclass
class Config:
    home: Path
    data: dict = field(default_factory=dict)

    def __getitem__(self, key: str):
        return self.data[key]

    @property
    def search(self) -> dict:
        return self.data["search"]

    @property
    def agent(self) -> dict:
        return self.data["agent"]

    @classmethod
    def load(cls, explicit: str | None = None, home: Path | None = None) -> "Config":
        home = home or default_home()
        data = copy.deepcopy(DEFAULTS)
        paths = [home / "config.toml", Path("overmind.toml")]
        if explicit:
            if not Path(explicit).exists():
                raise FileNotFoundError(explicit)
            paths.append(Path(explicit))
        for p in paths:
            if p.exists():
                with open(p, "rb") as f:
                    _merge(data, tomllib.load(f))
        cfg = cls(home=home, data=data)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if type(self.search.get("backlog", True)) is not bool:
            raise ValueError("search.backlog must be a boolean")
        if type(self.search["workers"]) is not int or self.search["workers"] < 1:
            raise ValueError("search.workers must be a positive integer")
        for role, names in self.data["roles"].items():
            for n in names:
                if n not in self.data["models"]:
                    raise ValueError(f"roles.{role} names unknown model {n!r}")
        # Roles left empty default to every configured model.
        for role in ("planner", "prover", "verifier"):
            if not self.data["roles"].get(role):
                self.data["roles"][role] = list(self.data["models"])
        if not self.data["roles"].get("explorer"):  # explorers are sub-agents: the provers, unless said otherwise
            self.data["roles"]["explorer"] = list(self.data["roles"]["prover"])


def read_env_file(path: str | Path) -> dict[str, str]:
    """Parse KEY=VALUE lines (dotenv style)."""
    out = {}
    for line in Path(path).expanduser().read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.removeprefix("export ").strip()
        out[k] = v.strip().strip('"').strip("'")
    return out

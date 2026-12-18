# Overmind

A framework for attacking mathematical theorems with a tree of goals and subgoals,
worked on by different language models in isolated jails. Proofs are accepted only
after an independent check: the Lean kernel where a formal statement exists,
otherwise unanimous review by other models.

Design: [docs/DESIGN.md](docs/DESIGN.md).

## Requirements

- Linux with [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`)
- Python ≥ 3.11 (standard library only)
- Optional: a Lean 4 toolchain (elan) and a project with Mathlib already built

## Setup

```sh
python3 -m overmind init --mathlib ~/neo --python-libs sympy,mpmath,numpy,networkx
python3 -m overmind doctor
```

`init` writes `~/.overmind/config.toml`. It detects:

- **z.ai GLM** from `GLM_API_KEY` / `GLM_BASE_URL` in `~/.hermes/.env`. The config
  stores the file path and variable names; the key is read at call time.
- **Codex** from the Codex CLI's ChatGPT login in `~/.codex/auth.json` (read-only).
- **Lean** from `~/.elan/toolchains`, and Mathlib from the project given with
  `--mathlib` (its `.lake/packages` is mounted read-only into jails).
- `--python-libs` installs packages into `~/.overmind/toolchains/pylibs`, shared
  read-only with every jail.

`doctor` checks the jail's isolation, each toolchain inside a jail, and each model.

## Exact and empirical requirements

**Exact** is the default for existing and new runs. Use it for full specifications,
proofs and Lean statements. **Empirical** produces a reviewed result for a stated
population and observation window. Workers must give scope, evidence and limitations,
and distinguish missing data from exclusions. If observations cannot be verified,
the worker records what is missing. The write-up keeps these leads separate from
accepted findings. The API retains the internal success status `proved` for compatibility.

```sh
python3 -m overmind run "Index public-source networks above USD 1,000,000 in this daily snapshot" \
  --requirement empirical --evidence networks.csv --parallelism 2
```

In **New run**, attach a UTF-8 text snapshot up to 500 KB. Include dates, units,
source references and the fields needed to apply the filters. Every selected
agent can see the snapshot, including Neon when selected. Worker networking stays
off by default. Choosing empirical mode does not fetch live data.

**Running** shows occupied slots and opens live task details. **Pending** shows
queued jobs and other work currently eligible on the graph. Select a pending task
to locate its goal or strategy. Subgoals gated on an unchecked strategy become
eligible after review. Each run can use up to `search.workers` simultaneous jobs.
The scheduler checks the graph when work finishes and at least once per second
while waiting. It counts individual explorations and referees against the limit,
even when one decision requests several. A paused run can resume a partial review.

## Optional Gemini 4 Neon planning and review

Sign in to the official Antigravity CLI with `agy login` and check `agy models`
for Gemini 4 Neon. Use your own Google AI Ultra account on a personal installation.

```sh
python3 -m overmind run "..." --orchestrator neon:high --subagents glm,codex
python3 -m overmind neon-review RUN_ID
python3 -m overmind neon-review --file proof.md --effort high
```

With `agy` on the server PATH, select **Gemini 4 Neon** under **Orchestrator**
in the dashboard. Each planning task sends the goal and planning notes to Google
via the official agent in a temporary workspace. It can delegate the goal, order
explorations or propose a split. Overmind validates the plan and schedules the
selected workers. Neon effort defaults to medium. Planning uses the task timeout
and counts as a job. Its tokens are excluded from the dashboard totals.

The separate `neon-review` command sends the report (including goal context) or selected file to Google for
an independent mathematical review. Use trusted inputs you can share. The command
runs `agy` with its own sandbox and settings in a temporary directory outside
Overmind's worker jails. It prints feedback without changing the run's verdict.
Effort defaults to medium and also supports low, high and xhigh.

[Google's terms](https://antigravity.google/terms/) permit calling the official
CLI as a subagent. OAuth stays inside Antigravity. Overmind does not expose Neon
as a general inference backend. [Gemini CLI consumer sign-in ended June 18, 2026](https://developers.google.com/gemini-code-assist/docs/deprecations/code-assist-individuals).

## Use

```sh
# informal statement: proofs are refereed by other models
python3 -m overmind run "Every tournament has a Hamiltonian path." \
    --context "A tournament is a directed graph with exactly one edge between each pair of vertices."

# with a Lean statement: a kernel-checked proof settles it
python3 -m overmind run "For every natural number n, n(n+1) is even." \
    --formal "∀ n : ℕ, 2 ∣ n * (n + 1)"

python3 -m overmind runs                 # list runs
python3 -m overmind status RUN --attempts
python3 -m overmind resume RUN           # continue after a pause or Ctrl-C
python3 -m overmind report RUN -o proof.md
python3 -m overmind show ATTEMPT         # a task's files and transcript
python3 -m overmind jail -- ls -la /     # see what a worker can see
```

## Web UI

```sh
python3 -m overmind serve          # http://localhost:8377
```

- **Tree**: the goal tree, live. Goals are cards, strategies are pills; colour and
  label show open / working / in review / proved / refuted / abandoned, and the
  winning path of a proved goal is drawn in green. Drag to pan, scroll to zoom.
- **Detail panel**: the selected goal's statement, assumptions, proof or
  counterexample, referee notes, budget, and every task run on it. Click a task for
  its transcript and the files it was given and left behind.
- **Activity**: the run's event log and what each worker is doing now (tick
  "tool calls" to follow every command).
- **Steering**: start, pause, stop and create runs; on a goal, add a hint, add your
  own strategy (its glue is refereed like any other), change difficulty or the models
  allowed on it, abandon it, or reopen it with a fresh budget.

Runs started from the UI are driven by the server process and stop with it; runs
started from the CLI appear in the UI and can be steered from it too. The server
listens on localhost only and every API call needs a per-process token, since the
page can start model work. Mathematics is shown as plain text (no LaTeX rendering).

## Orchestrator, sub-agents and effort

Each run has a team. The **orchestrator** model directs it: for every non-trivial
goal it decides to *decompose* it into subgoals, to *explore* first (it orders
ideation, computation, counterexample-search or lemma-test subtasks, run in parallel
by sub-agents, and is called again with their findings), or to hand it *direct* to
one worker. Its instructions favour splitting. **Sub-agents** are the models its
subtasks go to: they prove, referee and explore.

Choose the team when creating a run, in the UI's New run dialog or on the CLI:

```sh
python3 -m overmind run "..." --orchestrator codex:high --subagents glm,codex:medium
```

`MODEL:EFFORT` sets the thinking effort for models that accept one (`overmind doctor`
lists the levels; Codex takes low/medium/high/xhigh/max, GLM's is not adjustable).
Subgoals inherit the team; a goal's Settings dialog changes it from that goal down.
Anything left unchosen falls back to `[roles]` in the config.

Useful `run` options: `--plan-first` (decompose the root immediately),
`--models prover=codex` (restrict a role for this run), `--max-jobs`,
`--max-minutes`, `--difficulty`.

Exit status: 0 if the statement was proved or refuted, 2 if the run paused or failed.

## Configuration

`~/.overmind/config.toml`, then `./overmind.toml`, then `--config FILE`; later files
override earlier ones. See [overmind.example.toml](overmind.example.toml) for every
setting. The ones that shape a run:

| Setting | Default | Meaning |
|---|---|---|
| `roles.prover` / `planner` / `verifier` | all models | who may play each role, in preference order |
| `search.workers` | 4 | concurrent jailed tasks |
| `search.max_depth` | 3 | decomposition depth below the root |
| `search.max_direct_attempts` | 3 | prove/repair attempts per goal |
| `search.max_expansions` | 2 | planning rounds per goal |
| `search.orchestrate_first` | true | non-trivial goals go to the orchestrator before any proof attempt |
| `search.max_explore_rounds` / `max_explorations` | 2 / 4 | exploration rounds per goal, subtasks per round |
| `search.planners` | 2 | independent orchestrators per round, when several are allowed |
| `search.verifiers` | 2 | referees per proof; all must accept |
| `search.require_formal` | false | goals with a Lean statement need a Lean proof |
| `search.max_jobs` / `max_minutes` | 80 / 180 | budget per `run` or `resume` |
| `sandbox.network` | false | give jails network access |

## What "proved" means

- `PROVED/formal`: checked by the Lean kernel against the statement you supplied.
- `PROVED/reviewed`: accepted by every referee model. Treat this as a candidate
  proof that survived adversarial review, not as a verified theorem.

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

The suite uses real jails and scripted models; it needs `bwrap`, and a Lean
toolchain for the checker tests. It makes no network calls.

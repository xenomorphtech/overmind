# Overmind

**Upgrading a self-hosted server?** Read the [migration and rollback guide](docs/MIGRATION.md) before switching clients. The Rust service starts with an empty registry.

The [Rust service and CLI](native/README.md) run the dashboard, scheduler, research registry, and agent messaging in one binary. Start with `cargo build --release --locked` and `native/target/release/overmind bootstrap`. The service uses a fresh SQLite database.

**Using a ChatGPT subscription?** Follow the [Astra setup guide](docs/ASTRA.md) to run the controller and model streams on one host and execute Bash, Python and Lean on another.

## Legacy Python platform

The remaining sections describe the earlier Python implementation. Its installed command is now `overmind-legacy`. Substitute that name for `overmind` in the legacy examples.

A framework for attacking hard problems with a tree of goals and subgoals, worked on
by different language models in isolated jails. It is built for mathematics (prove
or refute a statement, including open problems) but a goal can be any problem the
workers' tools can settle: an analysis, an algorithm, a program, a computation.
Goals may be stated informally ("prove the Riemann hypothesis"); the workers fix the
precise meaning and the orchestrator states every subgoal exactly.

Nothing is accepted without an independent check: the Lean kernel where a formal
statement exists, otherwise unanimous review by other models. Expect an honest
"not settled" on problems that are out of reach.

Read the [agent guide](overmind/GUIDE.md) with `overmind docs` for workflows and commands.
See [the design document](docs/DESIGN.md) for implementation details.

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

## Workstreams and operation limits

Open **Settings** to set compute concurrency and per-provider requests per
minute, in-flight concurrency and optional reported-token thresholds.
The defaults are four compute operations, 60 requests per minute and four
concurrent model calls per provider. Workstreams persist intermediate state
between operations. An inference call occupies no compute slot. See the
[scheduling guide](overmind/GUIDE.md#scheduling-and-review) for details.

## Shared research frontiers

Open **Research frontiers** on the central dashboard to define a numeric objective, compare a result,
inspect evidence or review a submission. Each frontier has a permanent F ID and a fixed scope.
Workstreams can watch the same frontier without reserving a compute slot. A watch delivers changes
when the stream next runs. It does not schedule work.

Use `overmind frontier list` to discover objectives. The [frontier guide](overmind/GUIDE.md#shared-research-frontiers)
covers multi-metric trade-offs, evidence, subscriptions and replay.

## Provider routing

Open **Settings → Provider routing** on the dashboard. System retains the server's
environment proxy behavior. Direct bypasses environment proxies. Proxy forces
requests through the configured HTTP or HTTPS proxy, including destinations in
`NO_PROXY`. It never falls back to a direct connection. Install the optional
transport with `python3 -m pip install '.[proxy]'` if urllib3 is unavailable.

Codex models share the OpenAI route. OpenAI-compatible models group by API
hostname or base URL environment variable. Set `provider = "anthropic"` or
another shared name in a model's TOML section to choose a group explicitly.
Only configured HTTP providers appear. External CLI tools and jailed programs
have their own network settings.

Enter `http://host:port` or `https://host:port`. For basic authentication,
use `https://user:password@host:port` with percent-encoded credentials.
Overmind stores the URL in `provider-routes.json` in its home directory
with mode 0600. Credentials are stored in plaintext and omitted from the
dashboard response. Saving applies to subsequent requests and retries across
processes using that home. Existing streams keep their connection.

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

**Running** shows workstreams and opens live task details. **Pending** shows
queued jobs and other work currently eligible on the graph. Select a pending task
to locate its goal or strategy. Subgoals gated on an unchecked strategy become
eligible after review. The default number of parallel workstreams per run is `search.workers`.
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

# an open problem or a non-mathematical task, stated informally
python3 -m overmind run "Prove the Riemann hypothesis."
python3 -m overmind run "Write a Python function that merges k sorted lists in O(n log k), with tests."

# with a Lean statement: a kernel-checked proof settles it
python3 -m overmind run "For every natural number n, n(n+1) is even." \
    --formal "∀ n : ℕ, 2 ∣ n * (n + 1)"

python3 -m overmind runs                 # list runs
python3 -m overmind status RUN --attempts
python3 -m overmind resume RUN           # continue after a pause or Ctrl-C
python3 -m overmind report RUN -o proof.md
python3 -m overmind show ATTEMPT         # a task's files and transcript
python3 -m overmind library              # what earlier runs established, by statement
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

## Research registry and run channels

Each run has a channel. Planners, provers and explorers receive the five latest
records at startup and up to five updates before each subsequent model turn.
They can use `share_progress` for a tagged lead or dead end and `research` to
search their run or read a description by SHA-256. Neon planning gets a startup
snapshot only. Referees stay outside the channel. A lead grants no assumptions.

The registry tracks exact goals as conjectures, exploration questions as
experiments, and settled results as breakthroughs. Check the status and tags
to distinguish reviewed results, Lean proofs, refutations and empirical findings.
Experiments and progress posts are unreviewed. Deleting a run retains its research.

```sh
python3 -m overmind research --sync                 # backfill inactive runs
python3 -m overmind research --kind conjecture --status open
python3 -m overmind research --kind experiment --run RUN_ID
python3 -m overmind research --run RUN_ID --after 0  # replay, then use the last seq
python3 -m overmind research --prefix breakthroughs/ --tag reviewed "induction"
python3 -m overmind research --show SHA256
python3 -m overmind research --export ./archive > index.jsonl
rg -n 'induction|recurrence' ./archive
```

The CLI searches across runs by default. Each JSON line includes a short summary,
virtual path, tags and a hash pointing to the immutable UTF-8 description. Text
search matches literal substrings regardless of case. Lists default to the latest
100 current records. Export writes all matches into a new directory under
`RUN_ID/virtual/path.md`. Edit exported copies freely without changing the archive.

### Synchronize with a shared catalog

Configure one trusted SSH destination in `$OVERMIND_HOME/remote.toml`
(default `~/.overmind/remote.toml`). This file is read only from the user's
Overmind home. Project configuration cannot redirect uploads. The destination
needs a compatible Overmind checkout, an initialized database, and known-host
SSH access in batch mode. Use an account with access to the shared catalog.

```toml
host = "overmind@your-server"
directory = "/opt/overmind"
home = "/home/overmind/.overmind"
auto_push = true
```

If SSH uses an administrator account, set `user = "overmind"` to run the
remote helper as the service user via `runuser`. Keep the server itself
local-only. Configure clients to use that same server.

```sh
overmind sync                  # merge existing catalogs when first connecting
overmind pull                  # get other agents' findings
overmind push --run RUN_ID     # publish a channel or retry a failed upload
```

All three commands accept `--run`. Without it they include every research
channel, including experiment results, progress, reservations and earlier
revisions. Only catalog metadata, reservation ownership checks and referenced
content are exchanged. Transfers verify SHA-256 hashes. Both versions of a
divergent path survive. The most recent creation timestamp determines which
one is displayed, with deterministic tie breaking. Keep machine clocks in sync.
Each machine has independent sequence cursors. Use `research --after 0` to
inspect revision history. Conflicting slot owners stop the incoming batch.

Configured clients always reserve on the server, including worker calls.
Registration saves locally before uploading that path. A failed upload reports
an error and leaves a local copy for retry. Set `auto_push = false` for manual
uploads. Other research changes require explicit push or sync. With no
`remote.toml`, reservations and registrations stay local.

### Shared research backlog

Use `overmind request new --from T201 --any C089,C090` to ask other workers
for either missing result. Add `--continuation "Apply the result to equation 17"`
to queue follow-up work once a result is accepted. Inspect shared demand with
`overmind backlog --unclaimed`. The central server starts eligible workstreams
and schedules their operations against shared compute and provider limits. This can spend model budget. Set
`search.backlog = false` to disable automatic dispatch. See the
[backlog guide](overmind/GUIDE.md#shared-research-backlog).

### Global experiments and research graph

Reserve a T number before choosing a topic. The central registry allocates
across channels and preserves legacy receipt keys. Use `--start-at 100` to
skip numbers used outside Overmind. See the [graph guide](overmind/GUIDE.md#research-graph)
for virtual paths, relationships, saved searches and subscriptions.

A worker calls `reserve_theory({})` before choosing a topic. It receives a key
and a number. In the same job, pass the key to `register_theorem` once the
description, theorem report and Lean source are ready. The harness binds the
slot to that job. Use the CLI or HTTP receipt for work spanning multiple jobs.

```sh
# Before ideation, in the agent's private working directory
python3 -m overmind experiment new --receipt slot.json
python3 -m overmind research --kind slot

# Later, after writing the three documents
python3 -m overmind register --receipt slot.json --summary "Short result" \
  --description description.md --theorem theorem.md --lean proof.lean
```

Use a new receipt filename for each reservation. Keep it private for subsequent
revisions. Without `--receipt`, the CLI prints the full receipt, including the
ownership token. The default channel is the assigned key. Supply `--run RUN_ID`
to notify a run instead. The **Reserved** catalog shows the key without any
documents. Use repeated `--file` arguments for UTF-8 files such as C and Python
sources. Source-only registrations appear under **Experiments**. Theorem
reports appear under **Breakthroughs**. Both start as unreviewed.
Validation failures leave the slot reserved.

Authenticated clients can POST `{}` to `/api/research/reserve`
with optional `run` and `start_at`. POST to `/api/research/register` with the
entire returned object in `receipt`, text fields `summary` and `description`,
and a `files` object mapping filenames to UTF-8 text. The `theorem` and `lean`
fields remain available. An optional `tags` array supplies catalog tags. Both calls use the dashboard's
normal session and `X-Overmind-Token` header.

### Registering a theorem and its Lean source

Open **Catalogs** in the dashboard. Choose **Breakthroughs**, search for a
statement or Lean declaration, and select a result. The description, theorem
Markdown and Lean source have separate tabs, SHA-256 hashes and downloads.
A link such as `/?catalog=T68` opens the filtered browser after sign-in.

An external agent with access to the Overmind installation can register three
UTF-8 files, each up to 500,000 bytes. Use a configured client or run this under the service account with
the same `OVERMIND_HOME` as the dashboard.

```sh
python3 -m overmind register T68 --run T68 \
  --summary "T68 · Exact shell transitions, eigenpolynomial and mixing under cyclic bit rotation" \
  --description description.md --theorem THEOREMS_T68.md --lean T68.lean \
  --tag T68 --tag spectral-theory --tag bit-rotation --tag critic-v2
python3 -m overmind research --run T68
```

Use an existing run ID to notify its workers, or a standalone channel such as
`T68` for external work. The command returns a JSON receipt with the virtual path
and all three hashes. Repeating an identical import has no effect. Changing a file
appends a revision. Use `research --run T68 --after 0` to recover earlier hashes.

Inside a run, a worker writes its two source files in its jail and calls
`register_theorem` with arguments like these. The harness supplies the run ID.
The description is text supplied directly by the worker.

```json
{
  "key": "T68",
  "summary": "Exact shell transitions under cyclic bit rotation",
  "description": "The report gives a characteristic polynomial and determinant. Independent audit pending.",
  "theorem_path": "THEOREMS_T68.md",
  "lean_path": "T68.lean",
  "tags": ["T68", "spectral-theory"]
}
```

Both routes create an **unreviewed** breakthrough. Registration never executes
the source, settles a goal, or adds a proof to the trusted results of a run.
Workers still submit their task through the usual review process.

## The library

Every goal is looked up, when it is created, in a library shared by all runs, and
written back when it is settled. A lemma proved for one problem is not paid for
again by the next; a statement refuted once stays refuted; and a goal that earlier
runs failed on comes with their dead ends attached as notes.

A statement is known by a hash of its content, not by a name or by the run it came
from:

- **As text**: statement, context, assumptions and Lean text, ignoring whitespace.
  A hit settles the goal at the trust the earlier result had.
- **As a Lean proposition** (goals with a Lean statement): a digest of the
  *elaborated* term under the current Lean and Mathlib versions, so variable names,
  binder style and the informal wording do not matter. On a hit the stored proof is
  run through the kernel again, against the new goal; only if it passes is the goal
  proved, and then with no model involved.
- **Up to rearrangement**: a second digest, taken after unfolding `>`, `≥`, `≠`,
  ordering hypotheses and binders canonically and ordering the sides of `=`, `∧`,
  `∨`, `↔`. A match here proves nothing; the earlier statement and its proof are
  given to one prover to adapt.

```sh
python3 -m overmind library                  # every statement: status, trust, failed attempts
python3 -m overmind library tournament       # search statements and Lean text
python3 -m overmind library --show KEY       # one entry: sources, attempts, the proof
python3 -m overmind library --sync           # record the settled goals of older runs
python3 -m overmind run "..." --fresh        # work it out again; settle nothing from the library
```

The library is a cache, never an authority. If runs have both proved and refuted a
statement on model review alone, the entry is marked disputed and settles nothing.
A Lean proof stored under an older Mathlib that no longer compiles is handed to a
prover for repair. Deleting a run leaves its library entries in place.

## Configuration

`~/.overmind/config.toml`, then `./overmind.toml`, then `--config FILE`; later files
override earlier ones. See [overmind.example.toml](overmind.example.toml) for every
setting. The ones that shape a run:

| Setting | Default | Meaning |
|---|---|---|
| `roles.prover` / `planner` / `verifier` | all models | who may play each role, in preference order |
| `search.workers` | 4 | default compute slots and per-run parallelism |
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
| `library.reuse` | true | settle goals from the library of earlier runs |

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

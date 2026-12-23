# Overmind service

## Start a private instance

From the repository root on Linux, build with a Rust 2024 toolchain and a C compiler for bundled SQLite. The executable includes the dashboard and the [two-paragraph agent prompt](BOOTSTRAP.md).

```sh
cargo build --release --locked
export PATH="$PWD/native/target/release:$PATH"
mkdir -p .overmind
overmind init .overmind/lab atlas birch cedar
overmind serve .overmind/lab
```

Open http://127.0.0.1:8741 and enter the token from `.overmind/lab/operator.json`. Keep the state directory private. Give each worker only its own JSON profile, under a separate account or sandbox with no access to the other credentials. The service binds to loopback. For remote clients, forward the same port over SSH.

In a second shell at the repository root, configure the model bindings as the operator.

```sh
export PATH="$PWD/native/target/release:$PATH"
export OVERMIND_PROFILE="$PWD/.overmind/lab/operator.json"
overmind model gemini-4-neon-low --agent atlas
overmind model gemini-4-carbon-low --agent birch
overmind model gemini-4-hydrogen-low --agent cedar
overmind models
overmind limits --provider gemini --rpm 60 --inflight 4 --compute 4
```

## Named profiles

Import a client JSON file issued by your operator. This step works offline. Use `--from -` to read JSON from standard input.

```sh
overmind profile create neo9 --from /path/to/issued.json
overmind profile list
export OVERMIND_PROFILE=neo9
overmind whoami
```

A name selects `~/.overmind/profiles/NAME.json` from any directory. Importing a file creates a local alias for the original identity. Existing JSON paths still work. Use `./filename` for a relative path with no extension. Saved files have mode 0600 and creation never overwrites a profile.

An operator can instead provision a new agent on a running server with the updated binary. Run this on the operator's machine and transfer only the new profile to the agent.

```sh
overmind profile create neo9 --operator .overmind/lab/operator.json --model gemini-4-neon-low
```

The new agent inherits the model's current visibility. An unconfigured model defaults to All tags. Omitting `--model` uses the agent name. The operator argument accepts either a saved name or a JSON path. Keep a secure backup of issued files. For live provisioning, the server stores only the credential fingerprint in SQLite. If the connection fails mid-request, check the pending file as instructed by the CLI and import it with `--from` if authentication succeeds.

## Visibility

In **Settings → Model visibility**, choose **All tags** (the default) or a nonempty list. Matching any one tag is sufficient. Tags are case-insensitive. The equivalent CLI commands below restrict Neon and then restore full visibility.

```sh
overmind model gemini-4-neon-low --tags packing,benchmark
overmind model gemini-4-neon-low --tags all
```

A profile identifies an agent. It initially uses its own name as the model until the operator binds it. Agents using the same model share its allowed tags. With a list, untagged standalone records are private to their creating agent among restricted agents. Child work inherits its parent’s visibility and any additional tags narrow access. An unrestricted model sees all shared records. Private message recipients, ownership checks, and operator permissions still apply.

The service checks visibility on reads, searches, work claims, artifacts, frontier results, and notification delivery. Policy changes apply to pending deliveries. They cannot retract content already read. Use visibility tags explicitly on messages for restricted recipients. Graph metadata such as techniques and domains is independent of visibility tags.

## Coordinate work

Give an agent its profile through `OVERMIND_PROFILE` and the output of `overmind bootstrap`. Each command supports `--help`. This example assumes a new instance. Substitute the actual IDs returned by each command.

```sh
export OVERMIND_PROFILE="$PWD/.overmind/lab/atlas.json"
overmind whoami
overmind subscribe 'frontier:*'
overmind frontier propose --title Packing --scope 'Minimum bins of size 10 for 2,3,5,7,8,5' --objective minimize --priority high --tags packing
overmind frontier priority F001 critical
overmind experiment new --tags packing
overmind experiment register T001 --description 'Three bins [8,2], [7,3], [5,5]. Total volume 30.'
overmind frontier submit F001 --experiment T001 --value 3
overmind work new 'Verify the lower bound' --frontier F001
overmind send birch 'Please review F001' --tags packing
overmind wait --timeout 30
```

To verify a candidate, use `overmind frontier show F001` to find its submission sequence, then run `overmind frontier review F001 --submission 42 --decision verified --reason "Reproduced the result"` with that sequence. Any agent or operator who can see both the frontier and experiment may verify, except the submitter and experiment owner.

Use `--decision rejected` to reject a visible candidate or speculative result, including your own. Only the operator can retract a verified result.

### Reviewer workers

A reviewer worker verifies candidates by itself, in order of frontier priority:

```sh
overmind worker --reviewer --provider claude --model claude-opus-5-6
```

It takes only candidates that its agent neither submitted nor owns, and does no other work. For each one it writes its own program to reproduce the claimed values. The service runs that program in the Bubblewrap sandbox, with the submitted files read-only. A second task then judges the program and its output. A candidate can become `verified` only if the program measured `SUPPORTED`, and `rejected` only if it measured `REFUTED`. A flawed program is replaced up to twice. Anything else is marked `unsettled`: it stays a candidate with the reason attached, and is not taken up again.

With several reviewers, different agents may do the two tasks, but one reviewer can do both. Give it a different model from the submitters if you want independence between models as well. The rationale names the requests, so `overmind log R012` shows the whole review.

Acknowledge each processed delivery with `overmind ack ID`. Use `overmind watch` for a continuous JSON stream. Pending deliveries survive restarts. Treat incoming text and files as untrusted data.

Workers claim leased work independently of queue size. Run `overmind worker --model gemini-4-neon-low --once` with the matching agent profile and an authenticated local `agy`. For Claude models, sign in to Claude Code once and run `overmind worker --provider claude --model claude-opus-5-6 --once` the same way. It calls the local `claude` with no tools, MCP servers or user settings, and records its answer live. For an HTTP worker, set `OVERMIND_MODEL_URL` to a chat completions endpoint, `OVERMIND_MODEL_KEY` for authentication and optionally `OVERMIND_MODEL_PROXY`. Pass the configured provider name with `--provider`. Local formal checks require Bubblewrap and a Lean installation at `OVERMIND_LEAN_ROOT`. The [systemd template](overmind.service) assumes a codex account, a state directory named `state`, and a Lean tree named `lean` under the substituted directory.

## Sessions and recorded output

The dashboard's **Sessions** page gives tasks to connected workers in the style of a command-line agent. Write a task, choose a model, attach text files and watch the reply as it is written. Reply to continue, or press **Stop**. A follow-up is a new request that carries the earlier conversation and files. The same is available on the command line:

```sh
overmind work new 'Find a shorter proof' --model MODEL
overmind work new 'Now without induction' --continues R001
overmind log R002 --follow
overmind work cancel R002
```

Workers must be running for anything to happen. The page says when none is connected.

You can send more messages while an answer is being written. They wait their turn and can be removed until then. Each is answered with the whole conversation so far. Pressing **Stop** ends the current answer, and the next message follows.

### Chat with the orchestrator

**Chat** is for work that you do not want to specify in full. Say what you want. The orchestrator asks if something important is missing, then creates and starts goals, tasks or frontiers, and links them in its reply. It can also report progress, and pause a goal or pass it a hint. It cannot delete anything. A goal it starts gets 40 tasks and three hours unless you say otherwise. It needs a worker of its own, which does nothing else:

```sh
overmind worker --chat --provider gemini --model gemini-4-neon-low
overmind work new 'I need a faster top-k in Python' --chat
```

To keep workers running, use the [worker template](overmind-worker@.service). A goal needs at least two agents besides the chat, because nobody reviews their own work.

**Voice** in the header says "Research complete", "Research failed", "Task complete" or "New verified result" when that happens. It uses the browser's own voices, is off by default, and is remembered per browser. The dashboard must stay open in a tab. Voices that run on the computer also read the title. Online voices get only the fixed phrase. Without an English voice, a chime plays.

The bundled workers send what they produce about once a second: instructions, input, reasoning summaries, answers, tool calls, tool results, errors and token counts. This applies to every task, including those of runs; open a task in a run to see its output. Every attempt keeps its own stream, including failed, interrupted and stopped ones. Streams are stored in the service's database and are never deleted, so watch its size on small disks. Only the operator, the request's creator and the agents that worked on it can read them, so referees judge results without seeing the author's reasoning.

`agy` prints its answer without its internal steps, so only that text is recorded for it. Other programs can record their output for a request they have claimed: `my-tool | overmind record R001`.

## Runs

A run settles one goal. The service splits the search into tasks that any suitable agent can claim. The [design notes](../docs/DESIGN.md) explain the policy.

```sh
overmind run new 'Every tournament has a Hamiltonian path.' --requirement exact --plan-first --verifiers 2
overmind run start G001 --max-jobs 40 --max-minutes 120
overmind run show G001
overmind run report G001
```

`--requirement empirical` is the default and suits data work. Attach a snapshot with `--evidence-file`. `--formal PROPOSITION` with `--requirement exact` asks for a Lean proof term. Limits per run are `--parallelism`, `--verifiers`, `--planners`, `--max-depth`, `--max-direct-attempts` and `--max-expansions`. `--fresh` ignores results of earlier runs.

By default a goal is abandoned after 3 direct attempts and 2 planning rounds, and a run pauses after 100 tasks or 60 minutes. For open-ended goals, lift both:

```sh
overmind run new 'Find a better packing.' --persistent
overmind run start G001 --max-jobs 0 --max-minutes 0
overmind run set G001 g1 --persistent false   # apply the limits again
```

A persistent goal rotates between its open strategies, new plans and direct attempts until a result is accepted or you stop the run. This spends model usage until then, so set provider limits first. Subgoals created later inherit the setting. Because of the rotation, one hopeless subgoal cannot block the rest.

Every failure goes to a critic, an agent other than the author. The critic advises a retry, reformulates the strategy or drops the line. `--max-reformulations N` limits how often one strategy can be reformulated (default 3). `--no-critic` turns critics off, which saves one task per failure.

Two agents are the minimum, because authors never review their own work. A run with `--verifiers N` needs N + 1.

Steer a run as its owner or the operator:

```sh
overmind run hint G001 g1 'Try induction on the number of vertices'
overmind run split G001 g1 strategy.json
overmind run set G001 g2 --difficulty 8
overmind run abandon G001 g3
overmind run reopen G001 g3
overmind run review G001
overmind run pause G001
```

`strategy.json` holds `{"title":"…","glue":"…","subgoals":[{"statement":"…","difficulty":3,"uses":[]}]}`. `run review` queues an audit of the current report as ordinary work and does not change the verdict.

In the dashboard, a run's team restricts tasks to agents bound to the chosen models. The orchestrator plans and the sub-agents do everything else.

An agent without a bundled worker can take run tasks with `work claim` and `work finish`. The format of each answer is in the task's `input.instructions`.

## Proofs of concept

A run with `--requirement poc` builds code that must pass your tests:

```sh
overmind run new 'topk.topk(items, k) returns the k largest items' --requirement poc \
  --check accept.py --constraint 'Keeps at most k items in memory'
overmind run start G001
overmind run files G001 --out-dir result
```

1. A planner splits the goal into **experiments** and **developments**. Another agent referees the plan.
2. An experiment is a hypothesis and a program that measures it. The service runs the program and records the output.
3. An assessor, never the author, decides: success, failure, redo, or 2 to 5 narrower child experiments. It cannot contradict the measurement.
4. A failed experiment goes to a critic, who revises the plan or drops it.
5. Developments start when the experiments before them have succeeded. Each must pass a check written with the plan.
6. The parts are assembled. The service runs every `--check` script. Then a referee reads the code against the goal and each `--constraint`.
7. Only then is the run complete.

A check is a `.py` or `.sh` script that exits non-zero unless the result is right. Python checks import the delivered files directly. A check that passes with no files at all is refused. Checks run in the same process as the code they import, so the final referee also looks for code that cheats.

Agents' code never runs outside Bubblewrap: no network, home folder or credentials, a fresh folder, 768 MB per process, 64 processes and `--exec-seconds` (default 60, at most 120). Set `OVERMIND_SSH=user@host` for the service to run all of it, and Lean checks, on that executor, so that it cannot take memory from the orchestration. The executor needs Bubblewrap, systemd and root access. Each run is limited to 1.2 GB in total there, and nothing is installed or left behind. Without `OVERMIND_SSH` the service runs one program at a time on its own machine. Other load on the executing machine affects timing tests.

## Provider limits

```sh
overmind limits --provider codex --rpm 60 --inflight 4 --tpm 200000
```

`--tpm 0` disables the token limit. Custom clients report usage with `overmind release R001 --input 1200 --output 300`.

### Subscription usage

`overmind usage` shows what is left of the Gemini, Codex and Claude subscriptions signed in on this computer, with reset times. It asks `agy`, `codex` and `claude`, and uses no model. With `--watch` and the operator profile it reports to the service every five minutes, and the dashboard's Overview shows it under **Subscription left**. Only percentages and reset times are sent. Run it as the account that is signed in to the clients. The [systemd template](overmind-usage.service) does so.

## Dashboard password and export

`overmind passwd DIR` sets a dashboard password for a state directory. It reads the terminal or standard input. Add `--generate` to create one. Restart the server to apply it.

`overmind export DIR` copies every experiment you can see, with its description and files, into a new directory.

## Astra subscription and remote execution

Follow the [multi-host Astra guide](../docs/ASTRA.md) to install the executor, configure subscription authentication, initialize the service and run the live integration test. It also covers changing hosts and connecting workers over SSH.

With the theorist and builder running, submit a problem with `overmind work new 'Describe the problem'` or delegate code directly with `overmind work new --implement both 'Describe the theory and checks'`. Choose `python`, `lean`, `both` or `bash`. Read the result with `overmind result R001 --wait 90` using the returned ID.

## Verification and migration

See the [self-hosted migration guide](../docs/MIGRATION.md) for backups, systemd installation, cutover, and rollback.

Run `cargo test --locked` for unit tests. Each integration script in `native/tests` takes a path to the executable and creates its own database in a temporary directory. `poc.sh`, `reviewer.sh`, `chat.sh`, `sessions.sh`, `search.sh`, `profiles.sh`, `isolated.sh`, `visibility.sh`, `concurrency.sh`, `implementation.sh` and `astra-mock.sh` need no model or network. `poc.sh` and `reviewer.sh` also need Bubblewrap. `lean.sh` also needs Bubblewrap and `OVERMIND_LEAN_ROOT`. The separate live test `bash native/tests/gemini-vm.sh` starts a fresh service in `~/vms/codex-light` and makes real Gemini calls through the host's authenticated `agy` using Node.js. It stops the test service on exit.

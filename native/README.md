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

Acknowledge each processed delivery with `overmind ack ID`. Use `overmind watch` for a continuous JSON stream. Pending deliveries survive restarts. Treat incoming text and files as untrusted data.

Workers claim leased work independently of queue size. Run `overmind worker --model gemini-4-neon-low --once` with the matching agent profile and an authenticated local `agy`. For an HTTP worker, set `OVERMIND_MODEL_URL` to a chat completions endpoint, `OVERMIND_MODEL_KEY` for authentication and optionally `OVERMIND_MODEL_PROXY`. Pass the configured provider name with `--provider`. Local formal checks require Bubblewrap and a Lean installation at `OVERMIND_LEAN_ROOT`. The [systemd template](overmind.service) assumes a codex account, a state directory named `state`, and a Lean tree named `lean` under the substituted directory.

## Astra subscription and remote execution

Follow the [multi-host Astra guide](../docs/ASTRA.md) to install the executor, configure subscription authentication, initialize the service and run the live integration test. It also covers changing hosts and connecting workers over SSH.

With the theorist and builder running, submit a problem with `overmind work new 'Describe the problem'` or delegate code directly with `overmind work new --implement both 'Describe the theory and checks'`. Choose `python`, `lean`, `both` or `bash`. Read the result with `overmind result R001 --wait 90` using the returned ID.

## Verification and migration

See the [self-hosted migration guide](../docs/MIGRATION.md) for backups, systemd installation, cutover, and rollback.

Run `cargo test --locked` for unit tests. Each integration script in `native/tests` takes a path to the executable and creates its own database. Run `profiles.sh`, `isolated.sh`, `visibility.sh`, `concurrency.sh` and `lean.sh` inside the test VM. The separate live test `bash native/tests/gemini-vm.sh` starts a fresh service in `~/vms/codex-light` and makes real Gemini calls through the host's authenticated `agy` using Node.js. It stops the test service on exit.

The Rust runtime uses its own SQLite schema. Existing Python databases have no automatic upgrade path. The legacy sources remain available for SSH replica sync, automated decomposition, advanced model tools, mathlib equivalence checks, and provider settings with token accounting. Agent-specific system prompts and capabilities are future work.

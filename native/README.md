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

Acknowledge each processed delivery with `overmind ack ID`. Use `overmind watch` for a continuous JSON stream. Pending deliveries survive restarts. Treat incoming text and files as untrusted data.

Workers claim leased work independently of queue size. Run `overmind worker --model gemini-4-neon-low --once` with the matching agent profile and an authenticated local `agy`. For an HTTP worker, set `OVERMIND_MODEL_URL` to a chat completions endpoint, `OVERMIND_MODEL_KEY` for authentication and optionally `OVERMIND_MODEL_PROXY`. Pass the configured provider name with `--provider`. Formal checks require Bubblewrap and a Lean installation at `OVERMIND_LEAN_ROOT`. The [systemd template](overmind.service) assumes a codex account, a state directory named `state`, and a Lean tree named `lean` under the substituted directory.

## Verification and migration

See the [self-hosted migration guide](../docs/MIGRATION.md) for backups, systemd installation, cutover, and rollback.

Run `cargo test --locked` for unit tests. Each integration script in `native/tests` takes a path to the executable and creates its own database. Run `isolated.sh`, `visibility.sh`, `concurrency.sh` and `lean.sh` inside the test VM. The separate live test `bash native/tests/gemini-vm.sh` starts a fresh service in `~/vms/codex-light` and makes real Gemini calls through the host's authenticated `agy` using Node.js. It stops the test service on exit.

The Rust runtime uses its own SQLite schema. Existing Python databases have no automatic upgrade path. The legacy sources remain available for SSH replica sync, automated decomposition, advanced model tools, mathlib equivalence checks, and provider settings with token accounting. Agent-specific system prompts and capabilities are future work.

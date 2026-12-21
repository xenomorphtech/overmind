# Set up Astra with a remote executor

Use this guide for a new Linux controller and a separate Linux executor. You can change either host without editing Overmind's source. Run the Bash examples from the repository root on the controller unless a step names another machine.

| Host | Runs here | Needs access to |
| --- | --- | --- |
| Controller | Rust service, SQLite, dashboard, theorist and builder workers, subscription streams | ChatGPT over HTTPS and the executor over SSH |
| Executor | A fresh sandbox for each Bash, Python or Lean program, including formal checks | Local systemd, Bubblewrap and the installed toolchains |
| Optional workstation | Browser or CLI | Controller over SSH |

The [Astra worker](../overmind/astra.py) uses Overmind's [direct streaming OAuth client](../overmind/models/codex.py). It reads the controller user's ChatGPT login from `~/.codex/auth.json`. The executor receives program source over stdin. It needs neither model credentials nor Overmind profiles. Program outputs can become part of subsequent model inputs.

## 1. Prepare the controller

Use a complete checkout, including `.cargo/config.toml`, `native/` and `overmind/`. Install a current stable Rust toolchain with Cargo and Rust 2024 support, a C compiler for bundled SQLite, Python 3.11+, OpenSSH client, Bash and CA certificates. The tests also use `jq` and GNU `timeout`.

```bash
cargo build --locked
python3 -c 'from overmind.models import Codex'
bash native/tests/implementation.sh
```

The last command checks queue routing and result retrieval in a disposable instance without using the subscription. The launcher uses the debug build. Keep the Python package importable from the worker's working directory even if you install the Rust binary elsewhere.

Sign in with `codex login` under the account running the workers and choose ChatGPT. Use a file-backed login. Check that `test -r "$HOME/.codex/auth.json"` succeeds. Overmind reads OAuth tokens directly and does not refresh them. A readable file alone cannot confirm the session is valid. The live test below checks this.

## 2. Prepare the executor

Choose a trusted, dedicated host. Formal verification relies on its Lean installation and returned axiom report. The reference [runner](../native/remote-run) uses systemd as PID 1, cgroup resource controls, Bubblewrap with user namespaces, a merged `/usr` layout and an account allowed to launch system services. The examples use root for installation and service creation. The sandbox runs programs as UID and GID 65534.

On a Debian or Ubuntu executor with systemd, run these commands as root.

```bash
apt-get update
apt-get install -y bash python3 bubblewrap util-linux coreutils
command -v systemd-run prlimit bwrap python3
```

Install a complete Lean 4 toolchain on the executor for Lean work. With elan already installed under the executor account, run these commands to install and locate the tested version.

```bash
elan toolchain install leanprover/lean4:v4.37.0
elan run leanprover/lean4:v4.37.0 lean --print-prefix
```

Record the absolute prefix containing `bin/lean` and `lib/lean`. Lean core is available in the sandbox. The runner does not mount Mathlib or a persistent project. Bash and Python can run without Lean.

On the **controller**, configure SSH for the executor. For example, add this entry to `~/.ssh/config` after substituting your own hostname and key path.

```sshconfig
Host om-exec
    HostName compute.example.org
    User root
    Port 22
    IdentityFile ~/.ssh/overmind_executor
    IdentitiesOnly yes
```

Authorize the corresponding public key on the executor and verify its host key on first connection. Use one SSH alias or `user@host` as the destination. SSH flags belong in the SSH config.

```bash
export OVERMIND_SSH=om-exec
ssh "$OVERMIND_SSH" hostname
ssh -o BatchMode=yes "$OVERMIND_SSH" true
```

Install a copy of the runner. Change the path after `--ro-bind` in the Lean branch of the **installed copy** if your prefix differs. Keep the sandbox destination `/lean` unchanged. This example stages a new file and replaces the installed runner on success.

```bash
ssh "$OVERMIND_SSH" 'set -e
  install -d /usr/local/bin
  tmp=$(mktemp /usr/local/bin/overmind-run.XXXXXX)
  cat > "$tmp"
  bash -n "$tmp"
  chmod 0755 "$tmp"
  mv -f "$tmp" /usr/local/bin/overmind-run' < native/remote-run
# If needed, edit /usr/local/bin/overmind-run on the executor now.
```

The installed path is fixed in both clients. Repeat any site-specific Lean path adjustment after replacing the runner. For persistent deployments, use a dedicated SSH identity restricted to the runner's three supported commands. Keep unrestricted installation access separate.

## 3. Check execution before spending subscription quota

Run these probes from the controller. Expect `65534`, `42` and `42` respectively, each with exit status zero.

```bash
printf '%s\n' 'id -u' | ssh -T -o BatchMode=yes "$OVERMIND_SSH" /usr/local/bin/overmind-run bash
printf '%s\n' 'print(6 * 7)' | ssh -T -o BatchMode=yes "$OVERMIND_SSH" /usr/local/bin/overmind-run python
printf '%s\n' '#eval 6 * 7' | ssh -T -o BatchMode=yes "$OVERMIND_SSH" /usr/local/bin/overmind-run lean
```

Each program starts with a temporary filesystem and isolated network. The runner caps memory at 1200 MiB, tasks at 48, CPU at one core, runtime at 40 seconds and logs at 64 KiB. Oversized logs cause exit 66. The builder returns up to 4000 characters per language. These limits apply per invocation. Size concurrency for the executor's available memory.

To exercise delegation, Bash and formal verification end to end, run the following optional test. It **uses real subscription calls** and a temporary database on port 18958. Set `TEST_PORT` to choose another port.

```bash
export ASTRA_MODEL=gpt-6.3-astra
bash native/tests/astra-vm.sh
```

## 4. Initialize a persistent controller once

Save the following as `.overmind/astra.env` after running `mkdir -p .overmind`. Replace the SSH alias and model with your own. Source this file from the checkout root in each controller shell.

```bash
export OVERMIND_SSH=om-exec
export ASTRA_MODEL=gpt-6.3-astra
export PATH="$PWD/native/target/debug:$PATH"
export state="$PWD/.overmind/astra"
export OVERMIND_PROFILE="$state/theorist.json"
```

Create a fresh state directory and bind both workers. The temporary service below handles setup only. Change port 8741 here if occupied. The generated profiles record the port.

```bash
source .overmind/astra.env
(
  set -e
  overmind init "$state" theorist builder --port 8741
  export OVERMIND_PROFILE="$state/operator.json"
  overmind serve "$state" &
  server=$!
  trap 'kill "$server" 2>/dev/null || true; wait "$server" || true' EXIT
  for i in {1..50}; do
    if overmind whoami >/dev/null 2>&1; then break; fi
    sleep .1
  done
  overmind model "$ASTRA_MODEL" --agent theorist
  overmind model "$ASTRA_MODEL" --agent builder
  overmind limits --provider codex --rpm 30 --inflight 2 --compute 2
)
```

The worker provider is `astra`. Its inference limit key is `codex`. The example limits are starting values. Keep the state directory private. It includes credentials and the database. For an existing instance, reuse its profiles and state, and apply the model and limit commands with its operator profile. The development launcher expects `theorist.json` and `builder.json`.

## 5. Start and use Overmind

In controller terminal A, start the service and both workers. Repeat this step after a restart. Ctrl-C stops the group.

```bash
source .overmind/astra.env
native/astra-dev.sh "$state"
```

In controller terminal B, submit a problem and read its result. Use the ID printed by `work new` for each request.

```bash
source .overmind/astra.env
overmind whoami
overmind work new 'Prove 0 + n = n for every natural number. Delegate Python checks and a Lean proof.'
overmind result R001 --wait 120
```

The theorist can call `request_implementation` and `result` directly. The builder polls for implementation jobs. You can also request code directly.

```bash
id=$(overmind work new --implement both 'Check 0 + n = n for n from 0 to 100 and prove the identity for Nat.' | jq -er .id)
overmind result "$id" --wait 90
```

Choose `python`, `lean`, `both` or `bash`. A timeout returns the current status. Repeat `overmind result "$id" --wait 90` to keep waiting. A completed implementation includes source, exit codes and output under `result.checks`. A successful program is evidence. For service-verified proof status, use a formal run.

```bash
goal=$(overmind run new addition --requirement exact --formal '∀ n : Nat, 0 + n = n' | jq -er .run)
overmind run start "$goal"
overmind run show "$goal"
```

Repeat the last command until the run settles. Look for `status: proved` and `proof.via: lean`. The service checks the proof independently on the configured executor.

## Changing hosts

- **New executor** — Install the runner and repeat the probes. Update `OVERMIND_SSH` in the environment file, then restart the service and workers. The controller keeps its database and profiles. The service reads this variable for formal checks and the builder reads it for generated code. If unset, the service uses its local Lean configuration and the builder refuses to start. SSH errors never cause local execution.
- **New controller** — Build the same source revision, sign in there and verify SSH from that account. For continuity, stop the old workers and service, then transfer the entire private state directory securely with permissions preserved, including any SQLite sidecar files. Keep the same port and adjust the environment file's paths. Start only the new instance. For a fresh registry, follow step 4 instead.
- **Remote dashboard** — From your workstation, run `ssh -N -L 8741:127.0.0.1:8741 user@controller.example.org`. Open `http://127.0.0.1:8741` and use the operator token. Adjust both ports if you changed the service port. The service stays bound to loopback.
- **Separate worker hosts** — Run the service alone with `overmind serve "$state"`. On each worker host, build the same checkout, set up the subscription login and forward the service port as above. Give each worker only its own profile and set `OVERMIND_PROFILE` to its path. Run `overmind worker --provider astra --model "$ASTRA_MODEL"` for the theorist and append `--implementation` for the builder. The builder and service each need SSH access to the executor. Use the same local port as the profile URL. The combined launcher is for a shared development controller.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| OAuth 401 or an expired token | Renew the ChatGPT login under the worker account. Confirm the file exists in that account's home and rerun the live test. |
| `No module named overmind.astra` | Start the worker at the checkout root or set `PYTHONPATH` to that directory. |
| Request remains queued | Check `overmind work list`, the builder's `whoami`, tag visibility and the worker logs. Ordinary workers skip implementation jobs. |
| Unknown provider or model mismatch | Check `overmind models` as operator. Bind the same model ending in `-astra` as the worker flag and configure limits under `codex`. |
| Runner exits before producing output | Repeat the probes as the actual service user. Check SSH batch login, systemd permissions, Bubblewrap user namespaces and executable paths. |
| Lean works interactively but fails in Overmind | Check the mounted toolchain prefix in the installed runner and the service's `OVERMIND_SSH`. Shell aliases and executor login PATH do not select the sandbox compiler. |

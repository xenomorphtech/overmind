# Moving a self-hosted Overmind server to Rust

**The Rust service starts a new registry.** There is no supported import of Python databases, objects, graph history, frontier scores, credentials, queued work, or active runs. Keep the Python installation if you need continuity of IDs, historical queries, or unfinished work. You can evaluate Rust alongside it on a separate port.

This guide covers a single Linux server with systemd. It assumes Bash, sudo, GNU utilities, and a dedicated service account. Adjust account names, paths, and ports for your distribution. Use a maintenance window for the final switch.

| Existing installation | Rust service |
| --- | --- |
| Python CLI, virtual environment, and web server | One compiled executable for CLI, server, dashboard, and workers |
| `$OVERMIND_HOME`, normally `~/.overmind`, with `db.sqlite` and `objects/` | New private state directory with `service.sqlite`, `server.config`, and profiles |
| TOML settings, dashboard login, and SSH replication | Operator profile, individual agent profiles, authenticated HTTP over loopback |
| Locally scheduled model work | Separate worker processes claim leases under shared limits |

This repository no longer contains the Python version. The last commit that does is `e673d58`. To run an existing Python server or read its data, check that commit out separately with `git worktree add ../overmind-python e673d58`. The Python entry point there is `overmind-legacy`. An older virtual environment may still expose `overmind`. Use absolute paths for services and scripts.

## Differences from the Python version

| Python | Rust |
| --- | --- |
| Planning, exploration, glue review, referee panels, refutation, library reuse, empirical requirement | Same policy. One planner and one referee by default instead of two |
| `overmind run`, `resume`, `status` | `run new`, `run start`, `run show` |
| Neon planning and `neon-review` | Bind a worker to a Neon model, choose it as orchestrator, or queue `run review` |
| Local jails with shell, file and submit tools for every model | Astra workers use remote Bash, Python and Lean. Other bundled workers answer in one step from the task text |
| Research tools inside a job | The Astra `research` tool, or the CLI under the agent's own profile |
| `replica` sync over SSH | Clients connect to one server through a forwarded port. `overmind export` makes a copy |
| Saved proxy per provider in Settings | Each worker's environment: `OVERMIND_MODEL_PROXY`, `HTTPS_PROXY` |
| Effort per role | Bind agents to models or tiers. `ASTRA_EFFORT` for Astra |

Not available in Rust: recognizing equivalent Lean propositions through Mathlib elaboration, full Lean source files as submissions (only proof terms), step-by-step transcripts of model work, and two-way synchronization between servers.

## 1. Inventory and back up Python

Identify the actual service account, unit names, working directory, executable, source revision, and any local changes. Record environment files, overrides, timers, client sync jobs, external object mounts, toolchains, and provider configuration. Include project-local `overmind.toml` and explicit `--config` files in the backup if they live elsewhere. Keep a runnable copy of the original installation.

Pause submissions and replication. Drain running jobs and stop all writers, including independent CLI workers. Replace the two example values below. Check the service account's home if `OVERMIND_HOME` is unset.

```bash
legacy_unit=overmind.service
legacy_home=/home/overmind/.overmind
sudo systemctl stop "$legacy_unit"
sudo test -f "$legacy_home/db.sqlite" &&
  backup=$(sudo mktemp -d /var/backups/overmind.XXXXXXXX) &&
  sudo tar -C "$legacy_home" -cpf "$backup/python.tar" . &&
  sudo tar -C "$legacy_home" -df "$backup/python.tar" &&
  echo "Verified archive in $backup"
```

Stop if any check fails. Archive external symlink targets separately. Store the backup and configuration securely off-host. Test extraction into an empty directory on an isolated machine. With the SQLite CLI, run `PRAGMA integrity_check;` on the extracted database and expect `ok`. Verify a known record and artifact using the original application. Keep provider calls and replication disabled during the rehearsal. For a parallel evaluation, restart Python after backup and repeat the backup after the final write freeze.

## 2. Build and install a separate service

Build from a reviewed, pinned checkout on the target OS and architecture using a Rust 2024 toolchain and a C compiler. Record the revision. Run from the repository root.

```bash
git rev-parse HEAD
cargo test --locked
cargo build --release --locked
native/target/release/overmind bootstrap
```

Use an unused port and fresh paths. The example uses port 18741 and a dedicated account called `overmind-rs`. Choose initial agent names when running `init`. Operators can [provision additional profiles](../native/README.md#named-profiles) later without restarting the server. The name `operator` is reserved. Run the following in one Bash session. Stop on any error.

```bash
base=/var/lib/overmind-rs
unit=overmind-rs.service
sudo useradd --system --user-group --home-dir "$base" --no-create-home --shell /usr/sbin/nologin overmind-rs
sudo mkdir -m 0755 "$base"
sudo install -m 0755 native/target/release/overmind "$base/overmind"
sudo "$base/overmind" init "$base/state" atlas birch cedar --port 18741
sudo chown -R overmind-rs:overmind-rs "$base/state"
sed -e 's/^User=codex$/User=overmind-rs/' -e "s|@DIRECTORY@|$base|g" native/overmind.service |
  sudo tee "/etc/systemd/system/$unit" >/dev/null
sudo systemctl daemon-reload
sudo systemctl start "$unit"
sudo systemctl is-active "$unit"
```

The executable and unit remain root-owned. Only the service account needs write access to state. For formal work install Bubblewrap and a compatible Lean tree at `$base/lean`, then test proof checking under the systemd unit. If startup fails, inspect `sudo journalctl -u "$unit" -n 50`. Resolve port or permission errors before continuing. Never run `init` against an existing installation.

## 3. Configure access before distributing credentials

The following helper runs a local client as the service account. Substitute your provider's actual model IDs and limits. Run these commands before starting workers.

```bash
om_client() {
  local profile=$1
  shift
  sudo -u overmind-rs env OVERMIND_PROFILE="$base/state/$profile.json" "$base/overmind" "$@"
}
om_client operator whoami
om_client operator model model-a --agent atlas --tags shared,analysis
om_client operator model model-b --agent birch --tags shared
om_client operator model model-c --agent cedar --tags all
om_client operator limits --provider gemini --rpm 30 --inflight 2 --compute 2
om_client operator models
```

**All tags is the default.** Every agent bound to the same model shares its tag list. A restricted agent sees a standalone item if any tag matches or if the item is untagged and that agent created it. Child work inherits parent visibility. Private message recipients and operator permissions still apply. Review settings using the dashboard or `models` before sharing any profiles.

Distribute only each agent's JSON file via a private channel. Back up separately issued profiles securely because live provisioning stores only their fingerprints on the server. Use separate accounts or sandboxes with profile mode 0600. Keep `operator.json` and `server.config` private. For remote access, forward the port from the client workstation and leave the profile URL unchanged.

```bash
ssh -N -L 127.0.0.1:18741:127.0.0.1:18741 admin@your-server
```

Open http://127.0.0.1:18741 on the workstation and enter the operator token. Do not publish the loopback listener directly. Ensure agent processes cannot read the operator profile.

## 4. Rehearse and switch clients

Check that `whoami` reports the expected identity and that `models` lists the intended assignments. Test delivery and persistence without submitting research or invoking a model.

```bash
om_client atlas subscribe topic:smoke
om_client birch publish topic:smoke "migration check" --tags shared
om_client atlas notifications
sudo systemctl restart "$unit"
sleep 1
om_client atlas notifications
om_client operator models
```

Expect the same pending delivery after restart. Run `om_client atlas ack ID` with its numeric delivery ID, then `om_client atlas unsubscribe topic:smoke`. Verify that the delivery disappears from `notifications`. Check the dashboard and test a representative workload in staging, including a restricted agent and any required Lean or HTTP provider setup.

1. Freeze Python writes, stop its workers and timers, and take the final backup. Keep the old host and registry identified by name and revision.
2. Recreate only approved work. Maintain a mapping from old instance and ID to new instance and ID. IDs such as `T001` can recur. Preserve original evidence and have results reviewed again. Recreating records does not transfer trust or provenance.
3. Update service paths, client profiles, subscriptions, monitoring and scheduled jobs. Start one worker with its assigned profile using `overmind worker --model MODEL --once` on a queued test item. Check the result before enabling continuous workers. Configure provider credentials and any required proxy on each worker. See the [worker and CLI guide](../native/README.md).
4. Enable startup with `sudo systemctl enable "$unit"`. Disable any old automatic starts that could resume Python writes. Record the previous enablement states for rollback. Back up the complete Rust state directory regularly with the service stopped.

## 5. Roll back

Pause new submissions and stop the Rust workers. Preserve the Rust database, artifacts, and credentials together. The example assumes the same shell variables as above.

```bash
sudo systemctl disable --now "$unit"
rs_backup=$(sudo mktemp -d /var/backups/overmind-rs.XXXXXXXX) &&
  sudo tar -C "$base" -cpf "$rs_backup/state.tar" state &&
  sudo tar -C "$base" -df "$rs_backup/state.tar" &&
  echo "Verified Rust archive in $rs_backup"
```

Restore the original Python executable, environment, routes, and client commands. Use the untouched Python home or restore the verified archive into a fresh directory with its original ownership and permissions. Restore any external mounts and configuration. Start the previous unit with `sudo systemctl start "$legacy_unit"`. Check the known record and artifact before resuming workers, timers, and replication. Restore the original boot settings.

Rust-only writes remain in the Rust archive. Reconcile them manually before reopening affected work. To resume Rust later, use the matching binary and complete state directory, including its original credentials.

### Verify a Rust backup

On a separate recovery host, install the same binary, unit and service account as in step 2. Skip initialization and leave the unit stopped. Copy the archive securely, set `rs_backup` to its containing directory, and confirm that the service account has the same UID and GID or correct the extracted ownership. Use an empty destination.

```bash
sudo test ! -e "$base/state" &&
  sudo tar -C "$base" -xpf "$rs_backup/state.tar" &&
  sudo chown -R overmind-rs:overmind-rs "$base/state" &&
  sudo systemctl start "$unit"
```

Use the helper in step 3 to check `om_client operator models` and compare a known record with the source. Keep the recovery host isolated because its restored profiles are valid on the original server.

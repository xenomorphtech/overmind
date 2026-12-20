#!/bin/bash
# Explicit live test. Runs real Gemini calls through the host's logged-in agy.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
vm=${OVERMIND_VM:-"$HOME/vms/codex-light"}
"$vm/start.sh"
for _ in {1..30}; do
  if "$vm/ssh.sh" true 2>/dev/null; then break; fi
  sleep 1
done
cd "$root"
cargo build --locked --release
dir=$("$vm/ssh.sh" 'mktemp -d ~/workspace/overmind.XXXXXXXX')
[[ $dir =~ ^/home/codex/workspace/overmind\.[a-zA-Z0-9]+$ ]] || exit 1
unit="om-test-${dir##*.}"
cleanup(){ "$vm/ssh.sh" "sudo systemctl stop $unit" || true; }
trap cleanup EXIT
"$vm/ssh.sh" "set -e
cd '$dir'
cat >overmind
chmod 700 overmind
./overmind init state atlas birch cedar --port 18941
sudo systemd-run --unit=$unit --uid=codex --working-directory='$dir' '$dir/overmind' serve state
export OVERMIND_PROFILE=state/operator.json
for i in {1..40}; do ./overmind whoami >/dev/null 2>&1 && break; sleep .1; done
./overmind model gemini-4-neon-low --agent atlas
./overmind model gemini-4-carbon-low --agent birch
./overmind model gemini-4-hydrogen-low --agent cedar
./overmind frontier propose --title 'Packing test' --scope 'Minimize the number of bins of capacity 10 for items 2,3,5,7,8,5. Include a valid packing as evidence.' --objective minimize --priority high --target 3" < native/target/release/overmind
logs=$(mktemp -d)
echo "Guest directory $dir"
echo "Host test logs $logs"
cd "$logs"
node "$root/native/tests/gemini.mjs" "$vm/ssh.sh" "$dir"

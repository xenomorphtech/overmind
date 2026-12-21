#!/bin/bash
# Start the service and two workers for an already initialized dev instance.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${OVERMIND_SSH:?set the executor SSH destination}"
export PATH="$PWD/native/target/debug:$PATH"
state=$(realpath "${1:-devstate}")
model=${ASTRA_MODEL:-gpt-6.3-astra}
pids=()
cleanup() {
    trap - EXIT INT TERM
    kill "${pids[@]}" 2>/dev/null || true
    wait || true
}
trap cleanup EXIT
trap 'exit 0' TERM INT
export OVERMIND_PROFILE="$state/theorist.json"
overmind serve "$state" &
pids+=("$!")
for _ in {1..50}; do
    if overmind whoami >/dev/null 2>&1; then break; fi
    sleep .1
done
kill -0 "${pids[0]}"
overmind whoami
OVERMIND_PROFILE="$state/builder.json" overmind worker --provider astra --model "$model" --implementation &
pids+=("$!")
overmind worker --provider astra --model "$model" &
pids+=("$!")
wait -n

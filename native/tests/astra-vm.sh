#!/bin/bash
# Live subscription test. Run from repository root in the controller VM.
set -euo pipefail
: "${OVERMIND_SSH:?set the executor SSH destination}"
export PATH="$(dirname "$(realpath "${1:-native/target/debug/overmind}")"):$PATH"
export PYTHONPATH="$PWD"
dir=$(mktemp -d)
cd "$dir"
cleanup() {
    for pid in ${worker:-} ${server:-}; do kill "$pid" 2>/dev/null || true; done
    wait || true
    rm -rf "$dir"
}
trap cleanup EXIT
overmind init data theorist builder --port "${TEST_PORT:-18958}"
overmind serve data &
server=$!
export OVERMIND_PROFILE=data/operator.json
for _ in {1..50}; do overmind whoami >/dev/null 2>&1 && break; sleep .1; done
for agent in theorist builder; do
    overmind model "${ASTRA_MODEL:-gpt-6.3-astra}" --agent "$agent"
done
overmind limits --provider codex --inflight 2
export OVERMIND_PROFILE=data/theorist.json
OVERMIND_PROFILE=data/builder.json overmind worker --provider astra --model "${ASTRA_MODEL:-gpt-6.3-astra}" --implementation &
worker=$!
overmind work new 'Prove that 0 + n = n for every natural number. Request one implementation in both Python (check 0 through 100) and Lean (prove the general theorem). Retrieve the result and summarize it in one sentence.'
timeout 300 overmind worker --provider astra --model "${ASTRA_MODEL:-gpt-6.3-astra}" --once
overmind show R001 | jq -e '.status=="satisfied" and .owner=="theorist"'
overmind show R002 | jq -e '.creator=="theorist" and .owner=="builder" and .status=="satisfied" and (.result|fromjson|.checks|.python.exit==0 and .lean.exit==0)'
overmind work new --implement bash 'Run a Bash script that prints the sum of 1 through 10.'
overmind result R003 --wait 120 | jq -e '.result.checks.bash|.exit==0 and (.output|contains("55"))'
overmind run new addition --requirement exact --formal '∀ n : Nat, 0 + n = n'
overmind run start G001
timeout 180 overmind worker --provider astra --model "${ASTRA_MODEL:-gpt-6.3-astra}" --once
overmind run show G001 | jq -e '.status=="proved" and .goals[0].proof.via=="lean"'

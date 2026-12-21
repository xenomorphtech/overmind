#!/bin/bash
# Queue routing and retrieval without a model or executor.
set -euo pipefail
bin=$(realpath "${1:-native/target/debug/overmind}")
dir=$(mktemp -d)
cd "$dir"
trap 'kill "${server:-}" 2>/dev/null || true; rm -rf "$dir"' EXIT
"$bin" init data theorist builder --port "${TEST_PORT:-18959}"
"$bin" serve data &
server=$!
export OVERMIND_PROFILE=data/theorist.json
for _ in {1..50}; do "$bin" whoami >/dev/null 2>&1 && break; sleep .1; done
"$bin" work new --implement both 'test theory' | jq -e '.id=="R001"'
"$bin" work new 'ordinary task' | jq -e '.id=="R002"'
"$bin" work claim | jq -e '.id=="R002"'
"$bin" result R001 | jq -e '.status=="queued" and .result==null'
"$bin" result R001 --wait 10 >result &
reader=$!
export OVERMIND_PROFILE=data/builder.json
"$bin" work claim --implementation | jq -e '.id=="R001" and .implement=="both"'
"$bin" work finish R001 '{"checks":{"python":{"exit":0},"lean":{"exit":0}}}'
wait "$reader"
jq -e '.status=="satisfied" and .result.checks.python.exit==0 and .result.checks.lean.exit==0' result

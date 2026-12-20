#!/bin/bash
set -euo pipefail
bin=$(realpath "${1:-./overmind}")
export OVERMIND_LEAN_ROOT=$(realpath "${OVERMIND_LEAN_ROOT:-lean}")
d=$(mktemp -d)
cd "$d"
pid=
trap 'if [[ -n $pid ]]; then kill "$pid" || true; fi; rm -rf "$d"' EXIT
"$bin" init state model --port 18936
"$bin" serve state &
pid=$!
export OVERMIND_PROFILE=state/model.json
for _ in {1..40}; do if "$bin" whoami >/dev/null 2>&1; then break; fi; sleep .1; done
"$bin" run new "addition" --requirement exact --formal "1 + 1 = 2"
"$bin" run start G001
"$bin" work claim |jq -e '.id=="R001"'
if "$bin" work finish R1 "by sorry"; then exit 1; fi
if "$bin" work finish R1 "by exact False.elim"; then exit 1; fi
"$bin" work finish R1 "by rfl" |jq -e '.status=="satisfied"'
"$bin" library addition | jq -e '.[0].trust=="formal"'
"$bin" run show G001|jq -e '.status=="proved" and .goals[0].proof.via=="lean"'

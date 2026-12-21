#!/bin/bash
set -euo pipefail
bin=$(realpath "${1:-./overmind}")
d=$(mktemp -d)
cd "$d"
export HOME="$d"
pid=
trap 'if [[ -n $pid ]]; then kill "$pid" || true; fi; rm -rf "$d"' EXIT
deny() { if "$@" >/dev/null 2>&1; then echo "unexpected success" >&2; exit 1; fi; }
start() {
  "$bin" serve data &
  pid=$!
  for _ in {1..40}; do
    if OVERMIND_PROFILE=data/operator.json "$bin" whoami >/dev/null 2>&1; then return; fi
    sleep .1
  done
  exit 1
}
"$bin" init data red --port 18947
"$bin" profile list | jq -e '.==[]'
"$bin" profile create admin --from - < data/operator.json
deny "$bin" profile create admin --from data/red.json
deny "$bin" profile create ../test --from data/red.json
deny "$bin" profile create bad --from data/server.config
deny "$bin" profile create bad --from data/red.json --operator admin
start
OVERMIND_PROFILE=admin "$bin" model neon --agent red --tags math >/dev/null
deny "$bin" profile create neo9 --operator data/red.json
deny "$bin" profile create red --operator admin
deny "$bin" profile create operator --operator admin
deny "$bin" profile create neo9 --operator admin --model 'bad model'
"$bin" profile create neo9 --operator admin --model neon
test "$(stat -c %a .overmind/profiles/neo9.json)" = 600
test "$(stat -c %a .overmind/profiles)" = 700
"$bin" profile list | jq -e '.==["admin","neo9"]'
export OVERMIND_PROFILE=neo9
cp data/operator.json neo9
"$bin" whoami | jq -e '.actor=="neo9" and .model=="neon" and .tags==["math"]'
OVERMIND_PROFILE=data/red.json "$bin" send neo9 check --tags math >/dev/null
kill "$pid"; wait "$pid" || true; pid=
start
cd data
"$bin" notifications | jq -e '.[0].event.text=="check"'
"$bin" send red reply --tags math >/dev/null
OVERMIND_PROFILE=red.json "$bin" notifications | jq -e '.[0].event.text=="reply"'
echo 'Named profiles passed'

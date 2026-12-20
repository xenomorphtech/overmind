#!/bin/bash
# Exercise more long polls than the HTTP pool can serve synchronously.
set -euo pipefail
bin=$(realpath "${1:-./overmind}")
d=$(mktemp -d)
cd "$d"
pid=
trap 'if [[ -n $pid ]]; then kill "$pid" || true; fi; rm -rf "$d"' EXIT
"$bin" init data agent{1..64} --port 18937
"$bin" serve data &
pid=$!
act() { local profile=$1; shift; OVERMIND_PROFILE="data/$profile.json" "$bin" "$@"; }
for _ in {1..40}; do if act operator whoami >/dev/null 2>&1; then break; fi; sleep .1; done
waiters=()
for n in {1..64}; do
  act "agent$n" subscribe 'frontier:*' >/dev/null
done
for n in {1..64}; do
  act "agent$n" wait --timeout 15 >"msg-$n" &
  waiters+=("$!")
done
sleep .25
timeout 4 env OVERMIND_PROFILE=data/operator.json "$bin" frontier propose --title sample --scope test --objective minimize >/dev/null
for pid2 in "${waiters[@]}"; do wait "$pid2"; done
jq -se 'length==64 and all(.[];length==1 and .[0].event.frontier=="propose")' msg-*
act agent1 ack 1 >/dev/null
timeout 5 env OVERMIND_PROFILE=data/agent1.json "$bin" watch > stream &
watcher=$!
act operator send agent1 hello >/dev/null
for _ in {1..50}; do [[ -s stream ]] && break; sleep .05; done
jq -se 'length==1 and .[0].event.text=="hello"' stream
kill "$watcher"; wait "$watcher" || :
act agent1 ack 2 >/dev/null
act agent1 wait --timeout 1 | jq -e 'length==0'
ids=()
for n in {1..64}; do
 act "agent$n" experiment new >"reserved-$n" &
 ids+=("$!")
done
for id in "${ids[@]}"; do wait "$id"; done
jq -se 'map(.id)|unique|length==64' reserved-*
echo '64 subscribers, concurrent reservations and watch passed'

#!/bin/bash
# All identities use real service credentials. Only operator can bind models.
set -euo pipefail
bin=$(realpath "${1:-./overmind}")
d=$(mktemp -d); cd "$d"
pid=
trap 'if [[ -n $pid ]]; then kill "$pid" || true; fi; rm -rf "$d"' EXIT
"$bin" init data alice bob charlie dana --port 18938
act(){ local agent=$1; shift; OVERMIND_PROFILE=data/$agent.json "$bin" "$@"; }
deny(){ if "$@" >/dev/null 2>&1; then echo "unexpected access: $*" >&2; exit 1; fi; }
start(){
  "$bin" serve data &
  pid=$!
  for _ in {1..40}; do if act operator whoami >/dev/null 2>&1; then return; fi; sleep .1; done
  exit 1
}
start
act operator model neon --agent alice >/dev/null
act operator model neon --agent dana >/dev/null
act operator model carbon --agent bob --tags all >/dev/null
act operator model hydrogen --agent charlie --tags hidden >/dev/null
act alice subscribe 'frontier:*' >/dev/null
act alice subscribe work >/dev/null
act alice subscribe topic:news >/dev/null
act bob frontier propose --title visible --scope "A" --tags shared,x --objective minimize >/dev/null
act bob frontier propose --title secret --scope "B" --tags hidden --objective minimize >/dev/null
act bob frontier propose --title untagged --scope "C" --objective minimize >/dev/null
act alice frontier propose --title personal --scope "D" --objective minimize >/dev/null
act bob experiment new --tags hidden >/dev/null
printf 'hidden file' >artifact.txt
act bob experiment register T1 --description "hidden measurement" --file artifact.txt >hidden
hidden_exp=$(act bob frontier submit F1 --experiment T1 --value 1 |jq .seq)
act bob experiment new --tags shared >/dev/null
act bob experiment register T2 --description "shared result" >shared
visible=$(act bob frontier submit F1 --experiment T2 --value 2 |jq .seq)
hidden_board=$(act bob frontier submit F2 --experiment T2 --value 3 |jq .seq)
act bob work new secret --priority critical --tags hidden >/dev/null
act bob work new private --priority critical >/dev/null
act bob work new shared --frontier F1 >/dev/null
act bob run new unseen --tags hidden >/dev/null
act bob run start G001 >/dev/null
act bob publish topic:news secret --tags hidden >/dev/null
act bob send alice forbidden --tags hidden >/dev/null
act bob send alice allowed --tags shared >/dev/null
act alice frontier list|jq -e 'length==4'
act operator model neon --tags shared,public >/dev/null
act alice frontier list|jq -e 'map(.id)|sort==["F001","F004"]'
act dana frontier list|jq -e 'map(.id)==["F001"]'
act charlie frontier list|jq -e 'map(.id)==["F002"]'
act bob frontier list|jq -e 'length==4'
act alice frontier show F1 |jq -e '.pending==1 and .entries[0].experiment=="T002"'
act alice frontier compare F1 --tier candidate --value 1.5|jq -e '.result=="improvement"'
act alice show F1 |jq -e '.pending==1 and (.links|length)==1'
act alice history F1|jq -e 'all(.[];.experiment!="T001")'
act alice search secret|jq -e 'length==0'
act alice notifications|jq -e 'all(.[];.event.id!="F002" and .event.id!="F003" and .event.experiment!="T001" and .event.text!="secret" and .event.text!="forbidden" and .event.request!="R001") and any(.[];.event.text=="allowed")'
act alice work list|jq -e 'map(.id)==["R003"]'
act alice run list|jq -e 'length==0'
act alice work claim|jq -e '.id=="R003"'
act alice read "$(jq -r .sha256 shared)" |jq -e '.text=="shared result"'
deny act alice model neon --tags all
deny act alice show /experiments/T1/
deny act alice read "$(jq -r .sha256 hidden)"
deny act alice read "$(jq -r '.files["artifact.txt"]' hidden)"
deny act alice frontier show F2
deny act alice history F2
for decision in verified rejected; do
  deny act alice frontier review F1 --submission "$hidden_exp" --decision "$decision" --reason hidden
  deny act alice frontier review F2 --submission "$hidden_board" --decision "$decision" --reason hidden
done
act alice frontier review F1 --submission "$visible" --decision verified --reason reproduced |
  jq -e '.actor=="alice" and (has("gained") or has("lost") | not)'
act alice frontier show F1 |jq -e '.leaders.verified[0].review.actor=="alice"'
deny act alice tag F2 --tags shared
deny act alice run show G001
deny act alice work claim R1
deny act alice experiment new --tags hidden
act operator model neon --tags other >/dev/null
deny act alice work finish R003 result
act alice notifications | jq -e 'all(.[];.event.id!="F001")'
kill "$pid"; wait "$pid" || :; pid=
start
act alice frontier list|jq -e 'map(.id)==["F004"]'
act operator model neon --tags all >/dev/null
act alice work finish R003 result >/dev/null
act alice frontier list|jq -e 'length==4'
act alice notifications|jq -e 'any(.[];.event.text=="forbidden")'
echo "Visibility checks passed"

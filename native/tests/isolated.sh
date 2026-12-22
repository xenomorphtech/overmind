#!/bin/bash
# Run in the guest. Uses a new DB, disposable client profiles and only loopback.
set -euo pipefail
bin=$(realpath "${1:-./overmind}")
d=$(mktemp -d)
cd "$d"
pid=
trap 'if [[ -n $pid ]]; then kill "$pid" || true; fi; rm -rf "$d"' EXIT
"$bin" init data red blue green --port "${TEST_PORT:-18935}"
act() { local profile=$1; shift; OVERMIND_PROFILE="data/$profile.json" "$bin" "$@"; }
start_server() {
 "$bin" serve data &
 pid=$!
 for _ in {1..40}; do if act operator whoami >/dev/null 2>&1; then return; fi; sleep .1; done
 exit 1
}
deny() { if "$@" >/dev/null 2>&1; then echo "unexpected success: $*" >&2; exit 1; fi; }
start_server
act red subscribe 'frontier:*' >/dev/null
act red subscribe frontier:F001 >/dev/null
act red wait --timeout 5 >delivery &
waiter=$!
act green frontier propose --title latency --scope ms --priority critical --objective minimize --target 3 >/dev/null
wait "$waiter"
jq -e 'length==1 and .[0].event.frontier=="propose"' delivery
act red ack 1 | jq -e .acknowledged
act blue send red "only red" >message
act green notifications | jq -e 'length==0'
act green ack 2 | jq -e '.acknowledged==false'
kill "$pid"; wait "$pid" || :; pid=
start_server
act red notifications |jq -e 'length==1 and .[0].event.text=="only red"'
act red ack 2 >/dev/null
act red notifications |jq -e 'length==0'
act red subscriptions |jq -e 'length==2'
act red unsubscribe 'frontier:*' >/dev/null
act red subscribe topic:team >/dev/null
act blue publish topic:team test >/dev/null
act red notifications |jq -e '.[0].event.text=="test"'
act green frontier priority F001 high >/dev/null
deny act blue frontier priority F001 low
act green frontier show F001 --at 1|jq -e '.priority=="critical"'
act red frontier show F001|jq -e '.priority=="high"'
act red experiment new >/dev/null
printf 'int main(void) {return 0;}' >test.c
act red experiment register T1 --description report --file test.c >receipt
act green read "$(jq -r '.files["test.c"]' receipt)"|jq -e '.text|contains("main")'
deny act blue experiment register T1 --description other
deny act red frontier submit F001 --experiment T1 --value NaN
act red frontier intent F001 --experiment T1 --value 1 --reason test >/dev/null
seq=$(act red frontier submit F001 --experiment T1 --value 3 |jq .seq)
deny act red frontier review F001 --submission "$seq" --decision verified --reason self
act blue frontier review F001 --submission "$seq" --decision verified --reason reviewed >/dev/null
act green frontier show F001 |jq -e --argjson seq "$seq" '.leaders.verified[0] | .seq==$seq and .review.actor=="blue"'
deny act blue frontier review F001 --submission "$seq" --decision rejected --reason retract
deny act red frontier review F001 --submission "$seq" --decision rejected --reason retract
act green frontier compare F001 --value 3.0000000000000000001 |jq -e '.result=="dominated" and .meets_target==false'
act red frontier submit F001 --experiment T1 --value 2 >/dev/null
seq2=$(act red frontier submit F001 --experiment T1 --value 2.0|jq .seq)
act operator frontier review F001 --submission "$seq2" --decision verified --reason reproduced >/dev/null
act operator frontier review F001 --submission "$seq2" --decision rejected --reason retracted >/dev/null
act red frontier list|jq -e '.[0].leaders.verified[0].values.value=="3" and .[0].intents==0'
delegated=$(act operator frontier submit F001 --experiment T1 --value 4 |jq .seq)
deny act operator frontier review F001 --submission "$delegated" --decision verified --reason submitter
deny act red frontier review F001 --submission "$delegated" --decision verified --reason owner
act red frontier review F001 --submission "$delegated" --decision rejected --reason withdraw >/dev/null
act operator experiment new >/dev/null
act operator experiment register T2 --description report >/dev/null
owned=$(act operator frontier submit F001 --experiment T2 --value 5 |jq .seq)
deny act operator frontier review F001 --submission "$owned" --decision verified --reason self
act blue frontier review F001 --submission "$owned" --decision verified --reason reproduced >/dev/null
spec=$(act red frontier submit F001 --experiment T1 --tier speculative --value 6 |jq .seq)
act blue frontier review F001 --submission "$spec" --decision rejected --reason unsupported >/dev/null
act red frontier propose --title tradeoff --scope measurements --metrics '{"time":"minimize","quality":"maximize"}' >/dev/null
for p in '{"time":"1","quality":"3"}' '{"time":"2","quality":"5"}' '{"time":"4","quality":"4"}'; do
 act red frontier submit F002 --experiment T1 --value "$p" >/dev/null
done
act red frontier show F002|jq -e '.counts.candidate==2'
act green subscribe technique:packing >/dev/null
act green subscribe domain:numbers >/dev/null
act red tag T1 --domain numbers --technique packing >/dev/null
act green notifications | jq -e '[.[] | select(.event.op=="tag")]|length==1'
act red show /domains/numbers/T1/ | jq -e '.id=="T001"'
act red show /related/F1/T1/ | jq -e '.id=="T001"'
act red link T1 contributes_to F1 >/dev/null
act blue search --related F1 --domain numbers|jq -e '.[0].id=="T001"'
act operator limits --compute 1 --provider gemini --rpm 1 --inflight 1 >/dev/null
act red work new baseline >/dev/null
act green work new linked --frontier F1 >/dev/null
act green work new child --depends-on R2 --priority critical >/dev/null
act red work claim |jq -e '.id=="R002"'
act blue work claim |jq -e '.id=="R001"'
deny act green work claim R3
act red acquire R2 >/dev/null
deny act blue acquire R1
act red release R2 >/dev/null
act blue acquire R1 --provider gemini >/dev/null
act blue release R1 >/dev/null
deny act red acquire R2 --provider gemini
deny act blue work finish R2 stolen
act red work finish R2 done >/dev/null
act green work claim |jq -e '.id=="R003"'
act blue work finish R1 done >/dev/null
act green work finish R3 done >/dev/null
act operator run new sample >/dev/null
act operator run start G001 >/dev/null
act operator run hint G001 g1 check >/dev/null
act blue work claim |jq -e '.input.notes[0].text=="check"'
act blue work finish R4 candidate >/dev/null
deny act blue work claim R5
act red work claim R5 >/dev/null
act red work finish R5 "ACCEPT reproduced" >/dev/null
act green run show G001|jq -e '.status=="proved" and .goals[0].proof.referees==["red"]'
echo "VM integration checks passed"

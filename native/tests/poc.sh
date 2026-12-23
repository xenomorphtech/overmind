#!/bin/bash
# The proof-of-concept pipeline end to end: a goal with tests is split into
# experiments and developments, experiments really run and succeed, fail or branch
# into child experiments, and only code that passes the goal's tests completes it.
# Agents are scripted. Every program runs in the service's sandbox.
set -euo pipefail
bin=$(realpath "${1:-native/target/debug/overmind}")
port=${TEST_PORT:-18963}
unset OVERMIND_LEAN_ROOT OVERMIND_SSH
dir=$(mktemp -d)
cd "$dir"
trap 'kill ${server:-} 2>/dev/null || true; wait || true; rm -rf "$dir"' EXIT
trap 'echo "failed at line $LINENO" >&2' ERR
"$bin" init data ann bob --port "$port" >/dev/null
"$bin" serve data 2>server.log & server=$!
act() { local who=$1; shift; OVERMIND_PROFILE=$dir/data/$who.json "$bin" "$@"; }
deny() { local want=$1; shift; if act "$@" >out 2>&1; then echo "allowed: $*"; return 1; fi; grep -q -- "$want" out || { cat out; return 1; }; }
for _ in {1..100}; do act operator whoami >/dev/null 2>&1 && break; sleep .1; done
# Claims the next task and checks its kind. The ID is left in $id.
take() { act "$1" work claim >task; jq -e --arg k "$2" '.task==$k' task >/dev/null || { echo "wanted $2:"; cat task; return 1; }; id=$(jq -r .id task); }
step() { take "$1" "$2"; act "$1" work finish "$id" "$3" >/dev/null; }
goals() { act operator run show G001 | jq -e "$1" >/dev/null || { act operator run show G001 | jq 'del(.goals[].notes)'; return 1; }; }
code() { jq -n --arg s "$2" --arg f "$1" '{files:{($f):$s},notes:"n"}'; }

# 1. A goal is added, with tests and constraints. Tests that prove nothing are refused.
echo 'print("ok")' >vacuous.py
deny 'tests nothing' ann run new 'Sort' --requirement poc --check vacuous.py
deny 'at least one --check' ann run new 'Sort' --requirement poc
cat >accept.py <<'PY'
import random
from topk import topk
rng = random.Random(1)
for _ in range(50):
    xs = [rng.randrange(1000) for _ in range(rng.randrange(1, 300))]
    k = rng.randrange(0, 20)
    assert topk(iter(xs), k) == sorted(xs, reverse=True)[:k], (xs, k)
print("50 cases")
PY
act ann run new 'topk.topk(items, k) returns the k largest items, largest first' --requirement poc \
  --check accept.py --constraint 'Keeps at most k items in memory' --exec-seconds 10 >/dev/null
act ann run start G001 >/dev/null

# 2. The goal is decomposed into experiments and development.
take ann plan
jq -e '.input.checks["accept.py"] and .input.constraints==["Keeps at most k items in memory"] and (.input.instructions|contains("PLANNER"))' task >/dev/null
deny 'split the goal' ann work finish "$id" '{"analysis":"easy","decision":"direct"}'
plan() { jq -n --arg c "$1" '{analysis:"speed is unknown",decision:"decompose",strategies:[{title:"Insertion",glue:"g",subgoals:[
  {kind:"experiment",statement:"Insertion beats a full sort for every k"},
  {kind:"development",statement:"push.push(best, x, k) keeps the k largest in order",check:$c}]}]}'; }
deny 'at least one experiment' ann work finish "$id" "$(plan x | jq 'del(.strategies[0].subgoals[0])')"
deny 'tests nothing' ann work finish "$id" "$(plan 'pass')"
deny 'not valid source' ann work finish "$id" "$(plan 'def')"
check='from push import push
b = []
for x in [3, 1, 4, 1, 5]: push(b, x, 2)
assert b == [5, 4], b'
act ann work finish "$id" "$(plan "$check")" >/dev/null
step bob glue 'ACCEPT sound'

# 3. The experiment runs. Its development waits. Claims without a run are refused.
goals '.goals[1].kind=="experiment" and .goals[2].kind=="development" and .goals[2].needs==["g2"]'
take ann experiment
[[ $(act bob work claim) = null ]]
deny 'expected one JSON object' ann work finish "$id" 'It works. RESULT: SUPPORTED'
deny 'must print a last line' ann work finish "$id" "$(code main.py 'print("trust me")')"
deny 'ZeroDivisionError' ann work finish "$id" "$(code main.py 'print("RESULT: SUPPORTED"); 1/0')"
deny 'ran out of time' ann work finish "$id" "$(code main.py 'while True: pass')"
act ann work finish "$id" "$(code main.py 'print("k=2 wins, k=5000 unclear")
print("RESULT: INCONCLUSIVE")')" >/dev/null

# 4a. An unclear outcome branches into child experiments. The author cannot judge it,
# and nobody can call it a success.
[[ $(act ann work claim) = null ]]
take bob assess
jq -e '.input.measured=="INCONCLUSIVE" and .input.allowed==["children","redo"] and (.input.candidate.text|contains("k=5000 unclear"))' task >/dev/null
deny 'must be one of children, redo' bob work finish "$id" '{"analysis":"good","decision":"success"}'
act bob work finish "$id" '{"analysis":"depends on k","decision":"children","glue":"covers small and large k","experiments":[
  {"statement":"It beats a full sort for small k"},{"statement":"It beats a full sort for large k"}]}' >/dev/null
goals '.goals[1].status=="open" and .strategies[1].goal=="g2" and .strategies[1].subgoals==["g4","g5"] and all(.goals[3:][]; .kind=="experiment")'
take ann glue
jq -e '.input.measured_so_far|contains("k=5000 unclear")' task >/dev/null
act ann work finish "$id" 'ACCEPT both ranges' >/dev/null
measure() { code main.py "ratio = $1
print('ratio', ratio)
print('RESULT:', 'SUPPORTED' if ratio < 1 else 'REFUTED')"; }
finish_part() { act "$1" work claim "$2" >/dev/null; act "$1" work finish "$2" "$3" >/dev/null; }
part() { act ann work list | jq -r --arg s "$1" --arg t "$2" 'map(select(.status=="queued" and .task==$t and (.title|endswith($s))))[0].id'; }
finish_part ann "$(part 'for small k' experiment)" "$(measure 0.2)"
finish_part ann "$(part 'for large k' experiment)" "$(measure 7)"

# 4b. Success and failure follow the measurement.
id=$(part 'for small k' assess); act bob work claim "$id" >task
deny 'must be one of success' bob work finish "$id" '{"analysis":"no","decision":"fail"}'
act bob work finish "$id" '{"analysis":"5x faster","decision":"success"}' >/dev/null
id=$(part 'for large k' assess); act bob work claim "$id" >task
deny 'must be one of fail' bob work finish "$id" '{"analysis":"yes","decision":"success"}'
act bob work finish "$id" '{"analysis":"7x slower","decision":"fail"}' >/dev/null
goals '.goals[3].status=="proved" and .goals[3].trust=="tested" and .goals[4].status=="refuted"'

# A critic narrows the failed child. The finished one keeps its result.
take bob critique
jq -e '.input.within=="experiment" and (.input.failure|contains("7x slower"))' task >/dev/null
act bob work finish "$id" '{"analysis":"shifting costs","decision":"reformulate","advice":"use k up to 1% of n","strategy":{"title":"Children","glue":"covers the k that matter","subgoals":[
  {"statement":"It beats a full sort for small k"},{"statement":"It beats a full sort for k up to 1% of n"}]}}' >/dev/null
step ann glue 'ACCEPT ok'
[[ $(act bob work list | jq 'map(select(.status=="queued"))|length') = 1 ]]
take ann experiment
act ann work finish "$id" "$(measure 0.5)" >/dev/null
step bob assess '{"analysis":"2x faster","decision":"success"}'
goals '.goals[1].status=="proved" and .goals[1].proof.via=="strategy" and .status=="running"'

# 5. Development starts from the findings and must pass its check.
take bob build
jq -e '.input.parts[0].outcome=="success" and (.input.checks["check.py"]|contains("push")) and (.input.statement|contains("push.push"))' task >/dev/null
deny 'check failed' bob work finish "$id" "$(code push.py 'def push(b, x, k): b.append(x)')"
push='import bisect
def push(b, x, k):
    bisect.insort(b, x, key=lambda v: -v)
    del b[k:]'
act bob work finish "$id" "$(code push.py "$push")" >/dev/null
goals '.goals[2].status=="proved" and .goals[2].proof.run.checks[0].exit==0 and .status=="running" and .goals[0].status=="open"'

# 6. Finished parts do not complete the goal. The whole must pass the goal's own tests.
take ann build
jq -e '(.input.parts|map(.files["push.py"])|any(. != null)) and .input.checks["accept.py"]' task >/dev/null
deny 'check failed.*' ann work finish "$id" "$(code push.py "$push")"
grep -q "No module named 'topk'" out
deny 'AssertionError' ann work finish "$id" "$(code topk.py 'def topk(items, k): return sorted(items)[:k]')"
act ann work finish "$id" "$(code topk.py 'def topk(items, k): return sorted(items, reverse=True)[:k]')" >/dev/null
goals '.status=="running" and .goals[0].candidate.run.checks[0].output=="50 cases\n"'

# It passes the tests but breaks a constraint, so the referee sends it back.
[[ $(act ann work claim) = null ]]
take bob verify
jq -e '.input.constraints[0]|contains("k items")' task >/dev/null
act bob work finish "$id" 'REJECT it stores every item' >/dev/null
step bob critique '{"analysis":"full sort","decision":"retry","advice":"use push"}'
take ann build
jq -e '(.input.last_proof|contains("sorted(items")) and (.input.notes|map(.text)|any(contains("stores every item")))' task >/dev/null
act ann work finish "$id" "$(jq -n --arg p "$push" '{files:{"push.py":$p,"topk.py":"from push import push\ndef topk(items, k):\n    best = []\n    for x in items: push(best, x, k)\n    return best\n"},notes:"bounded"}')" >/dev/null
goals '.status=="running"'
step bob verify 'ACCEPT holds at most k+1 items briefly, k after each step'

# 7. The goal is completed, and its files pass the tests outside the service too.
goals '.status=="proved" and .goals[0].trust=="tested" and .goals[0].proof.referees==["bob"]'
act ann run files G001 --out-dir poc >/dev/null
PYTHONPATH=poc python3 accept.py | grep -qx '50 cases'
act ann run report G001 | jq -r .markdown >report.md
grep -q 'Completed.' report.md && grep -q '7x slower' report.md && grep -q 'g5: failed' report.md

# Without a finished build there is nothing to complete: the run fails.
act ann run new 'impossible.f() returns 1 and 2' --requirement poc --check <(:) >/dev/null 2>&1 && exit 1
echo 'from impossible import f
assert f() == 1 and f() == 2 and f() == 1' >never.py
act ann run new 'impossible.f' --requirement poc --check never.py --no-critic --max-expansions 1 --max-direct-attempts 1 --max-reformulations 0 >/dev/null
act ann run start G002 >/dev/null
step ann plan "$(plan "$check")"
step bob glue 'ACCEPT ok'
step ann experiment "$(measure 3)"
step bob assess '{"analysis":"slower","decision":"fail"}'
take ann build
act ann work finish "$id" 'STUCK contradictory' >/dev/null
act operator run show G002 | jq -e '.status=="failed" and .goals[0].status=="dead" and .goals[2].status=="open"' >/dev/null
deny 'no completed proof' ann run files G002 --out-dir none
[[ ! -s server.log ]] || { cat server.log; exit 1; }
echo 'PoC pipeline checks passed'

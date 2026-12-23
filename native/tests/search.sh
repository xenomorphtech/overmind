#!/bin/bash
# Goal search end to end: planning, exploration, referee panels, refutation, the
# library, token limits, worker retries, passwords, audits and export.
set -euo pipefail
bin=$(realpath "${1:-native/target/debug/overmind}")
port=${TEST_PORT:-18961}
unset OVERMIND_LEAN_ROOT OVERMIND_SSH OVERMIND_MODEL_KEY OVERMIND_MODEL_PROXY
dir=$(mktemp -d)
cd "$dir"
trap 'kill ${server:-} ${model:-} 2>/dev/null || true; wait || true; rm -rf "$dir"' EXIT
trap 'echo "failed at line $LINENO" >&2' ERR
"$bin" init data ann bob cat dan --port "$port" >/dev/null
printf 'correct horse battery\n' | "$bin" passwd data 2>/dev/null
[[ $(stat -c %a data/ui_auth.json) = 600 ]]
! printf 'short\n' | "$bin" passwd data 2>/dev/null
"$bin" serve data 2>server.log & server=$!
act() { local who=$1; shift; OVERMIND_PROFILE=$dir/data/$who.json "$bin" "$@"; }
deny() { local want=$1; shift; if act "$@" >out 2>&1; then echo "allowed: $*"; return 1; fi; grep -q -- "$want" out || { cat out; return 1; }; }
for _ in {1..100}; do act operator whoami >/dev/null 2>&1 && break; sleep .1; done
# Claims the next task, checks its kind and finishes it.
step() { local who=$1 kind=$2 id; act "$who" work claim >task; jq -e --arg k "$kind" '.task==$k' task >/dev/null || { cat task; return 1; }
  id=$(jq -r .id task); act "$who" work finish "$id" "$3" >/dev/null; }
goals() { act operator run show "$1" | jq -e "$2" >/dev/null || { act operator run show "$1"; return 1; }; }

# The dashboard accepts the new password only.
[[ $(curl -s -o /dev/null -w '%{http_code}' -d 'password=wrong+password' "http://127.0.0.1:$port/login") != 303 ]]
[[ $(curl -s -o /dev/null -w '%{http_code}' -d 'password=correct+horse+battery' "http://127.0.0.1:$port/login") = 303 ]]

# Plan, explore, plan again, referee the glue twice, then prove both parts.
act ann run new 'Main claim' --requirement exact --plan-first --verifiers 2 --difficulty 7 --no-critic >/dev/null
act ann run start G001 >/dev/null
act ann work claim >task
jq -e '.task=="plan" and .input.allowed.explorations==4 and (.input.instructions|contains("PLANNER"))' task >/dev/null
deny 'invalid result: expected one JSON object' ann work finish R001 'I would split it'
act ann work finish R001 '{"analysis":"unclear","decision":"explore","explorations":[{"kind":"computation","question":"Small cases?"},{"question":"small  cases?"}]}' >/dev/null
goals G001 '.goals[0].explorations|length==1'
step bob explore 'Tested to 100: holds.'
act ann work claim >task
jq -e '.task=="plan" and (.input.notes[0].text|contains("Tested to 100"))' task >/dev/null
act ann work finish "$(jq -r .id task)" 'Here is the plan:
{"analysis":"two parts","decision":"decompose","strategies":[{"title":"Split","glue":"A and B give it.","subgoals":[{"statement":"Part A","difficulty":2},{"statement":"Part B","difficulty":3,"uses":[1]}]}]}' >/dev/null
[[ $(act ann work claim) = null ]] # the author cannot referee
act bob work claim >task
jq -e '.task=="glue" and (.input.subgoals|length==2) and (.input|has("author")|not)' task >/dev/null
[[ $(act bob work claim) = null ]] # one seat per referee
deny 'followed by rationale' bob work finish "$(jq -r .id task)" ACCEPT
act bob work finish "$(jq -r .id task)" 'ACCEPT sound' >/dev/null
goals G001 '.strategies[0].glue_status=="pending"'
step cat glue 'ACCEPT also sound'
act bob work claim >hard
act cat work claim >easy
jq -e '.input.statement=="Part B" and .input.assumptions==["Part A"]' hard >/dev/null
act bob work finish "$(jq -r .id hard)" 'Proof of B' >/dev/null
act cat work finish "$(jq -r .id easy)" 'Proof of A' >/dev/null
# A single rejection sends B back with the objection. FATAL would not be repairable.
act ann work list | jq -e 'map(select(.task=="verify" and .status=="queued"))|length==4' >/dev/null
b=$(act ann work list | jq -r 'map(select(.task=="verify" and .status=="queued" and .input.statement=="Part B"))[0].id')
act ann work claim "$b" >task
jq -e '.input.candidate|has("author")|not' task >/dev/null
act ann work finish "$b" 'REJECT step 2 has a gap' >/dev/null
goals G001 '.goals[2]|.repairable and .direct_attempts==1 and .last_proof=="Proof of B"'
b=$(act ann work list | jq -r 'map(select(.task=="prove" and .status=="queued"))[0].id')
act dan work claim "$b" | jq -e '.input.notes[0].text|contains("step 2 has a gap")' >/dev/null
act dan work finish "$b" 'Repaired proof of B' >/dev/null
while act ann work claim >task && [[ $(cat task) != null ]]; do act ann work finish "$(jq -r .id task)" 'ACCEPT checked' >/dev/null; done
while act dan work claim >task && [[ $(cat task) != null ]]; do act dan work finish "$(jq -r .id task)" 'ACCEPT checked' >/dev/null; done
while act bob work claim >task && [[ $(cat task) != null ]]; do act bob work finish "$(jq -r .id task)" 'ACCEPT checked' >/dev/null; done
goals G001 '.status=="proved" and .goals[0].proof.via=="strategy" and .goals[0].trust=="reviewed" and all(.goals[1:][]; .proof.referees|length==2)'
act ann run report G001 | jq -e '.markdown|contains("Repaired proof of B") and contains("From Part 1, Part 2")' >/dev/null

# The same owner reuses the result at once. Another owner does not see it.
act ann run new 'Main  claim' --requirement exact >/dev/null
act ann run start G002 | jq -e '.status=="proved"' >/dev/null
goals G002 '.goals[0].proof.library=="G001"'
act bob run new 'Main claim' --requirement exact >/dev/null
act bob run start G003 | jq -e '.status=="running"' >/dev/null
act bob run stop G003 >/dev/null
act ann run new 'Main claim' --requirement exact --fresh >/dev/null
act ann run start G004 | jq -e '.status=="running"' >/dev/null
act ann run stop G004 >/dev/null
act ann library 'Main' | jq -e 'length==1 and .[0].status=="proved"' >/dev/null

# STUCK keeps the insight. A reviewed counterexample refutes an exact goal only.
act ann run new 'False claim' --requirement exact --no-critic >/dev/null
act ann run start G005 >/dev/null
step ann prove 'STUCK fails at n=2'
act ann run hint G005 g1 'Try n=2' >/dev/null
step ann plan '{"analysis":"easy","decision":"direct"}'
step bob prove 'REFUTED n=2 breaks it'
act ann work claim >task
jq -e '.input.candidate.kind=="refutation"' task >/dev/null
act ann work finish "$(jq -r .id task)" 'ACCEPT verified n=2' >/dev/null
goals G005 '.status=="refuted" and .goals[0].refutation.author=="bob" and .goals[0].notes[0].kind=="insight"'
act ann run report G005 | jq -e '.markdown|contains("n=2 breaks it")' >/dev/null
act ann run new 'Census' >/dev/null
act ann run start G006 --max-jobs 1 >/dev/null
act ann work claim >task
deny 'cannot be refuted' ann work finish "$(jq -r .id task)" 'REFUTED no'
act ann work finish "$(jq -r .id task)" 'Scope, evidence, limits' >/dev/null
goals G006 '.status=="paused"' # one task was the budget

# Manual control: split, abandon and reopen.
echo '{"title":"Manual","glue":"Trivial.","subgoals":[{"statement":"Only part"}]}' >split.json
act ann run new 'Manual goal' --requirement exact >/dev/null
act ann run split G007 g1 split.json >/dev/null
act ann run abandon G007 g2 >/dev/null
goals G007 '.strategies[0].status=="dead"'
act ann run reopen G007 g2 >/dev/null
act ann run set G007 g1 --difficulty 9 >/dev/null
goals G007 '.strategies[0].status=="open" and .goals[0].difficulty==9'
sed 's/Only part/Manual goal/' split.json >circular.json
deny circular ann run split G007 g1 circular.json
deny 'owner required' bob run delete G007
act ann run delete G007 >/dev/null

# A persistent goal outlives its limits, and a run can have no budget.
act ann run new 'Endless goal' --requirement exact --persistent --no-critic --max-direct-attempts 1 --max-expansions 0 >/dev/null
act ann run start G008 --max-jobs 0 --max-minutes 0 >/dev/null
goals G008 '.budget==null and .deadline==null'
for i in {1..12}; do
  act ann work claim >task
  id=$(jq -r .id task)
  if jq -e '.task=="plan"' task >/dev/null; then act ann work finish "$id" "{\"analysis\":\"a\",\"decision\":\"explore\",\"explorations\":[{\"question\":\"Try $i\"}]}" >/dev/null
  else act ann work finish "$id" "STUCK attempt $i" >/dev/null; fi
done
goals G008 '.status=="running" and .jobs==12 and .goals[0].direct_attempts>1 and .goals[0].explore_rounds>2'
act ann run set G008 g1 --persistent false >/dev/null
act ann work claim | jq -e .id >/dev/null || goals G008 '.status=="failed"'
act ann run stop G008 >/dev/null

# A Lean goal closes only through the kernel, which this server does not have.
act ann run new 'Lean goal' --requirement exact --formal 'True' >/dev/null
act ann run start G009 >/dev/null
act ann work claim >task
jq -e '.input.formal=="True" and (.input.instructions|contains("Lean 4 proof term"))' task >/dev/null
deny OVERMIND_LEAN_ROOT ann work finish "$(jq -r .id task)" 'by trivial'
act ann work finish "$(jq -r .id task)" 'STUCK no idea' >/dev/null
goals G009 '.goals[0].status=="open" and .goals[0].direct_attempts==1'
act ann run stop G009 >/dev/null

# A team limits who may claim, by bound model.
token=$(jq -r .token data/operator.json)
api() { curl -sf -H "Authorization: Bearer $token" "http://127.0.0.1:$port/api/$1" "${@:2}"; }
api models | jq -e 'map(.name)|index("cat")!=null' >/dev/null
api runs -d '{"statement":"Team goal","requirement":"exact","plan_first":true,"team":{"orchestrator":{"model":"cat"},"subagents":[{"model":"dan"}]}}' >/dev/null
api runs/G010/start -d '{}' >/dev/null
[[ $(act dan work claim) = null ]]
step cat plan '{"analysis":"easy","decision":"direct"}'
[[ $(act cat work claim) = null ]]
act dan work claim | jq -e '.task=="prove"' >/dev/null
api runs/G010 | jq -e '.running[0].kind=="prove" and (.limits.verifiers==1)' >/dev/null
api runs/G010/command -d '{"op":"stop"}' >/dev/null

# An audit is ordinary work and leaves the run alone.
api runs/G001/review -d '{}' >audit
act dan show "$(jq -r .id audit)" >task
act dan read "$(jq -r .prompt_sha256 task)" | jq -e '.text|contains("audit the report") and contains("Repaired proof of B")' >/dev/null
act dan work claim "$(jq -r .id audit)" >/dev/null
act dan work finish "$(jq -r .id audit)" 'Follows.' >/dev/null

# Workers send invalid plans back to the model and report tokens, which count
# against the provider's limit.
cat >model.py <<'PY'
import http.server, json, os
n = 0
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        global n
        size = self.headers["Content-Length"]
        body = self.rfile.read(int(size)).decode() if size else self.chunks()
        n += 1
        text = "no plan" if n == 1 else '{"analysis":"a","decision":"direct"}'
        if n == 2: assert "rejected_answer" in body and "PLANNER" in body
        self.send_response(200); self.end_headers()
        self.wfile.write(json.dumps({"choices":[{"message":{"content":text}}],"usage":{"prompt_tokens":70,"completion_tokens":30}}).encode())
    def chunks(self):
        data = b""
        while size := int(self.rfile.readline(), 16):
            data += self.rfile.read(size); self.rfile.readline()
        self.rfile.readline()
        return data.decode()
    def log_message(self, *args): pass
server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
with open("port.tmp", "w") as f: f.write(str(server.server_port))
os.rename("port.tmp", "port")
server.serve_forever()
PY
python3 model.py & model=$!
for _ in {1..100}; do [[ -s port ]] && break; sleep .1; done
act operator limits --provider local --tpm 200 >/dev/null
act ann run new 'Worker goal' --requirement exact --plan-first >/dev/null
act ann run start G011 >/dev/null
export OVERMIND_MODEL_URL=http://127.0.0.1:$(cat port)/v1
act cat worker --model cat --provider local --once --exclude-tags '' >/dev/null
goals G011 '.tokens=={"input":140,"output":60} and .goals[0].direct_ok'
api work | jq -e '.providers.local.tokens==200' >/dev/null
deny 'token limit' cat worker --model cat --provider local --once --exclude-tags ''

act ann run stop G011 >/dev/null

# Critics judge every failure. They fix glue, repair a refuted part while keeping
# the settled one, advise a retry and drop a hopeless part, within the limit.
act ann run new 'Critic goal' --requirement exact --plan-first --max-reformulations 2 >/dev/null
act ann run start G012 >/dev/null
step ann plan '{"analysis":"a","decision":"decompose","strategies":[{"title":"Cases","glue":"weak","subgoals":[{"statement":"Even case","difficulty":2},{"statement":"Odd case","difficulty":3}]}]}'
step bob glue 'REJECT misses zero'
[[ $(act ann work claim) = null ]] # not a critic of their own strategy
act bob work claim >task
jq -e '.task=="critique" and .input.allowed==["reformulate","drop"] and (.input.failure|contains("misses zero")) and .input.strategy.goal=="Critic goal"' task >/dev/null
deny 'decision must be one of' bob work finish "$(jq -r .id task)" '{"analysis":"a","decision":"retry","advice":"b"}'
deny 'changes nothing' bob work finish "$(jq -r .id task)" '{"analysis":"a","decision":"reformulate","advice":"b","strategy":{"title":"Cases","glue":"weak","subgoals":[{"statement":"Even case"},{"statement":"Odd case"}]}}'
act bob work finish "$(jq -r .id task)" '{"analysis":"zero","decision":"reformulate","advice":"cover zero","strategy":{"title":"Cases","glue":"strong","subgoals":[{"statement":"Even case"},{"statement":"Odd case"}]}}' >/dev/null
goals G012 '.strategies[1].revision==1 and .strategies[0].why_dead=="reformulated as s2"'
step ann glue 'ACCEPT fine'
part() { act ann work list | jq -r --arg s "$1" --arg t "$2" 'map(select(.run=="G012" and .status=="queued" and .task==$t and .input.statement==$s))[0].id'; }
do_part() { local id; id=$(part "$2" "$3"); act "$1" work claim "$id" >task; act "$1" work finish "$id" "$4" >/dev/null; }
do_part ann 'Even case' prove 'Even proof'
do_part bob 'Even case' verify 'ACCEPT ok'
do_part ann 'Odd case' prove 'REFUTED fails at 1'
do_part bob 'Odd case' verify 'ACCEPT it does fail'
goals G012 '.status=="running" and .strategies[1].status=="open" and .goals[2].status=="refuted"'
do_part bob 'Odd case' critique '{"analysis":"n=1","decision":"reformulate","advice":"exclude 1","strategy":{"title":"Cases","glue":"with n=1 by hand","subgoals":[{"statement":"Even case"},{"statement":"Odd case above 1","difficulty":3}]}}'
goals G012 '.strategies[2].revision==2 and .strategies[2].subgoals==["g2","g4"] and .goals[1].status=="proved"'
step ann glue 'ACCEPT fine'
do_part ann 'Odd case above 1' prove 'STUCK at step 3'
do_part bob 'Odd case above 1' critique '{"analysis":"wrong lemma","decision":"retry","advice":"use parity"}'
id=$(part 'Odd case above 1' prove)
act ann work claim "$id" | jq -e '.input.notes|map(select(.kind=="critique"))[0].text|contains("use parity")' >/dev/null
act ann work finish "$id" 'STUCK again' >/dev/null
act bob work claim "$(part 'Odd case above 1' critique)" | jq -e '.input.allowed==["retry","drop"]' >task # both reformulations used
do_id=$(act bob work list | jq -r 'map(select(.task=="critique" and .status=="active"))[0].id')
act bob work finish "$do_id" '{"analysis":"hopeless","decision":"drop","advice":"try another route"}' >/dev/null
goals G012 '.status=="running" and .strategies[2].status=="dead" and .goals[3].status=="dead" and (.goals[0].notes|map(.kind)|index("critique")!=null)'
act ann work claim | jq -e '.goal=="g1" and (.input.notes|map(select(.kind=="critique"))|length==3)' >/dev/null
act ann run stop G012 >/dev/null

# Export.
echo 'print(1)' >a.py
act ann experiment new >/dev/null
act ann experiment register T001 --description 'Report text' --file a.py >/dev/null
act ann export copy >/dev/null
[[ $(cat copy/T001/description.md) = 'Report text' ]] && cmp a.py copy/T001/files/a.py
[[ ! -s server.log ]] || { cat server.log; exit 1; }
echo ok

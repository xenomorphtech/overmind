#!/bin/bash
# Independent review of frontier candidates: a reviewer reproduces each claim with a
# program that the service runs, and decisions stay within what was measured.
# Agents are scripted. The last part drives the real worker against a mock model.
set -euo pipefail
bin=$(realpath "${1:-native/target/debug/overmind}")
port=${TEST_PORT:-18964}
unset OVERMIND_LEAN_ROOT OVERMIND_SSH
dir=$(mktemp -d)
cd "$dir"
trap 'kill ${server:-} ${mock:-} 2>/dev/null || true; wait || true; rm -rf "$dir"' EXIT
trap 'echo "failed at line $LINENO" >&2' ERR
"$bin" init data ann bob eve --port "$port" >/dev/null
"$bin" serve data 2>server.log & server=$!
act() { local who=$1; shift; OVERMIND_PROFILE=$dir/data/$who.json "$bin" "$@"; }
deny() { local want=$1; shift; if act "$@" >out 2>&1; then echo "allowed: $*"; return 1; fi; grep -q -- "$want" out || { cat out; return 1; }; }
for _ in {1..100}; do act operator whoami >/dev/null 2>&1 && break; sleep .1; done
take() { act "$1" work claim --review >task; jq -e --arg k "$2" '.task==$k' task >/dev/null || { echo "wanted $2:"; cat task; return 1; }; id=$(jq -r .id task); }
finish() { act "$1" work finish "$id" "$2" >/dev/null; }
none() { [[ $(act "$@") = null ]]; }
entry() { act operator frontier show F001 | jq -e --argjson n "$1" ".entries[]|select(.seq==\$n)|$2" >/dev/null || { act operator frontier show F001 | jq .entries; return 1; }; }
submit() { act "$1" experiment new >new; exp=$(jq -r .id new); echo "$3" >bins.json
  act "$1" experiment register "$exp" --description "$4" --file bins.json >/dev/null
  seq=$(act "$1" frontier submit F001 --experiment "$exp" --value "$2" | jq .seq); }
cat >main.py <<'PY'
import json
bins = json.load(open("/check/bins.json"))
ok = sorted(sum(bins, [])) == [2, 3, 5, 5, 7, 8] and all(sum(b) <= 10 for b in bins)
print("bins", len(bins), "valid", ok)
print("RESULT:", "SUPPORTED" if ok and len(bins) == CLAIM else "REFUTED")
PY
program() { jq -n --arg s "$(sed "s/CLAIM/$1/" main.py)" '{files:{"main.py":$s},notes:"checks the packing"}'; }
judge() { jq -n --arg d "$1" --arg a "$2" '{decision:$d,analysis:$a}'; }

act ann frontier propose --title Packing --scope 'Bins of size 10 for 2,3,5,7,8,5' --objective minimize >/dev/null
none bob work claim --review
submit ann 3 '[[8,2],[7,3],[5,5]]' 'three bins'; good=$seq

# The submitter and ordinary workers never get the review.
none ann work claim --review
take bob reproduce
jq -e --argjson n "$good" '.review.submission==$n and .input.claim.values.value=="3" and .input.claim.report=="three bins" and (.files|has("bins.json"))' task >/dev/null
none eve work claim
none eve work claim --review
deny 'unavailable to this agent\|unavailable' ann work claim "$id"
# Only a program that really runs counts.
deny 'did not finish' bob work finish "$id" "$(jq -n '{files:{"main.py":"print(\"RESULT: SUPPORTED\")\n1/0"},notes:"n"}')"
deny 'expected one JSON' bob work finish "$id" 'I checked it, it is right'
finish bob "$(program 3)"
entry "$good" '.tier=="candidate"'
none ann work claim --review
none eve work claim
take eve judge
jq -e '.input.measured=="SUPPORTED" and (.input.reproduction.run.output|contains("bins 3 valid True"))' task >/dev/null
deny 'decision must be one of' eve work finish "$id" "$(judge rejected no)"
finish eve "$(judge verified 'three valid bins')"
entry "$good" '.tier=="verified" and .review.actor=="eve" and (.review.reason|contains("measured SUPPORTED"))'
none bob work claim --review

# A false claim is rejected, and cannot be verified.
submit ann 2 '[[8,2,5],[7,3,5]]' 'two bins'; false=$seq
take bob reproduce; finish bob "$(program 2)"
take bob judge
deny 'decision must be one of' bob work finish "$id" "$(judge verified yes)"
finish bob "$(judge rejected 'overfull bins')"
entry "$false" '.tier=="rejected"'

# A flawed program is replaced. What nothing can settle stays a candidate, once.
submit ann 1 '[]' 'by a deep theorem'; open=$seq
take bob reproduce; finish bob "$(program 9)"
take eve judge; finish eve "$(judge redo 'compares with 9')"
take bob reproduce
jq -e '.review.attempt==2 and .input.reproduction.flaw=="compares with 9" and (.input|has("measured")|not)' task >/dev/null
finish bob 'STUCK no program can check this'
entry "$open" '.tier=="candidate" and .review.decision=="unsettled"'
none eve work claim --review

# A decision made by hand meanwhile wins, and closes what is queued.
submit ann 4 '[[8],[2,3,5],[7],[5]]' 'four bins'; hand=$seq
take bob reproduce; finish bob "$(program 4)"
act eve frontier review F001 --submission "$hand" --decision rejected --reason 'worse' >/dev/null
none bob work claim --review
entry "$hand" '.tier=="rejected" and .review.reason=="worse"'
act operator work list | jq -e '[.[]|select(.status=="queued")]==[]' >/dev/null

# A reviewer who may not see the experiment neither gets the review nor sees it.
act operator model limited --agent eve --tags open >/dev/null
act ann frontier propose --title Tagged --scope 'any' --objective minimize --tags open >/dev/null
act ann experiment new --tags hidden >new; exp=$(jq -r .id new)
act ann experiment register "$exp" --description 'secret report' >/dev/null
act ann frontier submit F002 --experiment "$exp" --value 1 >/dev/null
none eve work claim --review
take bob reproduce
act eve work list | jq -e --arg id "$id" 'all(.id!=$id)' >/dev/null
deny 'unavailable' eve show "$id"
finish bob 'STUCK nothing to run'

# The worker does all of it by itself.
act operator model mock --agent bob >/dev/null
submit ann 3 '[[2,8],[3,7],[5,5]]' 'three bins again'; auto=$seq
program 3 >answer.json
cat >mock.py <<'PY'
import http.server, json
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = self.headers["Content-Length"]
        if n: body = self.rfile.read(int(n))
        else:
            body = b""
            while (k := int(self.rfile.readline(), 16)): body += self.rfile.read(k); self.rfile.readline()
            self.rfile.readline()
        text = json.loads(body)["messages"][0]["content"]
        judge = json.dumps({"decision": "verified", "analysis": "reproduced"})
        reply = judge if "ROLE: JUDGE" in text else open("answer.json").read()
        self.send_response(200); self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": {"content": reply}}]}).encode())
    def log_message(self, *a): pass
s = http.server.HTTPServer(("127.0.0.1", 0), H); open("port", "w").write(str(s.server_port)); s.serve_forever()
PY
python3 mock.py & mock=$!
for _ in {1..50}; do [[ -s port ]] && break; sleep .1; done
export OVERMIND_MODEL_URL=http://127.0.0.1:$(cat port)/v1
for _ in 1 2; do act bob worker --provider gemini --model mock --reviewer --once >/dev/null; done
entry "$auto" '.tier=="verified" and .review.actor=="bob"'
[[ $(act bob worker --provider gemini --model mock --reviewer --once) = null ]]
[[ ! -s server.log ]] || { cat server.log; exit 1; }
echo 'Reviewer checks passed'

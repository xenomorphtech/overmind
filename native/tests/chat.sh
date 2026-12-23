#!/bin/bash
# Chat with the orchestrator, and messages queued while an answer is being written.
# Models are scripted.
set -euo pipefail
bin=$(realpath "${1:-native/target/debug/overmind}")
port=${TEST_PORT:-18965}
unset OVERMIND_LEAN_ROOT OVERMIND_SSH
dir=$(mktemp -d); cd "$dir"
trap 'kill ${server:-} ${mock:-} 2>/dev/null || true; wait || true; rm -rf "$dir"' EXIT
trap 'echo "failed at line $LINENO" >&2' ERR
"$bin" init data neon bob --port "$port" >/dev/null
"$bin" serve data 2>server.log & server=$!
act() { local who=$1; shift; OVERMIND_PROFILE=$dir/data/$who.json "$bin" "$@"; }
deny() { local want=$1; shift; if act "$@" >out 2>&1; then echo "allowed: $*"; return 1; fi; grep -q -- "$want" out || { cat out; return 1; }; }
for _ in {1..100}; do act operator whoami >/dev/null 2>&1 && break; sleep .1; done
show() { act operator show "$1" | jq -e "$2" >/dev/null || { act operator show "$1"; return 1; }; }

# Only the operator may, and only a chat worker answers.
deny 'only the operator' bob work new hi --chat
act operator work new 'Is there a faster sort?' --chat >/dev/null
[[ $(act bob work claim) = null ]]
act neon work claim --chat >task
jq -e '.task=="chat" and .input.requirement=="chat" and .input.state.runs==[]' task >/dev/null

# Messages sent meanwhile wait for the answer. One is withdrawn.
act operator work new 'Use Python' --continues R001 >/dev/null
act operator work new 'Never mind' --continues R002 >/dev/null
act operator work new 'Start it' --continues R003 >/dev/null
act operator work cancel R003 >/dev/null
[[ $(act neon work claim --chat) = null ]]

# Invalid answers are refused as a whole, and nothing is half created.
deny 'expected one JSON' neon work finish R001 'I created G001 for you'
deny 'unknown action' neon work finish R001 '{"reply":"ok","actions":[{"do":"delete","run":"G001"}]}'
deny 'unknown' neon work finish R001 '{"reply":"ok","actions":[{"do":"goal","statement":"x"},{"do":"start","run":"G099"}]}'
deny 'at least one --check' neon work finish R001 '{"reply":"ok","actions":[{"do":"goal","statement":"x","requirement":"poc"}]}'
[[ $(act operator run list) = '[]' ]]
act neon work finish R001 '{"reply":"Which language?","actions":[]}' >/dev/null

# The next message carries the conversation.
act neon work claim --chat >task
jq -e '.id=="R002" and .input.conversation==[{"request":"Is there a faster sort?","answer":"Which language?"}]' task >/dev/null
act neon work finish R002 "$(jq -n '{reply:"Drafted.",actions:[
  {do:"goal",statement:"Compare sorts in Python"},
  {do:"goal",statement:"Build fast.py",requirement:"poc",checks:{"t.py":"from fast import f\nassert f([2,1])==[1,2]"},start:false},
  {do:"task",title:"List known sorts"},
  {do:"frontier",title:"Sort time",scope:"1e6 floats",metrics:{seconds:"minimize"}}]}')" >/dev/null
show R002 '.reply=="Drafted." and (.made|map(.id))==["G001","G002","R005","F001"] and (.result|contains("[drafted goal G001: Compare sorts in Python]"))'
act operator run list | jq -e 'map(.status)==["new","new"] or map(.status)==["new","new"]' >/dev/null
act neon work claim --chat >task
jq -e '.id=="R004" and (.input.conversation|map(.request))==["Is there a faster sort?","Use Python"] and (.input.state.runs|length)==2 and .input.state.tasks[0].id=="R005"' task >/dev/null
act neon work finish R004 '{"reply":"Started.","actions":[{"do":"start","run":"G001","max_jobs":7},{"do":"hint","run":"G001","text":"try timsort"}]}' >/dev/null
act operator run show G001 | jq -e '.status=="running" and .budget==7 and (.goals[0].notes|any(.text=="try timsort"))' >/dev/null

# An ordinary worker does the created task. A stopped answer lets the next one through.
act bob work claim R005 >/dev/null; act bob work finish R005 'radix sort' >/dev/null
act operator work new 'And?' --continues R005 >/dev/null
last=$(act operator work new 'One' --chat | jq -r .id); act neon work claim --chat >/dev/null
next=$(act operator work new 'Two' --continues "$last" | jq -r .id); act operator work cancel "$last" >/dev/null
act neon work claim --chat | jq -e --arg id "$next" '.id==$id and .input.conversation[0].answer=="(stopped before an answer)"' >/dev/null
act neon work yield "$next" >/dev/null

# The real worker, correcting one bad answer from the model.
act operator model mock --agent neon >/dev/null
cat >mock.py <<'PY'
import http.server, json
n = [0]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        size = self.headers["Content-Length"]
        if size: body = self.rfile.read(int(size))
        else:
            body = b""
            while (k := int(self.rfile.readline(), 16)): body += self.rfile.read(k); self.rfile.readline()
            self.rfile.readline()
        assert "You are the orchestrator" in json.loads(body)["messages"][0]["content"]
        n[0] += 1
        reply = "Sure!" if n[0] == 1 else '{"reply":"Hello","actions":[]}'
        self.send_response(200); self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": {"content": reply}}]}).encode())
    def log_message(self, *a): pass
s = http.server.HTTPServer(("127.0.0.1", 0), H); open("port", "w").write(str(s.server_port)); s.serve_forever()
PY
python3 mock.py & mock=$!
for _ in {1..50}; do [[ -s port ]] && break; sleep .1; done
OVERMIND_MODEL_URL=http://127.0.0.1:$(cat port)/v1 act neon worker --provider gemini --model mock --chat --once >/dev/null
show "$next" '.reply=="Hello" and .made==[]'
[[ ! -s server.log ]] || { cat server.log; exit 1; }
echo 'Chat checks passed'

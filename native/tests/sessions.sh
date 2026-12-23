#!/bin/bash
# Live output, its records, follow-ups and stopping, with a scripted streaming model.
set -euo pipefail
bin=$(realpath "${1:-native/target/debug/overmind}")
port=${TEST_PORT:-18962}
dir=$(mktemp -d)
cd "$dir"
trap 'kill ${server:-} ${model:-} ${worker:-} 2>/dev/null || true; wait || true; rm -rf "$dir"' EXIT
cat >model.py <<'PY'
import http.server, json, os, time
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        size = self.headers["Content-Length"]
        body = json.loads(self.rfile.read(int(size)) if size else self.chunks())
        text = body["messages"][0]["content"]
        with open("prompts", "a") as f: f.write(text + "\n")
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        def event(delta, **more):
            self.wfile.write(("data: " + json.dumps(dict(choices=[dict(delta=delta)], **more), ensure_ascii=False) + "\n\n").encode()); self.wfile.flush()
        try:
            event(dict(reasoning_content="hmm "))
            event(dict(content="héllo "))
            if "BREAK" in text and not os.path.exists("broke"):
                open("broke", "w"); return
            while "FOREVER" in text:
                event(dict(content="tick ")); time.sleep(.1)
            event(dict(content="world"))
            event({}, usage=dict(prompt_tokens=7, completion_tokens=3))
            self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            open("hungup", "w")
    def chunks(self):
        data = b""
        while size := int(self.rfile.readline(), 16):
            data += self.rfile.read(size); self.rfile.readline()
        self.rfile.readline()
        return data
    def log_message(self, *args): pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
with open("port.tmp", "w") as f: f.write(str(server.server_port))
os.rename("port.tmp", "port")
server.serve_forever()
PY
python3 model.py & model=$!
"$bin" init data ada bob --port "$port" >/dev/null
"$bin" serve data & server=$!
as() { local who=$1; shift; OVERMIND_PROFILE="data/$who.json" "$bin" "$@"; }
op() { as operator "$@"; }
deny() { if "$@" >/dev/null 2>&1; then echo "unexpected success: $*" >&2; exit 1; fi; }
until_ok() { for _ in {1..100}; do if "$@" >/dev/null 2>&1; then return; fi; sleep .1; done; echo "timed out: $*" >&2; exit 1; }
api() { curl -sf -H "X-Overmind-Token: $(jq -r .token data/operator.json)" -H 'Content-Type: application/json' "http://127.0.0.1:$port/api$1" "${@:2}"; }
until_ok op whoami
until_ok test -s port
export OVERMIND_MODEL_URL="http://127.0.0.1:$(<port)/v1"
op model m1 --agent ada >/dev/null
op model m2 --agent bob >/dev/null

# A task can be limited to one model.
echo context >notes.txt
op work new 'First question' --model m1 --file notes.txt >/dev/null
as bob worker --model m2 --once | grep -qx null
as ada worker --model m1 --once >/dev/null
api '/work/R001/log' | jq -e '(.streams|length)==1 and .streams[0].status=="finished" and .streams[0].model=="m1"
 and ([.events[]|select(.kind=="text").text]|join(""))=="héllo world" and ([.events[]|select(.kind=="thinking").text]|join(""))=="hmm "
 and any(.events[]; .kind=="prompt" and (.text|contains("First question"))) and any(.events[]; .kind=="usage")' >/dev/null
api "/work/R001/log?after=$(api /work/R001/log | jq .next)" | jq -e '.events==[]' >/dev/null
# Workers' reasoning is not shown to other agents.
deny as bob log R001
as ada log R001 | grep -q 'héllo world'

# A follow-up carries the conversation, files and model. A broken stream is kept.
api /work -d '{"title":"Then BREAK","type":"investigate","priority":"high","continues":"R001"}' | jq -e '.for_model=="m1" and (.files|has("notes.txt"))' >/dev/null
deny as ada worker --model m1 --once
as ada worker --model m1 --once >/dev/null
tail -1 prompts | jq -e '.input.conversation==[{request:"First question",answer:"héllo world"}] and .files["notes.txt"]=="context\n"' >/dev/null
api /work/R002/log | jq -e '[.streams[].status]==["yielded","finished"]
 and any(.events[]; .kind=="text" and .text=="héllo ") and any(.events[]; .kind=="error")' >/dev/null

# Stopping ends the model call, keeps the output and leaves the worker running.
op work new FOREVER --model m1 >/dev/null
as ada worker --model m1 2>/dev/null >/dev/null & worker=$!
live() { api /work/R003/log | jq -e 'any(.events[]; .text|contains("tick tick"))'; }
until_ok live
api /work | jq -e '(.streams[0].tail.text|contains("tick")) and any(.agents[]; .name=="ada" and .waiting)' >/dev/null
deny as bob work cancel R003
api /work/R003/cancel -d '{}' | jq -e '.status=="cancelled"' >/dev/null
until_ok test -e hungup
api /work/R003/log | jq -e '.streams[0].status=="cancelled" and (.events|length)>0' >/dev/null
op work new 'After the stop' --model m1 >/dev/null
finished() { op show R004 | jq -e '.status=="satisfied"'; }
until_ok finished
kill "$worker"; wait "$worker" || true; worker=

# Agents outside the built-in workers can record their output too. Records survive a restart.
op work new 'By hand' >/dev/null
deny as bob record R005 <notes.txt
as bob work claim R005 >/dev/null
printf 'one\ntwo\n' | as bob record R005
printf 'three\n' | as bob record R005
kill "$server"; wait "$server" || true
"$bin" serve data & server=$!
until_ok op whoami
[[ $(op log R005 | grep -c '^one$\|^two$\|^three$') == 3 ]]
[[ $(op log R002 | grep -c 'héllo') -ge 2 ]]
echo 'Session checks passed'

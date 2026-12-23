#!/bin/bash
# Astra workers end to end with a scripted model and a local stand-in for ssh.
# Uses no subscription or executor.
set -euo pipefail
bin=$(realpath "${1:-native/target/debug/overmind}")
dir=$(mktemp -d)
cd "$dir"
trap 'kill ${server:-} ${model:-} ${builder:-} 2>/dev/null || true; wait || true; rm -rf "$dir"' EXIT
mkdir -p home/.codex fake box
echo '{"tokens":{"access_token":"tok","account_id":"acct"}}' >home/.codex/auth.json
cat >fake/ssh <<'SH'
#!/bin/bash
# The sandbox /tmp maps to a scratch directory here.
[[ " $* " == *" -- fake-host /usr/local/bin/overmind-run "* ]] || exit 255
[[ ! -e "$BOX/../offline" ]] || { echo unreachable >&2; exit 255; }
sed "s#/tmp#$BOX#g" >"$BOX/source"
case "${@: -1}" in python) python3 -I "$BOX/source" ;; bash) bash "$BOX/source" ;; *) exit 64 ;; esac
SH
chmod +x fake/ssh
cat >model.py <<'PY'
import http.server, json
def call(name, /, **args): return dict(type="function_call", id="f", call_id="c", name=name, arguments=json.dumps(args))
def say(text): return dict(type="message", id="m", content=[dict(type="output_text", text=text)])
SCRIPTS = {
    "main": [call("result", id="nope"), call("request_implementation", language="python", theory="child"),
             call("result", id="R002"), say("too early"), call("deliver_file", name="out.txt", content="delivered\n"), say("solved")],
    "child": [say("too early"), call("run", language="python", source="raise SystemExit(3)"),
              call("run", language="python", source="print(open('/tmp/in.txt').read(), end='')"), say("checked")],
    "shell": [call("run", language="bash", source="cat /tmp/in.txt"), say("shell checked")],
    "offline": [call("run", language="bash", source="true")],
}
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) if self.headers["Content-Length"] else self.chunks())
        assert self.headers["Authorization"] == "Bearer tok" and self.headers["chatgpt-account-id"] == "acct"
        items = body["input"]
        title = json.loads(items[0]["content"][0]["text"])["title"]
        turn = sum(x["type"] == "function_call" or x.get("role") == "assistant" or "output_text" in json.dumps(x) for x in items)
        event = dict(type="response.completed", response=dict(output=[SCRIPTS[title][turn]]))
        self.send_response(200); self.end_headers()
        self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        with open("requests.jsonl", "a") as f: f.write(json.dumps(body) + "\n")
    def chunks(self):
        data = b""
        while size := int(self.rfile.readline(), 16):
            data += self.rfile.read(size); self.rfile.readline()
        self.rfile.readline()
        return data
    def log_message(self, *args): pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
with open("port.tmp", "w") as f: f.write(str(server.server_port))
import os; os.rename("port.tmp", "port")
server.serve_forever()
PY
python3 model.py & model=$!
"$bin" init data theorist builder --port "${TEST_PORT:-18960}" >/dev/null
"$bin" serve data & server=$!
export OVERMIND_PROFILE=data/operator.json
for _ in {1..100}; do "$bin" whoami >/dev/null 2>&1 && [[ -s port ]] && break; kill -0 "$model"; sleep .1; done
[[ -s port ]]
for agent in theorist builder; do "$bin" model test-astra --agent "$agent" >/dev/null; done
"$bin" limits --provider codex --inflight 2 >/dev/null
export HOME="$dir/home" BOX="$dir/box" PATH="$dir/fake:$PATH" OVERMIND_SSH=fake-host ASTRA_URL="http://127.0.0.1:$(<port)/r"
worker() { timeout 60 "$bin" worker --provider astra --model test-astra "$@"; }

if worker --once 2>err; then exit 1; fi
grep -q 'agent profile' err
export OVERMIND_PROFILE=data/theorist.json
if timeout 9 "$bin" worker --provider astra --model other-astra --once 2>err; then exit 1; fi
grep -q 'does not match' err

printf '%s\n' "it's \"quoted\" \\n é \$HOME" >in.txt
"$bin" work new main --file in.txt --deliverables out.txt >/dev/null
OVERMIND_PROFILE=data/builder.json worker --implementation & builder=$!
worker --once
kill "$builder"; wait "$builder" || true; builder=
"$bin" result R001 --out-dir got | jq -e '.status=="satisfied" and .result=="solved"'
[[ $(<got/out.txt) == delivered ]]
"$bin" log R001 >log
grep -q -- '--- call request_implementation' log && grep -q -- '--- output result' log && grep -q '^solved' log
"$bin" result R002 | jq -e --rawfile want in.txt '.result.summary=="checked" and .result.checks.python.exit==0 and .result.checks.python.output==$want'
grep -q 'expected request ID' requests.jsonl
grep -q 'Missing: out.txt' requests.jsonl
grep -q 'Run all requested languages' requests.jsonl

export OVERMIND_PROFILE=data/builder.json
"$bin" work new --implement bash --file in.txt shell >/dev/null
worker --implementation --once
"$bin" result R003 | jq -e --rawfile want in.txt '.result.checks.bash.output==$want'

touch offline
"$bin" work new --implement bash offline >/dev/null
if worker --implementation --once 2>err; then exit 1; fi
grep -q 'ssh failed: unreachable' err
"$bin" show R004 | jq -e '.status=="queued" and .owner==null and .operation==null'
echo 'Astra worker checks passed'

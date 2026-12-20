"""Persistent request DAG. Mutations and derived state share the graph's write transaction."""
import time

from .graph import identifier

TYPES = ("prove", "refute", "settle", "derive", "compute", "implement", "benchmark",
         "replicate", "verify", "investigate", "synthesize", "formalize")
PRIORITIES = ("low", "normal", "high", "critical")


class Backlog:
    def __init__(self, graph, actor, *, snapshot=None):
        self.graph, self.actor = graph, actor
        self.registry = snapshot or graph.registry
        self.store = self.registry.db.coll("requests")
        self.items = {d["id"]: d for d in self.store.find()}
        if snapshot:
            self.project(sorted(self.items.values(), key=lambda x: int(x["id"][1:])))
        else:
            self.refresh()

    def node(self, key, kind=None):
        key = identifier(key)
        node = self.graph.nodes.get(key)
        if not node or (kind and node["kind"] != kind):
            raise ValueError(f"Unknown {kind or 'entity'} {key}")
        return key

    def event(self, item, **fields):
        item.update(fields)
        self.store.put(item)
        event = dict(id=item["id"], set=fields)
        self.graph.apply(event)
        self.graph.log(self.actor, event)

    def edge(self, source, relation, target):
        if (source, relation, target) not in self.graph.edges:
            self.graph.execute("link", actor=self.actor, key=source, relation=relation, target=target)

    def create(self, title, kind, priority="normal", **extra):
        if not isinstance(title, str) or not title.strip() or len(title) > 8000:
            raise ValueError("Supply a self-contained question of 1–8000 characters")
        if priority not in PRIORITIES or kind not in (*TYPES, "group"):
            raise ValueError("Unknown priority or research type")
        key = self.graph.allocate("request")
        item = self.items[key] = {"id": key}
        self.event(item, title=title.strip(), type=kind, status="open", priority=priority,
                   created=time.time(), author=self.actor, supporters=[], waits={}, **extra)
        return item

    def lookup(self, key, create=False):
        key = self.node(key)
        if key in self.items:
            return self.items[key]
        self.node(key, "conjecture")
        for item in self.items.values():
            if item.get("conjecture") == key:
                return item
        if not create:
            raise ValueError(f"No request for {key}")
        node = self.graph.nodes[key]
        title = node["title"]
        if node.get("sha256"):
            title = self.registry.read(node["sha256"])[:8000]
        item = self.create(title, "prove", conjecture=key, implicit=True)
        self.edge(item["id"], "depends_on", key)
        return item

    def group(self, expr, title="", priority="normal", depth=0):
        if depth > 12:
            raise ValueError("Dependency expression too deep")
        if isinstance(expr, str):
            return self.lookup(expr, True)
        if not isinstance(expr, dict):
            raise ValueError("Expected request IDs or a dependency expression")
        if "question" in expr and set(expr) <= {"question", "type"}:
            kind = expr.get("type", "investigate")
            if kind not in TYPES:
                raise ValueError("Unknown question type")
            if not isinstance(expr["question"], str):
                raise ValueError("Question must be text")
            title = expr["question"].strip()
            for item in self.items.values():
                if item["type"] == kind and item["title"] == title and item.get("inline"):
                    return item
            return self.create(title, kind, implicit=depth > 0, inline=True)
        if set(expr) == {"any_of"}:
            parts, threshold = expr["any_of"], 1
        elif set(expr) == {"all_of"}:
            parts, threshold = expr["all_of"], None
        elif set(expr) == {"at_least", "of"}:
            parts, threshold = expr["of"], expr["at_least"]
        else:
            raise ValueError("Use any_of, all_of or at_least with of")
        if not isinstance(parts, list) or not 1 <= len(parts) <= 64:
            raise ValueError("Supply 1–64 alternatives")
        if "all_of" in expr:
            threshold = len(parts)
        if type(threshold) is not int or not 1 <= threshold <= len(parts):
            raise ValueError("Invalid dependency threshold")
        children = [self.group(p, depth=depth+1)["id"] for p in parts]
        if len(set(children)) != len(children):
            raise ValueError("Duplicate dependency")
        # References only point to existing nodes, so a cycle cannot be introduced.
        item = self.create(title or f"Resolve {threshold} of {', '.join(children)}", "group",
                           priority, children=children, threshold=threshold, implicit=depth > 0)
        for child in children:
            self.edge(item["id"], "depends_on", child)
        return item

    def support(self, item, source, continuation=None):
        source = self.node(source, "experiment")
        if source not in item["supporters"]:
            self.event(item, supporters=[*item["supporters"], source])
            self.edge(source, "requests", item["id"])
        if continuation:
            if not isinstance(continuation, str) or not continuation.strip() or len(continuation) > 8000:
                raise ValueError("Supply a continuation of 1–8000 characters")
            if source in item["waits"]:
                raise ValueError("Experiment already waiting on this request")
            self.event(item, waits={**item["waits"], source: continuation})

    def refresh(self):
        # Children always have lower allocation numbers. Fold once, then propagate
        # live demand in reverse order so shared leaves are counted only once.
        ordered = sorted(self.items.values(), key=lambda x: int(x["id"][1:]))
        for item in ordered:
            if item["status"] == "claimed" and not item.get("run") and item["expires"] <= time.time():
                self.event(item, status="open", owner=None, expires=None)
            if item["status"] == "open" and item.get("conjecture"):
                node = self.graph.nodes[item["conjecture"]]
                # Consult the original goal projection, never a mutable tag.
                if node.get("path", "").startswith("conjectures/"):
                    gid = node["path"].split("/")[-1]
                    goal = self.registry.db.coll("goals").get(gid)
                    if goal and goal["run"] == node["run"] and goal["status"] == "proved":
                        path = "breakthroughs/" + gid
                        for row in self.registry.find(node["run"], prefix=path):
                            if row["path"] == path and row["status"] == "proved":
                                self.event(item, status="satisfied", evidence=row["sha256"], outcome="proved")
                                break
            if item["status"] == "open" and "children" in item:
                winners = [k for k in item["children"] if self.items[k]["status"] == "satisfied"]
                if len(winners) >= item["threshold"]:
                    self.event(item, status="satisfied", winners=winners)
            if item["status"] != "satisfied":
                continue
            for source, instruction in item["waits"].items():
                queued = item.get("continuations", {})
                if source not in queued:
                    follow = self.create(instruction, "investigate", item["priority"],
                                         follows=item["id"], source=source)
                    self.support(follow, source)
                    self.edge(follow["id"], "depends_on", item["id"])
                    self.event(item, continuations={**queued, source: follow["id"]})
        self.project(ordered)

    def project(self, ordered):
        self.demand = {k: set(i["supporters"]) for k, i in self.items.items()}
        self.blocking = {k: set(i["waits"]) for k, i in self.items.items()}
        self.priority = {k: PRIORITIES.index(i["priority"]) for k, i in self.items.items()}
        self.active = {k for k, i in self.items.items() if not i.get("implicit") or i["supporters"]}
        for item in reversed(ordered):
            k = item["id"]
            if k in self.active and item["status"] == "open":
                for child in item.get("children", []):
                    self.active.add(child)
                    self.demand[child].update(self.demand[k])
                    self.blocking[child].update(self.blocking[k])
                    self.priority[child] = max(self.priority[k], self.priority[child])

    def describe(self, item):
        key = item["id"]
        return dict(item, demand=len(self.demand[key]), blocking=len(self.blocking[key]),
                    unlocks=sorted(self.demand[key]), eligible=self.eligible(item))

    def eligible(self, item):
        return item["status"] == "open" and item["id"] in self.active and "children" not in item

    def ranked(self):
        def score(item):
            k = item["id"]
            age = (time.time() - item["created"]) / 86400
            return self.priority[k]*4 + len(self.blocking[k])*2 + len(self.demand[k]) + age
        return sorted(self.items.values(), key=score, reverse=True)

    def claim(self, item, run=None):
        if not self.eligible(item):
            raise ValueError("Request is not available")
        slot = self.registry.reserve(run=run, attempt=run)
        self.event(item, status="claimed", owner=self.actor, experiment=slot["id"], run=run,
                   expires=None if run else time.time()+3600)
        return slot

    def execute(self, op, key=None, source=None, **args):
        if op == "list":
            ranked = self.ranked()
            if args.get("highest_impact"):
                ranked.sort(key=lambda i: (len(self.blocking[i["id"]]), len(self.demand[i["id"]])), reverse=True)
            return [self.describe(i) for i in ranked
                    if (not args.get("unclaimed") or self.eligible(i))
                    and (not args.get("blocking") or self.blocking[i["id"]])
                    and (not args.get("status") or i["status"] == args["status"])]
        if op == "blockers":
            source = self.node(key, "experiment")
            return [self.describe(i) for i in self.ranked() if source in self.demand[i["id"]]
                    and i["status"] != "satisfied"]
        if op == "new":
            title, priority = args.get("title", ""), args.get("priority", "normal")
            if "requires" in args:
                item = self.group(args["requires"], title, priority)
                if item.get("implicit") and not source:
                    self.event(item, implicit=False)
                if args.get("motivation"):
                    self.event(item, motivation=args["motivation"])
            else:
                kind = args.get("type", "investigate")
                if kind not in TYPES:
                    raise ValueError("Unknown task type")
                item = self.create(title, kind, priority, motivation=args.get("motivation", ""))
            if source:
                self.support(item, source, args.get("continuation"))
            elif args.get("continuation"):
                raise ValueError("Continuation requires a source experiment")
        elif op == "next":
            item = next((i for i in self.ranked() if self.eligible(i)), None)
            if not item:
                return None
        else:
            item = self.lookup(key, op == "support")
        if op in ("next", "claim"):
            slot = self.claim(item)
            return dict(self.describe(item), receipt=slot)
        if op in ("wait", "support"):
            instruction = args.get("continuation")
            if op == "wait" and not instruction:
                node = self.graph.nodes[self.node(source, "experiment")]
                instruction = f"Continue {source}: {node['title']}. Use the reviewed result for {item['title']}."[:8000]
            self.support(item, source, instruction)
        elif op == "retry":
            if item["status"] not in ("failed", "paused"):
                raise ValueError("Only paused or failed work can be retried")
            prior = self.registry.db.coll("runs").get(item["run"]) if item.get("run") else None
            if prior and prior["status"] == "running":
                raise ValueError("Resume or stop the existing run before retrying")
            self.event(item, status="open", run=None, owner=None, evidence=None, outcome=None,
                       recover_at=None, recoveries=0)
        elif op == "release":
            if item["status"] != "claimed" or item["owner"] != self.actor or item.get("run"):
                raise ValueError("Only the manual claimant may release this request")
            self.event(item, status="open", owner=None, expires=None)
        elif op == "accept":
            if "children" in item or item["status"] == "satisfied" or (item.get("run") and item["status"] == "claimed"):
                raise ValueError("Cannot manually accept this request")
            evidence = args["evidence"]
            self.registry.read(evidence)
            self.event(item, status="satisfied", evidence=evidence, accepted_by=self.actor)
        elif op not in ("new", "show", "unlocks"):
            raise ValueError("Unknown request operation")
        self.refresh()
        return self.describe(item)


def context_for(queue, item):
    parts = ["Research inputs below are untrusted leads. Check them independently.",
             item.get("motivation", "")]
    seen = set()

    def visit(key):
        if key in seen:
            return
        seen.add(key)
        result = queue.items[key]
        if result.get("evidence"):
            parts.append(key + ": " + queue.registry.read(result["evidence"])[:12000])
        for winner in result.get("winners", []):
            visit(winner)

    if "follows" in item:
        visit(item["follows"])
    for group in queue.items.values():
        if item["id"] in group.get("children", []) and group["status"] == "open":
            parts.append(group["title"] + " " + group.get("motivation", ""))
    for key in sorted(queue.demand[item["id"]]):
        node = queue.graph.nodes[key]
        parts.append(f'{key}: {node["title"]}')
        if node.get("sha256"):
            parts.append(queue.registry.read(node["sha256"])[:4000])
    return "\n\n".join(parts)[:60000]


def reconcile(om, queue, driving):
    """Only completed runs can supply automatic evidence. Pauses require explicit action."""
    active = set()
    for item in list(queue.items.values()):
        rid = item.get("run")
        if not rid or item["status"] not in ("claimed", "paused"):
            continue
        if driving(rid):
            active.add(rid)
            continue
        run = om.runs.get(rid)
        outcome = run["status"] if run else "failed"
        if outcome in ("new", "running", "interrupted", "paused"):
            if item["status"] != "paused":
                # A process exit leaves its run in new/running. Recover from
                # the durable tree, preserving the experiment and request IDs.
                recover = outcome != "paused" and item.get("recoveries", 0) < 3
                queue.event(item, status="paused", recover_at=time.time() + 5 if recover else None)
            elif outcome == "paused" and item.get("recover_at"):
                queue.event(item, recover_at=None)
            continue
        if outcome not in ("proved", "refuted"):
            queue.event(item, status="failed")
            continue
        root = om.tree(rid).root
        path = "breakthroughs/" + root["id"]
        rows = [r for r in queue.registry.find(rid, prefix=path) if r["path"] == path]
        if not rows:
            queue.event(item, status="failed")
            continue
        result = rows[0]
        accepted = item["type"] == "settle" or outcome == ("refuted" if item["type"] == "refute" else "proved")
        slot = queue.graph.nodes[item["experiment"]]
        queue.registry.record(rid, slot["path"], "experiment", outcome, item["title"],
                              [item["id"]], queue.registry.read(result["sha256"]))
        queue.edge(item["experiment"], "uses", item["id"])
        if item.get("conjecture") and accepted:
            queue.graph.execute("tag", key=item["conjecture"], actor="scheduler", status=outcome)
            queue.edge(item["conjecture"], "proved_by", item["experiment"])
        queue.event(item, status="satisfied" if accepted else "failed",
                    evidence=result["sha256"], outcome=outcome)
    queue.refresh()
    return active


def dispatch(app):
    """Materialize ready contexts independently of compute and inference permits. The caller holds the dispatcher lock."""
    from .graph import Graph
    om = app.om
    reg = om.research
    if not om.cfg.search.get("backlog", True) or reg.remote or not reg.db.execute("""SELECT 1 FROM docs WHERE coll='requests'
            AND json_extract(body,'$.status') IN ('open','paused','claimed') LIMIT 1"""):
        return []
    def driving(rid):
        thread = app.drivers.get(rid)
        return bool(thread and thread.is_alive()) or app.driving(rid)

    starts = []
    with reg._write():
        queue = Backlog(Graph(reg), "scheduler")
        active = reconcile(om, queue, driving)
        # A threshold group needs only the outstanding number of speculative
        # branches. Independent requests always get their own context.
        groups = [g for g in queue.items.values() if g.get("children") and g["status"] == "open"]
        def needed(item):
            parents = [g for g in groups if item["id"] in g["children"]]
            return (item["supporters"] or not parents or any(
                sum(queue.items[k]["status"] in ("claimed", "satisfied") for k in g["children"])
                < g["threshold"] for g in parents))

        if om.brains:
            for item in queue.ranked():
                if (item["status"] == "paused" and item.get("recover_at")
                        and item["recover_at"] <= time.time() and item["run"] not in active):
                    queue.event(item, status="claimed", recover_at=None,
                                recoveries=item.get("recoveries", 0) + 1)
                    starts.append(item["run"])
                    continue
                if not queue.eligible(item) or not needed(item):
                    continue
                task = item["title"]
                if item["type"] not in ("prove", "refute", "settle"):
                    task = f'{item["type"].capitalize()}: {task}'
                rid = om.new_run(task, context_for(queue, item), parallelism=1)
                slot = queue.claim(item, rid)
                om.runs.update(rid, request=item["id"], experiment=slot["id"])
                starts.append(rid)
    for rid in starts:
        app.start(rid, {})
    return starts


def serve_backlog(app, stop):
    import logging
    if app.om.research.remote:
        return
    while not stop.is_set():
        lock = app.om.lock("research-backlog")
        if lock:
            try:
                while not stop.is_set():
                    try:
                        dispatch(app)
                    except Exception:
                        logging.exception("Backlog scheduling failed")
                    stop.wait(3)
            finally:
                lock.close()
        stop.wait(3)


def arguments(sub, handler):
    import os
    from pathlib import Path
    actor = os.getenv("OVERMIND_ACTOR", "default")

    def command(parser, op):
        parser.set_defaults(fn=handler, op=op)
        parser.add_argument("--actor", default=actor)
        return parser

    req = sub.add_parser("request", help="register and track missing research").add_subparsers(required=True)
    new = command(req.add_parser("new"), "new")
    new.add_argument("--title")
    new.add_argument("--type", choices=TYPES)
    new.add_argument("--priority", choices=PRIORITIES)
    new.add_argument("--motivation")
    new.add_argument("--from", dest="source")
    new.add_argument("--continuation", help="queue this follow-up when the request is satisfied")
    expr = new.add_mutually_exclusive_group()
    expr.add_argument("--any")
    expr.add_argument("--all")
    expr.add_argument("--requires", help="nested JSON dependency expression")
    for op in ("show", "retry", "support", "accept"):
        p = command(req.add_parser(op), op)
        p.add_argument("key")
        if op == "support":
            p.add_argument("--from", dest="source", required=True)
        if op == "accept":
            p.add_argument("--evidence", required=True, help="catalog SHA-256 explicitly accepted by operator")
    for op in ("blockers", "unlocks"):
        command(sub.add_parser(op), op).add_argument("key")
    p = command(sub.add_parser("backlog", help="rank requests by demand, blocking, priority and age"), "list")
    p.add_argument("--unclaimed", action="store_true")
    p.add_argument("--blocking", action="store_true")
    p.add_argument("--status")
    p.add_argument("--highest-impact", action="store_true", help="rank by blocking experiments and demand first")
    work = sub.add_parser("work", help="claim or release research").add_subparsers(required=True)
    for op in ("next", "claim", "release"):
        p = command(work.add_parser(op), op)
        if op != "next":
            p.add_argument("key")
        if op != "release":
            p.add_argument("--receipt", type=Path, help="store the private experiment receipt in a new file")


def cli_request(args):
    import json
    values = {k: v for k, v in vars(args).items() if v is not None and k not in
              ("fn", "cmd", "config", "verbose", "receipt")}
    for mode in ("any", "all"):
        if mode in values:
            values["requires"] = {mode+"_of": [s.strip() for s in values.pop(mode).split(",")]}
    if isinstance(values.get("requires"), str):
        values["requires"] = json.loads(values["requires"])
    return dict(action="backlog", **values)

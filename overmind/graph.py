"""Central graph over catalog heads. All commands run in one registry transaction."""
import json
import re
import time

PREFIX = {"experiment": "T", "theorem": "TH", "conjecture": "C", "breakthrough": "B", "request": "R", "frontier": "F"}
FACETS = {"technique": "techniques", "domain": "domains", "object": "objects"}
PLURALS = {**FACETS, **{k: k + "s" for k in PREFIX}}
RELATIONS = ("extends", "uses", "contradicts", "inspired_by", "produces", "conjectures",
             "proved_by", "generalizes", "depends_on", "may_unlock", "requests")


def identifier(value):
    match = re.fullmatch(r"(TH|T|B|C|R|F)([0-9]{1,9})", value.upper())
    if not match:
        raise ValueError(f"Invalid graph ID {value}")
    return f"{match[1]}{int(match[2]):03d}"


def label(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", value):
        raise ValueError(f"Invalid label {value}")
    return value


class Graph:
    def __init__(self, registry):
        self.registry = registry
        self.sql = registry.db.execute
        self.sql("""CREATE TABLE IF NOT EXISTS graph_events(
            seq INTEGER PRIMARY KEY, created REAL, actor TEXT, event TEXT)""")
        self.sql("""CREATE TABLE IF NOT EXISTS graph_views(name TEXT PRIMARY KEY, filters TEXT)""")
        self.sql("""CREATE TABLE IF NOT EXISTS graph_subscriptions(
            actor TEXT, topic TEXT, filters TEXT, cursor INTEGER, PRIMARY KEY(actor,topic))""")
        self.nodes = {}
        self.edges = {}
        self.high = dict.fromkeys(PREFIX, 0)
        sources = {}
        for key, run, path, kind in self.sql("SELECT id,run,path,kind FROM graph_nodes"):
            sources[run, path, kind] = key
            self.high[kind] = max(self.high[kind], int(key[len(PREFIX[kind]):]))
            self.nodes[key] = self.empty(key, kind)
        rows = registry.find(limit=-1)[::-1]
        # Claim every legacy T number before numbering unnumbered explorations.
        imports = {}
        for row in rows:
            match = re.fullmatch(r"breakthroughs/imports/([Tt][0-9]{1,9})", row["path"])
            if match:
                key = identifier(match[1])
                imports[row["seq"]] = key
                self.high["experiment"] = max(self.high["experiment"], int(key[1:]))
        for row in rows:
            kind = row["kind"]
            if kind == "progress":
                continue
            kinds = ["experiment"] if kind == "slot" else [kind]
            if kind == "breakthrough" and row["path"].startswith("breakthroughs/imports/"):
                kinds = ["experiment", "breakthrough"]
                if any(f.startswith("THEOREMS_") for f in row["files"]):
                    kinds.append("theorem")
            ids = []
            for k in kinds:
                source = row["run"], row["path"], k
                key = sources.get(source)
                if not key:
                    preferred = imports.get(row["seq"]) if k == "experiment" else None
                    key = self.allocate(k, *source[:2], preferred=preferred)
                ids.append(key)
                node = self.nodes[key]
                node.update({f: row[f] for f in ("run", "path", "sha256", "files", "tags")})
                node.update(title=row["summary"], status=row["status"], revision=row["seq"])
            for target in ids[1:]:
                self.edges[ids[0], "produces", target] = {"origin": "catalog"}
        self.events = []
        revisions = {}
        for seq, created, actor, data in self.sql("SELECT * FROM graph_events ORDER BY seq"):
            event = json.loads(data)
            self.events.append(dict(event, seq=seq, created=created, actor=actor))
            if "revision" in event:
                revisions[event["id"]] = event["revision"]
            else:
                self.apply(event)
        for key, node in self.nodes.items():
            # A source-only revision can supersede a theorem report. Keep the
            # prior theorem addressable at its last published revision.
            if key in revisions and "revision" not in node:
                row, = self.sql("SELECT run,path,digest,files,tags,summary,status FROM research WHERE seq=?",
                                (revisions[key],))
                node.update(run=row[0], path=row[1], sha256=row[2], files=json.loads(row[3]),
                            tags=json.loads(row[4]), revision=revisions[key])
                node.setdefault("title", row[5])
                node.setdefault("status", row[6])
            if node.get("revision") != revisions.get(key):
                self.log("catalog", dict(id=key, revision=node["revision"]))

    @staticmethod
    def empty(key, kind):
        return dict(id=key, kind=kind, techniques=[], domains=[], objects=[])

    def allocate(self, kind, run=None, path=None, preferred=None):
        if preferred and preferred not in self.nodes:
            key = preferred
        else:
            self.high[kind] += 1
            key = f"{PREFIX[kind]}{self.high[kind]:03d}"
        self.sql("INSERT INTO graph_nodes VALUES(?,?,?,?)", (key, run, path, kind))
        self.nodes[key] = self.empty(key, kind)
        return key

    def log(self, actor, event):
        now = time.time()
        seq, = self.sql("INSERT INTO graph_events(created,actor,event) VALUES(?,?,?) RETURNING seq",
                        (now, actor, json.dumps(event)))[0]
        self.events.append(dict(event, seq=seq, created=now, actor=actor))

    def apply(self, event):
        node = self.nodes[event["id"]]
        node.update(event.get("set", {}))
        for field, values in event.get("facets", {}).items():
            current = set(node[field])
            node[field] = sorted(current.difference(values) if event.get("remove") else current.union(values))
        if event.get("frontier") in ("submit", "limitation"):
            self.edges[event["experiment"], "contributes_to", event["id"]] = {"origin":"frontier"}
        if "relation" in event:
            edge = event["id"], event["relation"], event["target"]
            if event["state"] == "retracted":
                self.edges.pop(edge, None)
            else:
                self.edges[edge] = {k: event[k] for k in ("state", "evidence")}

    def show(self, key):
        links = [dict(source=s, relation=r, target=t, **data)
                 for (s, r, t), data in self.edges.items() if key in (s, t)]
        return dict(self.nodes[key], links=links)

    def search(self, filters):
        f = dict(filters)
        if "view" in f:
            rows = self.sql("SELECT filters FROM graph_views WHERE name=?", (f.pop("view"),))
            if not rows:
                raise ValueError("Unknown view")
            f = {**json.loads(rows[0][0]), **f}
        found = set(self.nodes)
        for field, value in f.items():
            if field in FACETS:
                terms = set(map(label, value.split(",")))
                found &= {k for k, n in self.nodes.items() if terms <= set(n[FACETS[field]])}
            elif field in ("kind", "status", "id"):
                found &= {k for k, n in self.nodes.items() if n.get(field) == value}
            elif field == "impact" and value == "high":
                found &= {k for k, n in self.nodes.items() if n["kind"] == "request"
                          and n.get("priority") in ("high", "critical")}
            elif field == "related":
                key = identifier(value)
                found &= {t if s == key else s for s, _, t in self.edges if key in (s, t)}
            elif field == "depends_on":
                target = identifier(value)
                found &= {s for s, r, t in self.edges if t == target
                          and r in ("uses", "extends", "depends_on")}
            else:
                raise ValueError("Unknown filter")
        return sorted(found)

    def execute(self, action, actor="default", filters=None, key=None, **args):
        if action == "frontier":
            from .frontier import execute
            return execute(self, actor, key=key, **args)
        if action == "backlog":
            from .backlog import Backlog
            return Backlog(self, actor).execute(key=key, **args)
        f = filters or {}
        if action == "view":
            name = label(args["name"])
            if "view" in f:
                raise ValueError("Save the underlying filters")
            self.search(f)
            self.sql("INSERT INTO graph_views VALUES(?,?) ON CONFLICT(name) DO UPDATE SET filters=excluded.filters",
                     (name, json.dumps(f)))
            return name
        if action == "search":
            return [self.show(k) for k in self.search(f)]
        if action == "subscribe":
            topic = args["topic"]
            field, _, value = topic.partition(":")
            if topic == "breakthroughs":
                f = {"kind": "breakthrough"}
            elif topic == "backlog:high-impact":
                f = {"impact": "high"}
            elif field in PREFIX:
                node_id = identifier(value)
                if not node_id.startswith(PREFIX[field]) or (field == "experiment" and node_id.startswith("TH")):
                    raise ValueError("Wrong ID for topic")
                f = {"id": node_id}
            elif field in (*FACETS, "view"):
                f = {field: label(value)}
            else:
                raise ValueError("Unknown subscription")
            self.search(f)
            self.sql("INSERT OR IGNORE INTO graph_subscriptions VALUES(?,?,?,?)",
                     (actor, topic, json.dumps(f), len(self.events)))
            return topic
        if action == "notifications":
            result = {}
            for topic, data, cursor in self.sql("SELECT topic,filters,cursor FROM graph_subscriptions WHERE actor=?", (actor,)):
                ids = set(self.search(json.loads(data)))
                for event in self.events[cursor:]:
                    if event["id"] in ids or event.get("target") in ids:
                        result.setdefault(event["seq"], dict(event, topics=[]))["topics"].append(topic)
            self.sql("UPDATE graph_subscriptions SET cursor=? WHERE actor=?", (len(self.events), actor))
            return [result[i] for i in sorted(result)]
        if action == "new":
            kind = args["kind"]
            if kind not in PREFIX or kind in ("experiment", "request", "frontier"):
                raise ValueError("Use experiment new, request new or frontier propose")
            key = self.allocate(kind)
        elif action == "show" and "/" in key:
            *parts, key = key.strip("/").split("/")
            fields = {v: k for k, v in PLURALS.items()}
            if len(parts) == 1 and parts[0] in fields:
                f = {"kind": fields[parts[0]]}
            elif len(parts) == 2 and parts[0] in (*FACETS.values(), "related", "views"):
                f = {fields.get(parts[0], parts[0].removesuffix("s")): parts[1]}
            else:
                raise ValueError("Unknown virtual path")
        key = identifier(key)
        if key not in self.nodes or (action == "show" and key not in self.search(f)):
            raise ValueError(f"No matching entity {key}")
        if action == "show":
            return self.show(key)
        if action == "history":
            return [e for e in self.events if key in (e["id"], e.get("target"))]
        event = dict(id=key, reason=args.get("reason", ""))
        if self.nodes[key]["kind"] == "frontier" and (args.get("title") or args.get("status")):
            raise ValueError("Frontier definitions are immutable")
        if self.nodes[key]["kind"] == "request" and args.get("status"):
            raise ValueError("Use request commands to change request status")
        if action in ("tag", "new"):
            if not f.keys() <= FACETS.keys():
                raise ValueError("Unknown classification")
            event["facets"] = {FACETS[k]: list(map(label, v.split(","))) for k, v in f.items()}
            event["remove"] = args.get("remove", False)
            event["set"] = {k: args[k] for k in ("title", "status") if args.get(k)}
            if action == "new":
                event["set"].setdefault("status", "open" if kind == "conjecture" else "unreviewed")
        elif action == "link":
            target = identifier(args["target"])
            if target not in self.nodes or target == key or args["relation"] not in RELATIONS:
                raise ValueError("Supply a valid relationship and distinct existing target")
            event.update(target=target, relation=args["relation"], state=args.get("state", "asserted"),
                         evidence=args.get("evidence", ""))
        else:
            raise ValueError("Unknown graph operation")
        self.apply(event)
        self.log(actor, event)
        return self.show(key)


def arguments(sub, handler):
    import os
    for command in ("entity", "tag", "link", "search", "view", "subscribe", "notifications", "history"):
        p = sub.add_parser(command, help=f"research graph {command}")
        p.set_defaults(fn=handler, action=command)
        p.add_argument("--actor", default=os.getenv("OVERMIND_ACTOR", "default"))
        if command == "entity":
            p = p.add_subparsers(dest="action", required=True)
            p.add_parser("show").add_argument("key")
            p = p.add_parser("new")
            p.add_argument("kind", choices=["theorem", "conjecture", "breakthrough"])
            p.add_argument("--title", required=True)
            p.add_argument("--status")
        if command in ("tag", "link", "history"):
            p.add_argument("key")
        if command in ("tag", "link", "entity"):
            p.add_argument("--reason")
        if command == "tag":
            p.add_argument("--remove", action="store_true")
            p.add_argument("--title")
            p.add_argument("--status")
        if command == "link":
            group = p.add_mutually_exclusive_group(required=True)
            for relation in RELATIONS:
                group.add_argument("--" + relation.replace("_", "-"), dest=relation)
            p.add_argument("--state", choices=["asserted", "verified", "disputed", "retracted"], default="asserted")
            p.add_argument("--evidence")
        if command == "subscribe":
            p.add_argument("topic")
        if command == "view":
            p.add_argument("create", choices=["create"])
            p.add_argument("name")
        if command in ("tag", "search", "view", "entity"):
            for field in FACETS:
                p.add_argument("--" + field)
        if command in ("search", "view"):
            if command == "search":
                p.add_argument("--view")
            p.add_argument("--related")
            p.add_argument("--depends-on")
            p.add_argument("--kind", choices=list(PREFIX))
            p.add_argument("--conjectures", dest="kind", action="store_const", const="conjecture")
            p.add_argument("--status")
            p.add_argument("--failed", dest="status", action="store_const", const="failed")


def request(args):
    values = {k: v for k, v in vars(args).items()
              if k not in ("fn", "cmd", "config", "verbose", "create") and v is not None}
    fields = list(FACETS)
    if args.action in ("search", "view"):
        fields += ["related", "depends_on", "kind", "status", "view"]
    values["filters"] = {k: values.pop(k) for k in fields if k in values}
    if args.action == "link":
        relation = next(r for r in RELATIONS if r in values)
        values.update(relation=relation, target=values.pop(relation))
    return values

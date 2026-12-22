"""Versioned numeric objectives. Graph events are the ledger, summaries are disposable."""
import json
import os
import re
from decimal import Decimal, InvalidOperation

from .graph import identifier, label

PRIORITIES = ("low", "normal", "high", "critical")
TIERS = ("verified", "candidate", "speculative")


def text(value, name, size=500):
    if not isinstance(value, str) or not value.strip() or len(value) > size:
        raise ValueError(f"Supply {name} (1–{size} characters)")
    return value.strip()


def point(metrics, raw):
    """Keep decimal strings so the dashboard and CLI agree even beyond float precision."""
    if not isinstance(raw, dict):
        if len(metrics) != 1:
            raise ValueError("Supply a named value for every metric")
        raw = {next(iter(metrics)): raw}
    if set(raw) != set(metrics):
        raise ValueError("Expected exactly these metrics: " + ", ".join(metrics))
    values = {}
    for name in metrics:
        value = str(raw[name]).strip()
        if len(value) > 100 or not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
            raise ValueError(f"Invalid decimal for {name}")
        try:
            values[name] = str(Decimal(value))
        except InvalidOperation:
            raise ValueError(f"Invalid decimal for {name}") from None
    return values


def relation(metrics, a, b):
    better = worse = False
    for k, direction in metrics.items():
        x, y = Decimal(a[k]), Decimal(b[k])
        if x != y:
            if (x < y) == (direction == "minimize"):
                better = True
            else:
                worse = True
    if better and worse:
        return "tradeoff"
    return "better" if better else "worse" if worse else "equal"


def leaders(metrics, candidates):
    result = []
    for entry in candidates:
        comparisons = [relation(metrics, entry["values"], other["values"]) for other in result]
        if "worse" not in comparisons:
            result = [other for other, rel in zip(result, comparisons) if rel != "better"]
            result.append(entry)
    return result


def compare(board, values, tier="verified"):
    if tier not in TIERS:
        raise ValueError("Unknown comparison tier")
    metrics = board["metrics"]
    current = board["leaders"][tier]
    rels = {e["seq"]:relation(metrics, values, e["values"]) for e in current}
    status = ("first" if not current else "dominated" if "worse" in rels.values()
              else "tie" if "equal" in rels.values() else "improvement" if "better" in rels.values()
              else "tradeoff")
    return dict(id=board["id"], version=board["version"], values=values, tier=tier,
                result=status, current=current, supersedes=[k for k,v in rels.items() if v=="better"],
                meets_target=relation(metrics, values, board["target"]) in ("better","equal")
                if board.get("target") else None)


def project(events):
    board = {}
    entries, intents, limitations = {}, {}, []
    for e in events:
        action = e["frontier"]
        if action == "propose":
            board.update(id=e["id"], **e["set"])
            board.setdefault("priority", "normal")
        elif action == "priority":
            board["priority"] = e["priority"]
        elif action == "submit":
            entries[e["seq"]] = dict(e)
            intents.pop(e["experiment"], None)
        elif action == "review":
            entries[e["submission"]].update(tier=e["decision"], review=e)
        elif action == "intent":
            intents[e["experiment"]] = e
        elif action == "withdraw":
            intents.pop(e["experiment"], None)
        elif action == "limitation":
            limitations.append(e)
        board.update(version=e["seq"], updated=e["created"])
    if not board:
        raise ValueError("Frontier did not exist at that version")
    board.update(entries=list(entries.values()), intents=list(intents.values()), limitations=limitations)
    board["leaders"] = {tier:leaders(board["metrics"], (e for e in entries.values() if e["tier"] == tier))
                        for tier in TIERS}
    return board


def summary(board):
    info = {k:board[k] for k in ("id","title","scope","metrics","target","version","updated","priority")}
    info.update(intents=len(board["intents"]), limitations=len(board["limitations"]),
                pending=sum(e["tier"]=="candidate" for e in board["entries"]),
                counts={t:len(board["leaders"][t]) for t in TIERS})
    info["leaders"] = {t:[{k:e[k] for k in ("seq","values","experiment")} for e in board["leaders"][t][:5]]
                       for t in TIERS}
    return info


def snapshots(registry):
    return registry.db.coll("frontiers").find(order="-version")


def reference(graph, key, kind=None):
    if not isinstance(key, str):
        raise ValueError("An existing graph ID is required")
    key = identifier(key)
    node = graph.nodes.get(key)
    if not node or (kind and node["kind"] != kind):
        raise ValueError(f"Unknown {kind or 'entity'} {key}")
    return node


def experiment_owner(graph, experiment):
    if "owner" in experiment:
        return experiment["owner"]
    # Legacy imports store worker identities in the reservation. Receipt
    # hashes identify a capability, not a named actor.
    slots = graph.sql("SELECT owner FROM theory_slots WHERE run=? AND 'breakthroughs/imports/' || key=?",
                      (experiment["run"], experiment["path"]))
    if slots and slots[0][0].startswith("attempt:"):
        return slots[0][0].removeprefix("attempt:")


def evidence_for(graph, experiment, evidence):
    if evidence is not None and not isinstance(evidence, str):
        raise ValueError("Expected a graph ID or SHA-256")
    source = experiment
    if evidence and not re.fullmatch("[0-9a-f]{64}", evidence):
        source = reference(graph, evidence)
        evidence = source.get("sha256")
    elif not evidence:
        evidence = experiment.get("sha256")
    if not evidence:
        raise ValueError("Register the experiment or cite a catalog artifact before submitting")
    graph.registry.read(evidence)
    ref = {"sha256":evidence}
    if source.get("sha256") == evidence or evidence in source.get("files", {}).values():
        ref.update(source=source["id"], revision=source["revision"], files=source["files"])
    return ref


def execute(graph, actor, op, key=None, **args):
    priority = args.get("priority", "normal")
    if priority not in PRIORITIES:
        raise ValueError("Unknown priority")
    if op == "list":
        return snapshots(graph.registry)
    if op == "propose":
        metrics = args.get("metrics", {"value": args.get("objective")})
        if not isinstance(metrics, dict) or not 1 <= len(metrics) <= 8:
            raise ValueError("Provide one to eight metrics")
        for name, direction in metrics.items():
            label(name)
            if direction not in ("minimize","maximize"):
                raise ValueError("Choose minimize or maximize for each metric")
        target = point(metrics, args["target"]) if args.get("target") is not None else None
        fields = dict(title=text(args.get("title"), "title", 160), scope=text(args.get("scope"), "scope"),
                      metrics=metrics, target=target, priority=priority)
        key = graph.allocate("frontier")
        event = dict(id=key, frontier=op, set=fields)
        events = []
    else:
        key = reference(graph, key, "frontier")["id"]
        events = [e for e in graph.events if e["id"] == key and "frontier" in e]
        if op == "history":
            return events
        if op == "show" and args.get("at") is not None:
            events = [e for e in events if e["seq"] <= args["at"]]
        board = project(events)
        if op == "show":
            return board
        if op == "compare":
            return compare(board, point(board["metrics"], args.get("value")), args.get("tier","verified"))
        event = dict(id=key, frontier=op)
        if op == "priority":
            event.update(priority=priority, set={"priority":priority})
        elif op == "review":
            seq, decision = args.get("submission"), args.get("decision")
            entry = next((e for e in board["entries"] if e["seq"] == seq), None)
            if not entry or entry["tier"] == "rejected" or decision not in ("verified","rejected"):
                raise ValueError("Choose a pending submission to verify or a live result to reject")
            if decision == "verified":
                if entry["tier"] != "candidate":
                    raise ValueError("Only candidates can be verified")
                experiment = reference(graph, entry["experiment"], "experiment")
                # Older versions logged operator UI submissions as dashboard.
                submitter = "operator" if entry["actor"] == "dashboard" else entry["actor"]
                if actor in (entry["actor"], submitter, experiment_owner(graph, experiment)):
                    raise ValueError("Independent review required")
            elif entry["tier"] == "verified" and actor != "operator":
                raise ValueError("Only operator can retract verified results")
            before = {e["seq"] for e in board["leaders"]["verified"]}
            entry["tier"] = decision
            after = {e["seq"] for e in leaders(board["metrics"], (
                e for e in board["entries"] if e["tier"] == "verified"))}
            event.update(submission=seq, decision=decision, target=entry["experiment"],
                         values=entry["values"], gained=sorted(after - before), lost=sorted(before - after),
                         reason=text(args.get("reason"), "review rationale"))
        elif op in ("submit","intent","withdraw","limitation"):
            experiment = reference(graph, args.get("experiment"), "experiment")
            event.update(experiment=experiment["id"], target=experiment["id"])
            if op in ("submit","intent"):
                values = point(board["metrics"], args.get("value"))
                event.update(values=values, comparison=compare(board, values)["result"])
            if op in ("submit","limitation"):
                event["evidence"] = evidence_for(graph, experiment, args.get("evidence"))
            if op == "submit":
                tier = args.get("tier","candidate")
                if tier not in ("candidate","speculative"):
                    raise ValueError("Independent review required")
                event["tier"] = tier
                for old in board["entries"]:
                    if (old["experiment"] == event["experiment"] and old["evidence"] == event["evidence"]
                            and old["tier"] in (tier, "verified")
                            and relation(board["metrics"], old["values"], values) == "equal"):
                        return old
            if op in ("intent","limitation"):
                event["reason"] = text(args.get("reason"), "rationale")
            if op == "withdraw" and not any(i["experiment"] == event["experiment"] for i in board["intents"]):
                raise ValueError("No active intent for this experiment")
        else:
            raise ValueError("Unknown frontier operation")
    graph.log(actor, event)
    saved = graph.events[-1]
    result = project([*events,saved])
    graph.registry.db.coll("frontiers").put(summary(result))
    return summary(result) if op == "propose" else saved


def arguments(sub, handler):
    commands = sub.add_parser("frontier", help="compare and review numeric research results").add_subparsers(
        dest="op", required=True)
    for op in ("propose","priority","list","show","history","compare","submit","review","intent","withdraw","limitation"):
        p = commands.add_parser(op)
        p.set_defaults(fn=handler)
        p.add_argument("--actor", default=os.getenv("OVERMIND_ACTOR","default"))
        if op not in ("propose","list"):
            p.add_argument("key")
        if op == "propose":
            p.add_argument("--title", required=True)
            p.add_argument("--priority", choices=PRIORITIES, default="normal")
            p.add_argument("--scope", required=True, help="comparison conditions, dataset, units and assumptions")
            g = p.add_mutually_exclusive_group(required=True)
            g.add_argument("--objective", choices=("minimize","maximize"))
            g.add_argument("--metrics", type=json.loads, help='e.g. {"time":"minimize","accuracy":"maximize"}')
            p.add_argument("--target")
        if op == "priority":
            p.add_argument("priority", choices=PRIORITIES)
        if op == "show":
            p.add_argument("--at", type=int, help="graph sequence number")
        if op in ("compare","submit","intent"):
            p.add_argument("--value", required=True, help="decimal or JSON object keyed by metric")
        if op in ("compare","submit"):
            p.add_argument("--tier", choices=TIERS if op=="compare" else TIERS[1:])
        if op in ("submit","intent","withdraw","limitation"):
            p.add_argument("--experiment", required=True)
        if op in ("submit","limitation"):
            p.add_argument("--evidence", help="artifact SHA-256 or graph ID, defaults to experiment description")
        if op in ("review","intent","limitation"):
            p.add_argument("--reason", required=True)
        if op == "review":
            p.add_argument("--submission", type=int, required=True)
            p.add_argument("--decision", choices=("verified","rejected"), required=True)


def request(args):
    data = {k:v for k,v in vars(args).items() if k not in ("cmd","fn","config","verbose") and v is not None}
    for k in ("value","target"):
        if k in data and data[k].lstrip().startswith("{"):
            data[k] = json.loads(data[k], parse_float=str)
    return dict(action="frontier", **data)

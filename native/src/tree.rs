// The goal tree of a run and its search policy. A goal is settled by a direct
// result, a refutation or any one of its strategies. A strategy needs all of its
// subgoals plus a refereed "glue" argument. Identical subgoals are shared, so
// the structure is an acyclic graph. Tasks go where the estimated remaining
// work (the proof number) is smallest.
use super::*;
use std::collections::{HashMap, HashSet};

const INF: i64 = 1_000_000_000;

/// Per-run search limits as (name, default, minimum, maximum).
const LIMITS: [(&str, i64, i64, i64); 10] = [
    ("max_depth", 3, 0, 10),
    ("max_direct_attempts", 3, 1, 100),
    ("max_expansions", 2, 0, 20),
    ("max_explore_rounds", 2, 0, 20),
    ("max_explorations", 4, 1, 16),
    ("max_strategies", 4, 1, 16),
    ("planners", 1, 1, 8),
    ("verifiers", 1, 1, 8),
    ("max_reformulations", 3, 0, 100),
    ("exec_seconds", 60, 1, 120),
];

pub fn limits(b: &V) -> V {
    let mut out = json!({
        "plan_first":b["plan_first"] == true,
        "reviewed_ok":b["reviewed_ok"] == true,
        "critic":b["critic"] != false,
        "max_jobs":b["max_jobs"].as_i64().unwrap_or(100).clamp(0, 100_000),
        "max_minutes":b["max_minutes"].as_i64().unwrap_or(60).clamp(0, 100_000),
    });
    for (key, default, min, max) in LIMITS {
        out[key] = json!(b[key].as_i64().unwrap_or(default).clamp(min, max));
    }
    out
}
/// Runs created before limits were recorded use the defaults.
pub fn limit(r: &V, key: &str) -> i64 {
    r["limits"][key].as_i64().unwrap_or_else(|| {
        LIMITS
            .iter()
            .find(|l| l.0 == key)
            .map_or(0, |l| l.1)
    })
}
pub fn norm(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}
pub fn formal(g: &V) -> Option<&str> {
    g["formal"].as_str().filter(|s| !s.trim().is_empty())
}
/// Goals of a proof-of-concept run are experiments or developments. Others have
/// no kind.
pub fn kind(g: &V) -> &str {
    g["kind"].as_str().unwrap_or_default()
}
/// The task that attempts a goal directly.
fn attempt(g: &V) -> &'static str {
    match kind(g) {
        "experiment" => "experiment",
        "development" => "build",
        _ => "prove",
    }
}
fn judgement(g: &V) -> &'static str {
    if kind(g) == "experiment" { "assess" } else { "verify" }
}
/// Whether the results this goal builds on are in.
fn ready(r: &V, g: &V) -> bool {
    strings(&g["needs"]).all(|id| find(r, "goals", id)["status"] == "proved")
}
pub fn list(v: &V) -> &[V] {
    v.as_array().map_or(&[], Vec::as_slice)
}
fn strings(v: &V) -> impl Iterator<Item = &str> {
    list(v).iter().filter_map(V::as_str)
}
pub fn push(v: &mut V, key: &str, item: V) {
    if !v[key].is_array() {
        v[key] = json!([])
    }
    v[key].as_array_mut().unwrap().push(item)
}
pub fn index(r: &V, group: &str, id: &str) -> Option<usize> {
    list(&r[group]).iter().position(|x| x["id"] == id)
}
pub fn find<'a>(r: &'a V, group: &str, id: &str) -> &'a V {
    index(r, group, id).map_or(&V::Null, |i| &r[group][i])
}
fn count(g: &V, key: &str) -> i64 {
    g[key].as_i64().unwrap_or(0)
}
fn open_strategies<'a>(r: &'a V, g: &'a V) -> impl Iterator<Item = &'a V> {
    list(&r["strategies"])
        .iter()
        .filter(|s| s["goal"] == g["id"] && s["status"] == "open")
}
/// A failure waits for a critic. This keeps a refuted subgoal's strategy, or one
/// with rejected glue, open until the critic has answered.
pub fn critiquing(x: &V) -> bool {
    x["critique"].is_object() && !matches!(x["status"].as_str(), Some("proved" | "dead"))
}
/// What a critic may decide about a failed goal, or about a strategy whose glue
/// was rejected. `parent` is the strategy to revise.
pub fn remedies(r: &V, failed: &V, parent: &V) -> Vec<&'static str> {
    let mut out = vec![];
    if failed["glue"].is_null() && failed["status"] == "open" {
        out.push("retry")
    }
    if parent["status"] == "open" && count(parent, "revision") < limit(r, "max_reformulations") {
        out.push("reformulate")
    }
    // The run's own question is never dropped or reworded.
    if failed["id"] != "g1" {
        out.push("drop")
    }
    out
}
/// Asks for a critique unless dropping would be the only possible answer.
pub fn request_critique(r: &mut V, group: &str, i: usize, by: &str, failure: &str) {
    if r["limits"]["critic"] == false {
        return;
    }
    let failed = &r[group][i];
    let parent = if group == "strategies" {
        failed.clone()
    } else {
        list(&r["strategies"])
            .iter()
            .find(|s| s["status"] == "open" && list(&s["subgoals"]).contains(&failed["id"]))
            .cloned()
            .unwrap_or_default()
    };
    if remedies(r, failed, &parent).iter().all(|d| *d == "drop") {
        return;
    }
    let n = count(failed, "critiques") + 1;
    let x = &mut r[group][i];
    x["critiques"] = json!(n);
    x["critique"] = json!({"n":n,"by":by,"failure":failure,"strategy":parent["id"]});
}
/// Replaces a strategy with a critic's revision. Parts with unchanged statements
/// keep their progress. The run is unchanged on error.
pub fn reformulate(r: &mut V, id: &str, spec: &V, author: &str) -> Result<String> {
    let mut next = r.clone();
    let i = index(r, "strategies", id).context("unknown strategy")?;
    let old = r["strategies"][i].clone();
    let goal = old["goal"].as_str().context("strategy without a goal")?;
    let mut spec = spec.clone();
    spec["confidence"] = old["confidence"].clone();
    let new = add_strategy(&mut next, goal, &spec, author)?;
    let n = index(&next, "strategies", &new).unwrap();
    let s = &next["strategies"][n];
    ensure!(
        s["subgoals"] != old["subgoals"]
            || norm(s["glue"].as_str().unwrap_or_default())
                != norm(old["glue"].as_str().unwrap_or_default()),
        "the revision changes nothing"
    );
    for c in strings(&s["subgoals"]) {
        ensure!(
            !matches!(find(&next, "goals", c)["status"].as_str(), Some("dead" | "refuted")),
            "the revision still needs a refuted or abandoned subgoal"
        );
    }
    next["strategies"][n]["revision"] = json!(count(&old, "revision") + 1);
    next["strategies"][n]["turns"] = old["turns"].clone();
    let s = &mut next["strategies"][i];
    s["status"] = json!("dead");
    s["critique"] = V::Null;
    s["why_dead"] = json!(format!("reformulated as {new}"));
    *r = next;
    Ok(new)
}
/// Counts one finished task for its node and everything above it, for turn-taking.
pub fn took_turn(r: &mut V, goal: &str, strategy: Option<&str>) {
    let above = ancestors(r, goal);
    let bump = |x: &mut V, key: &str| x[key] = json!(count(x, key) + 1);
    for g in r["goals"].as_array_mut().unwrap() {
        if above.contains(g["id"].as_str().unwrap_or_default()) {
            bump(g, "turns");
            if g["id"] == goal && strategy.is_none() {
                bump(g, "own_turns")
            }
        }
    }
    for s in r["strategies"].as_array_mut().unwrap() {
        if s["id"].as_str() == strategy || strings(&s["subgoals"]).any(|c| above.contains(c)) {
            bump(s, "turns")
        }
    }
}
/// Keeps a persistent goal's open strategies within the limit by setting aside the
/// ones that have had the most work. Their parts can be reused by later plans.
pub fn retire(r: &mut V, id: &str) -> Vec<String> {
    let mut log = vec![];
    loop {
        let g = find(r, "goals", id);
        let open: Vec<_> = open_strategies(r, g).collect();
        if g["persistent"] != true || open.len() as i64 <= limit(r, "max_strategies") {
            return log;
        }
        let worst = open.iter().rev().max_by_key(|s| count(s, "turns")).unwrap();
        let sid = worst["id"].as_str().unwrap_or_default().to_owned();
        let note = json!({"kind":"failed_strategy","model":worst["author"],
            "text":format!("{} was set aside unfinished", worst["title"].as_str().unwrap_or_default())});
        let (n, i) = (index(r, "strategies", &sid).unwrap(), index(r, "goals", id).unwrap());
        r["strategies"][n]["status"] = json!("dead");
        r["strategies"][n]["why_dead"] = json!("set aside to make room for other approaches");
        push(&mut r["goals"][i], "notes", note);
        log.push(format!("strategy {sid} set aside"));
    }
}
pub fn open_count(r: &V, g: &V) -> i64 {
    open_strategies(r, g).count() as i64
}
pub fn exploring(g: &V) -> bool {
    list(&g["explorations"])
        .iter()
        .any(|x| x["status"] == "pending")
}

pub fn goal(id: String, v: &V, depth: i64) -> Result<V> {
    let text = v["statement"].as_str().context("statement required")?;
    ensure!(
        !text.trim().is_empty() && depth <= 10,
        "empty goal or depth exceeded"
    );
    Ok(json!({
        "id":id,"statement":text,"difficulty":v["difficulty"].as_i64().unwrap_or(4).clamp(1, 10),
        "context":v["context"],"formal":v["formal"],"depth":depth,"notes":[],"assumptions":[],"strategies":[],
        "status":"open","direct_attempts":0,"expansions":0,"explore_rounds":0,"explorations":[],"proposals":[],
        "direct_ok":false,"repairable":false,"candidate":null,"last_proof":null,"models":v["models"],
        "persistent":v["persistent"] == true,"kind":v["kind"],"checks":v["checks"],"needs":[]
    }))
}

fn ancestors(r: &V, id: &str) -> HashSet<String> {
    let mut seen = HashSet::from([id.to_owned()]);
    let mut stack = vec![id.to_owned()];
    while let Some(id) = stack.pop() {
        for s in list(&r["strategies"]) {
            if strings(&s["subgoals"]).any(|c| c == id)
                && let Some(parent) = s["goal"].as_str()
                && seen.insert(parent.to_owned())
            {
                stack.push(parent.to_owned())
            }
        }
    }
    seen
}
/// Parts with the same words but another kind or test are different goals.
fn identity(g: &V) -> String {
    let statement = g["statement"].as_str().unwrap_or_default();
    if kind(g).is_empty() {
        statement.to_owned()
    } else {
        json!([norm(statement), kind(g), g["checks"]]).to_string()
    }
}
/// Fills in what a proof-of-concept part needs: its kind, its test, and every
/// earlier experiment as something a development builds on.
fn poc_parts(parent: &V, subgoals: &[V]) -> Result<Vec<V>> {
    let mut out = subgoals.to_vec();
    for n in 0..out.len() {
        if kind(parent) == "experiment" {
            out[n]["kind"] = json!("experiment");
        }
        let at = n + 1;
        match kind(&out[n]) {
            "experiment" => out[n]["checks"] = V::Null,
            "development" => {
                let check = out[n]["check"].as_str().unwrap_or_default();
                ensure!(!check.trim().is_empty(), "development {at} needs a check");
                out[n]["checks"] = json!({"check.py":check});
                let mut uses = list(&out[n]["uses"]).to_vec();
                for (i, earlier) in out[..n].iter().enumerate() {
                    if kind(earlier) == "experiment" && !uses.contains(&json!(i + 1)) {
                        uses.push(json!(i + 1))
                    }
                }
                out[n]["uses"] = json!(uses);
            }
            _ => bail!("part {at} must have the kind experiment or development"),
        }
    }
    Ok(out)
}
fn key(statement: &str, assumptions: &[String]) -> (String, Vec<String>) {
    let mut rest: Vec<_> = assumptions.iter().map(|s| norm(s)).collect();
    rest.sort();
    (norm(statement), rest)
}

/// Attaches a decomposition. `uses` holds 1-based positions of earlier subgoals.
/// The run is unchanged on error.
pub fn add_strategy(r: &mut V, goal_id: &str, spec: &V, author: &str) -> Result<String> {
    let mut next = r.clone();
    let i = index(r, "goals", goal_id).context("unknown goal")?;
    let parent = r["goals"][i].clone();
    let text = |key: &str| spec[key].as_str().map(str::trim).filter(|s| !s.is_empty());
    let title = text("title").context("a strategy needs a title")?;
    let glue = text("glue").context("a strategy needs a glue argument")?;
    let parts;
    let subgoals = if kind(&parent).is_empty() {
        list(&spec["subgoals"])
    } else {
        parts = poc_parts(&parent, list(&spec["subgoals"]))?;
        &parts
    };
    ensure!(
        (1..=16).contains(&subgoals.len()),
        "a strategy needs 1 to 16 subgoals"
    );
    let above = ancestors(r, goal_id);
    let inherited: Vec<String> = strings(&parent["assumptions"]).map(str::to_owned).collect();
    let mut ids: Vec<String> = vec![];
    let mut places: Vec<String> = vec![]; // goal of each part, by position
    for (n, sub) in subgoals.iter().enumerate() {
        let mut assumptions = inherited.clone();
        for used in list(&sub["uses"]) {
            let used = used.as_u64().unwrap_or(0) as usize;
            ensure!(
                (1..=n).contains(&used),
                "subgoal {} may only use earlier subgoals",
                n + 1
            );
            let used = subgoals[used - 1]["statement"].as_str().unwrap_or_default();
            assumptions.push(used.to_owned());
        }
        ensure!(sub["statement"].is_string(), "statement required");
        let wanted = key(&identity(sub), &assumptions);
        let known = list(&next["goals"]).iter().find(|g| {
            let own: Vec<String> = strings(&g["assumptions"]).map(str::to_owned).collect();
            // The parent may carry a Lean statement of the same words.
            (formal(g).is_none() || above.contains(g["id"].as_str().unwrap_or_default()))
                && key(&identity(g), &own) == wanted
        });
        let id = if let Some(g) = known {
            let id = g["id"].as_str().unwrap().to_owned();
            ensure!(
                !above.contains(&id),
                "circular: subgoal {} restates the goal or one of its ancestors",
                n + 1
            );
            id
        } else {
            let id = format!("g{}", list(&next["goals"]).len() + 1);
            let depth = count(&parent, "depth") + 1;
            let mut child = goal(id.clone(), sub, depth)?;
            // Lean statements apply to the root only. Subgoals are refereed.
            child["formal"] = V::Null;
            child["models"] = parent["models"].clone();
            child["persistent"] = json!(parent["persistent"] == true);
            let mut needs = list(&parent["needs"]).to_vec();
            for used in list(&sub["uses"]) {
                let used = json!(places[used.as_u64().unwrap_or(1) as usize - 1]);
                if !kind(&parent).is_empty() && !needs.contains(&used) {
                    needs.push(used)
                }
            }
            child["needs"] = json!(needs);
            child["assumptions"] = json!(assumptions);
            child["context"] = json!(
                [&parent["context"], &sub["context"]]
                    .iter()
                    .filter_map(|c| c.as_str())
                    .filter(|c| !c.trim().is_empty())
                    .collect::<Vec<_>>()
                    .join("\n\n")
            );
            push(&mut next, "goals", child);
            id
        };
        places.push(id.clone());
        if !ids.contains(&id) {
            ids.push(id)
        }
    }
    let id = format!("s{}", list(&next["strategies"]).len() + 1);
    let confidence = spec["confidence"].as_f64().unwrap_or(0.5).clamp(0.0, 1.0);
    // Newcomers start level with the least worked alternative, not at zero.
    let turns = open_strategies(r, &parent)
        .map(|s| count(s, "turns"))
        .chain([count(&parent, "own_turns")])
        .min();
    push(
        &mut next,
        "strategies",
        json!({"id":id,"goal":goal_id,"title":title,"outline":spec["outline"],"subgoals":ids,"glue":glue,"author":author,
            "confidence":confidence,"status":"open","glue_status":"pending","reviews":[],"referees":[],"why_dead":null,
            "revision":0,"critiques":0,"critique":null,"turns":turns}),
    );
    push(&mut next["goals"][i], "strategies", json!(id));
    *r = next;
    Ok(id)
}

/// Gives a goal a fresh budget and revives whatever died only because of it.
pub fn reopen(r: &mut V, id: &str) -> Result<()> {
    let i = index(r, "goals", id).context("unknown goal")?;
    let g = &mut r["goals"][i];
    ensure!(
        !matches!(g["status"].as_str(), Some("proved" | "refuted")),
        "goal already settled"
    );
    g["status"] = json!("open");
    for key in ["direct_attempts", "expansions", "explore_rounds"] {
        g[key] = json!(0)
    }
    g["repairable"] = json!(g["last_proof"].is_string());
    let mut stack = vec![id.to_owned()];
    while let Some(id) = stack.pop() {
        for n in 0..list(&r["strategies"]).len() {
            let s = &r["strategies"][n];
            if s["status"] != "dead"
                || s["glue_status"] == "rejected"
                || !strings(&s["subgoals"]).any(|c| c == id)
                || strings(&s["subgoals"]).any(|c| {
                    matches!(
                        find(r, "goals", c)["status"].as_str(),
                        Some("dead" | "refuted")
                    )
                })
            {
                continue;
            }
            let parent = s["goal"].as_str().unwrap_or_default().to_owned();
            r["strategies"][n]["status"] = json!("open");
            r["strategies"][n]["why_dead"] = V::Null;
            if let Some(p) = index(r, "goals", &parent)
                && r["goals"][p]["status"] == "dead"
            {
                r["goals"][p]["status"] = json!("open");
                stack.push(parent)
            }
        }
    }
    Ok(())
}

/// A persistent goal never runs out of attempts. Costs still rise with each one, so
/// direct attempts and planning rounds keep alternating.
fn within(r: &V, g: &V, used: &str, max: &str) -> bool {
    g["persistent"] == true || count(g, used) < limit(r, max)
}
/// Keeps every hint and the most recent other notes, so that long runs do not grow
/// without bound.
pub fn recent_notes(notes: &[V], keep: usize) -> Vec<V> {
    let others = notes.iter().filter(|n| n["kind"] != "hint").count();
    let mut skip = others.saturating_sub(keep);
    notes
        .iter()
        .filter(|n| {
            if n["kind"] == "hint" || skip == 0 {
                return true;
            }
            skip -= 1;
            false
        })
        .cloned()
        .collect()
}
pub fn can_direct(r: &V, g: &V) -> bool {
    within(r, g, "direct_attempts", "max_direct_attempts")
        // Once the planner has split a goal, no blind attempt at the whole of it
        // competes with the split. It returns if every strategy dies.
        && !(r["limits"]["plan_first"] == true
            && g["persistent"] != true
            && g["direct_ok"] != true
            && g["repairable"] != true
            && open_strategies(r, g).next().is_some())
}
pub fn can_expand(r: &V, g: &V) -> bool {
    // A Lean statement is settled by the kernel, unless the run also accepts
    // refereed strategies.
    (formal(g).is_none() || r["limits"]["reviewed_ok"] == true)
        // An experiment is run first. Its assessor may then split it.
        && kind(g) != "experiment"
        && count(g, "depth") < limit(r, "max_depth")
        && within(r, g, "expansions", "max_expansions")
        && !exploring(g)
        // A persistent goal keeps planning next to its open strategies.
        && (g["persistent"] == true || open_strategies(r, g).next().is_none())
}
pub fn can_explore(r: &V, g: &V) -> bool {
    within(r, g, "explore_rounds", "max_explore_rounds")
}
fn direct_cost(g: &V) -> i64 {
    let tried = count(g, "direct_attempts");
    if g["repairable"] == true || (g["direct_ok"] == true && tried == 0) {
        return 1;
    }
    count(g, "difficulty").max(1) * (1 + tried)
}
fn expand_cost(r: &V, g: &V) -> i64 {
    let difficulty = count(g, "difficulty").max(1);
    // Only persistent goals explore past the limit. Those rounds count, or a planner
    // that always explores would keep direct attempts from ever running again.
    let extra = count(g, "explore_rounds") - limit(r, "max_explore_rounds");
    let rounds = count(g, "expansions") + extra.max(0);
    if r["limits"]["plan_first"] == true
        && rounds == 0
        && g["direct_ok"] != true
        && (count(g, "depth") == 0 || (difficulty >= 4 && kind(g).is_empty()))
    {
        return (difficulty - 1).max(1);
    }
    difficulty + 2 + 4 * rounds
}

/// Propagates settled goals and strategies until nothing changes. Returns a
/// message for each change.
pub fn settle(r: &mut V) -> Vec<String> {
    let mut log = vec![];
    loop {
        let before = log.len();
        for i in 0..list(&r["strategies"]).len() {
            let s = &r["strategies"][i];
            if s["status"] != "open" || critiquing(s) {
                continue;
            }
            let subs: Vec<_> = strings(&s["subgoals"])
                .map(|c| find(r, "goals", c))
                .collect();
            let bad = subs
                .iter()
                .find(|g| {
                    matches!(g["status"].as_str(), Some("dead" | "refuted")) && !critiquing(g)
                });
            let why = if s["glue_status"] == "rejected" {
                Some("glue argument rejected".to_owned())
            } else {
                bad.map(|g| {
                    let how = if g["status"] == "refuted" {
                        "refuted"
                    } else {
                        "abandoned"
                    };
                    format!(
                        "subgoal was {how}: {}",
                        g["statement"].as_str().unwrap_or_default()
                    )
                })
            };
            let done = s["glue_status"] == "ok" && subs.iter().all(|g| g["status"] == "proved");
            let id = s["id"].as_str().unwrap_or_default().to_owned();
            if let Some(why) = why {
                let s = &mut r["strategies"][i];
                s["status"] = json!("dead");
                if !s["why_dead"].is_string() {
                    s["why_dead"] = json!(why)
                }
                let note = json!({"kind":"failed_strategy","model":s["author"],"text":format!(
                    "{} {}", s["title"].as_str().unwrap_or_default(), s["why_dead"].as_str().unwrap_or_default())});
                let owner = s["goal"].as_str().unwrap_or_default().to_owned();
                if let Some(g) = index(r, "goals", &owner) {
                    push(&mut r["goals"][g], "notes", note)
                }
                log.push(format!("strategy {id} abandoned: {why}"));
            } else if done {
                r["strategies"][i]["status"] = json!("proved");
                log.push(format!("strategy {id} complete"));
            }
        }
        for i in 0..list(&r["goals"]).len() {
            let g = &r["goals"][i];
            if g["status"] != "open" {
                continue;
            }
            let id = g["id"].as_str().unwrap_or_default().to_owned();
            let won = list(&r["strategies"])
                .iter()
                .find(|s| s["goal"] == g["id"] && s["status"] == "proved" && s["assembled"] != true)
                .map(|s| s["id"].clone());
            if let Some(won) = won.as_ref().filter(|_| kind(g) == "development") {
                // Finished parts are not yet a working whole. It has to be put
                // together and pass its own checks.
                let n = index(r, "strategies", won.as_str().unwrap_or_default()).unwrap();
                r["strategies"][n]["assembled"] = json!(true);
                let g = &mut r["goals"][i];
                g["direct_ok"] = json!(true);
                g["direct_attempts"] = json!(0);
                log.push(format!("{id} has all parts and can be assembled"));
                continue;
            } else if let Some(won) = won {
                let g = &mut r["goals"][i];
                g["status"] = json!("proved");
                g["trust"] = json!(if kind(g).is_empty() { "reviewed" } else { "tested" });
                g["candidate"] = V::Null;
                g["proof"] = json!({"via":"strategy","strategy":won});
                log.push(format!("{id} settled by its strategy"));
                continue;
            }
            let g = &r["goals"][i];
            if g["candidate"].is_null()
                && !exploring(g)
                && !critiquing(g)
                && !can_direct(r, g)
                && !can_expand(r, g)
                && open_strategies(r, g).next().is_none()
            {
                r["goals"][i]["status"] = json!("dead");
                log.push(format!("{id} ran out of attempts"));
            }
        }
        if log.len() == before {
            return log;
        }
    }
}

/// Estimated remaining work per goal and strategy.
pub fn numbers(r: &V) -> HashMap<String, i64> {
    fn visit(r: &V, id: &str, memo: &mut HashMap<String, i64>) -> i64 {
        if let Some(n) = memo.get(id) {
            return *n;
        }
        memo.insert(id.to_owned(), INF); // guards against cycles
        let g = find(r, "goals", id);
        let value = match g["status"].as_str() {
            Some("proved") => 0,
            Some("refuted") if critiquing(g) => 1,
            Some("open") => {
                let mut best = INF;
                for s in open_strategies(r, g) {
                    let glue = i64::from(s["glue_status"] == "pending");
                    let total = strings(&s["subgoals"])
                        .map(|c| visit(r, c, memo))
                        .fold(glue, |a, b| (a + b).min(INF));
                    memo.insert(s["id"].as_str().unwrap_or_default().to_owned(), total);
                    best = best.min(total);
                }
                if g["candidate"].is_object() || exploring(g) || critiquing(g) {
                    best = best.min(1)
                } else if can_direct(r, g) {
                    best = best.min(direct_cost(g))
                }
                if can_expand(r, g) {
                    best = best.min(expand_cost(r, g))
                }
                best
            }
            _ => INF,
        };
        memo.insert(id.to_owned(), value);
        value
    }
    let mut memo = HashMap::new();
    visit(r, "g1", &mut memo);
    memo
}

#[derive(Debug, PartialEq)]
pub struct Next {
    pub kind: &'static str,
    pub goal: String,
    pub strategy: Option<String>,
}

/// Up to `k` nodes to work on, most promising first.
pub fn select(r: &V, pn: &HashMap<String, i64>, k: usize) -> Vec<Next> {
    struct Walk<'a> {
        r: &'a V,
        pn: &'a HashMap<String, i64>,
        k: usize,
        seen: HashSet<String>,
        out: Vec<Next>,
    }
    impl Walk<'_> {
        fn number(&self, id: &str) -> i64 {
            self.pn.get(id).copied().unwrap_or(INF)
        }
        fn goal(&mut self, id: &str) {
            let r = self.r;
            let g = find(r, "goals", id);
            if self.out.len() >= self.k || !self.seen.insert(id.into()) {
                return;
            }
            if g["status"] == "refuted" && critiquing(g) {
                self.out.push(Next {
                    kind: "critique",
                    goal: id.into(),
                    strategy: None,
                });
            }
            if g["status"] != "open" {
                return;
            }
            // Persistent goals take turns, so that no option can starve the others.
            let turns = g["persistent"] == true;
            // (estimate, order, confidence, task or strategy)
            let mut options: Vec<(i64, u8, f64, &str)> = open_strategies(r, g)
                .map(|s| {
                    let id = s["id"].as_str().unwrap_or_default();
                    (
                        if turns { count(s, "turns") } else { self.number(id) },
                        2,
                        s["confidence"].as_f64().unwrap_or(0.5),
                        id,
                    )
                })
                .collect();
            if critiquing(g) {
                options.push((-1, 0, 1.0, "critique"))
            } else if g["candidate"].is_object() {
                options.push((-1, 0, 1.0, judgement(g)))
            } else if exploring(g) {
                options.push((0, 0, 1.0, "explore"))
            } else {
                let direct = can_direct(r, g).then(|| (direct_cost(g), 0, 1.0, attempt(g)));
                let plan = can_expand(r, g).then(|| (expand_cost(r, g), 1, 1.0, "plan"));
                // One task per goal at a time.
                let mut own = direct.into_iter().chain(plan).min_by_key(|o| (o.0, o.1));
                if let Some(own) = &mut own
                    && turns
                {
                    own.0 = count(g, "own_turns")
                }
                options.extend(own);
            }
            options.sort_by(|a, b| (a.0, a.1).cmp(&(b.0, b.1)).then(b.2.total_cmp(&a.2)));
            for (_, order, _, what) in options {
                if self.out.len() >= self.k {
                    return;
                }
                if order == 2 {
                    self.strategy(what)
                } else {
                    let kind = [
                        "critique",
                        "verify",
                        "assess",
                        "explore",
                        "prove",
                        "experiment",
                        "build",
                        "plan",
                    ]
                        .into_iter()
                        .find(|k| *k == what)
                        .unwrap();
                    self.out.push(Next {
                        kind,
                        goal: id.into(),
                        strategy: None,
                    })
                }
            }
        }
        fn strategy(&mut self, id: &str) {
            let r = self.r;
            if !self.seen.insert(id.into()) {
                return;
            }
            let s = find(r, "strategies", id);
            if critiquing(s) {
                self.out.push(Next {
                    kind: "critique",
                    goal: s["goal"].as_str().unwrap_or_default().into(),
                    strategy: Some(id.into()),
                });
                return;
            }
            // Check a decomposition before investing in its parts.
            if s["glue_status"] == "pending" {
                self.out.push(Next {
                    kind: "glue",
                    goal: s["goal"].as_str().unwrap_or_default().into(),
                    strategy: Some(id.into()),
                });
                return;
            }
            // Hardest subgoal first, since one failure ends the strategy.
            let mut subs: Vec<_> = strings(&s["subgoals"])
                .filter(|c| ready(r, find(r, "goals", c)))
                .collect();
            subs.sort_by_key(|c| {
                let g = find(r, "goals", c);
                if g["persistent"] == true {
                    count(g, "turns")
                } else {
                    -self.number(c)
                }
            });
            for c in subs {
                self.goal(c)
            }
        }
    }
    let mut walk = Walk {
        r,
        pn,
        k,
        seen: HashSet::new(),
        out: vec![],
    };
    walk.goal("g1");
    walk.out
}

/// The accepted argument for one settled goal, with the parts it was split into.
pub fn writeup(r: &V, id: &str) -> String {
    fn write(r: &V, id: &str, depth: usize, labels: &mut Vec<String>, out: &mut String) {
        let g = find(r, "goals", id);
        let text = |v: &V| v.as_str().unwrap_or_default().trim().to_owned();
        let proof = &g["proof"];
        let s = find(
            r,
            "strategies",
            proof["strategy"].as_str().unwrap_or_default(),
        );
        for c in strings(&s["subgoals"]) {
            if !labels.iter().any(|x| x == c) {
                labels.push(c.into());
                write(r, c, depth + 1, labels, out)
            }
        }
        let name = |id: &str| labels.iter().position(|x| x == id).unwrap_or(0);
        let marks = "#".repeat((depth + 1).min(6));
        if depth == 1 {
            *out += &format!("{marks} Result\n\n")
        } else {
            *out += &format!("{marks} Part {}\n\n{}\n\n", name(id), text(&g["statement"]));
            let given: Vec<_> = strings(&g["assumptions"]).collect();
            if !given.is_empty() {
                *out += &format!("*Assuming:* {}\n\n", given.join("; "))
            }
        }
        if s.is_object() {
            let parts: Vec<_> = strings(&s["subgoals"])
                .map(|c| format!("Part {}", name(c)))
                .collect();
            *out += &format!(
                "*From {}* (strategy \"{}\" by {}; reviewed).\n\n{}\n\n",
                parts.join(", "),
                text(&s["title"]),
                text(&s["author"]),
                text(&s["glue"])
            );
            return;
        }
        let by: Vec<_> = strings(&proof["referees"]).collect();
        let reused = if proof["library"].is_string() {
            "; taken from the library"
        } else {
            ""
        };
        *out += &format!(
            "*By {}; checked by {}{reused}.*\n\n",
            text(&proof["author"]),
            by.join(", ")
        );
        if proof["lean"].is_string() {
            *out += &format!("```lean\n{}\n```\n\n", text(&proof["lean"]))
        } else {
            *out += &format!("{}\n\n", text(&proof["text"]))
        }
    }
    let mut out = String::new();
    write(r, id, 1, &mut vec![id.to_owned()], &mut out);
    out
}

fn poc_report(r: &V) -> String {
    let g = find(r, "goals", "g1");
    let text = |v: &V| v.as_str().unwrap_or_default().trim().to_owned();
    let mut out = format!("# {}\n\n", text(&g["statement"]));
    for c in strings(&r["constraints"]) {
        out += &format!("- Constraint: {c}\n")
    }
    let proof = &g["proof"];
    if g["status"] == "proved" {
        let by: Vec<_> = strings(&proof["referees"]).collect();
        out += &format!(
            "\n**Completed.** Built by {}. The service ran the goal's checks against these files and they passed. Accepted by {}.\n\n## Proof of concept\n\n{}\n",
            text(&proof["author"]), by.join(", "), text(&proof["text"])
        );
    } else {
        out += &format!("\n**Not completed ({}).**\n", text(&r["status"]));
        if g["last_proof"].is_string() {
            out += &format!("\n## Last build\n\n{}\n", text(&g["last_proof"]))
        }
    }
    for (title, what) in [("Experiments", "experiment"), ("Developed parts", "development")] {
        out += &format!("\n## {title}\n");
        for g in list(&r["goals"]).iter().filter(|g| kind(g) == what && g["id"] != "g1") {
            let state = match (g["status"].as_str(), what) {
                (Some("proved"), "experiment") => "succeeded",
                (Some("refuted"), _) => "failed",
                (Some("proved"), _) => "passed its check",
                (Some("dead"), _) => "abandoned",
                _ => "open",
            };
            out += &format!("\n### {}: {state}\n\n{}\n", text(&g["id"]), text(&g["statement"]));
            for t in list(&g["trials"]) {
                out += &format!(
                    "\n- {} measured {} and {} decided {}: {}\n",
                    text(&t["by"]), text(&t["outcome"]), text(&t["assessor"]), text(&t["decision"]), text(&t["analysis"])
                )
            }
            let done = if g["proof"].is_object() { &g["proof"] } else { &g["refutation"] };
            if done["via"] == "strategy" {
                let s = find(r, "strategies", done["strategy"].as_str().unwrap_or_default());
                let parts: Vec<_> = strings(&s["subgoals"]).collect();
                out += &format!("\nSettled by its child experiments {}.\n", parts.join(", "))
            } else if done["text"].is_string() {
                out += &format!("\n{}\n", text(&done["text"]))
            }
        }
    }
    out
}

pub fn report(r: &V) -> String {
    if r["requirement"] == "poc" {
        return poc_report(r);
    }
    let g = find(r, "goals", "g1");
    let text = |v: &V| v.as_str().unwrap_or_default().trim().to_owned();
    let mut out = format!("# {}\n\n", text(&g["statement"]));
    if !text(&g["context"]).is_empty() {
        out += &format!("{}\n\n", text(&g["context"]))
    }
    match g["status"].as_str() {
        Some("proved") => {
            out += match (g["trust"].as_str(), r["requirement"].as_str()) {
                (Some("formal"), _) => "**Settled. Checked by the Lean kernel.**\n\n",
                (_, Some("empirical")) => {
                    "**Accepted by model reviewers within the documented scope.**\n\n"
                }
                _ => {
                    "**Settled. Accepted by independent model referees.** Steps not marked as Lean rest on model review.\n\n"
                }
            };
            out += &writeup(r, "g1");
        }
        Some("refuted") => {
            let by: Vec<_> = strings(&g["refutation"]["referees"]).collect();
            out += &format!(
                "**Refuted.** Counterexample by {}, confirmed by {}.\n\n{}\n",
                text(&g["refutation"]["author"]),
                by.join(", "),
                text(&g["refutation"]["text"])
            );
        }
        _ => {
            out += &format!("**Not settled ({}).**\n\n", text(&r["status"]));
            for g in list(&r["goals"]) {
                out += &format!(
                    "- {} [{}] {}\n",
                    text(&g["id"]),
                    text(&g["status"]),
                    norm(&text(&g["statement"]))
                );
            }
            for g in list(&r["goals"]) {
                if g["status"] == "proved" && g["proof"]["text"].is_string() {
                    out += &format!(
                        "\n## Settled part {}\n\n{}\n",
                        text(&g["id"]),
                        text(&g["proof"]["text"])
                    )
                } else if g["candidate"]["text"].is_string() {
                    out += &format!(
                        "\n## Unreviewed candidate for {}\n\n{}\n",
                        text(&g["id"]),
                        text(&g["candidate"]["text"])
                    )
                }
                for n in list(&g["notes"]) {
                    if matches!(n["kind"].as_str(), Some("insight" | "finding")) {
                        out += &format!(
                            "\n## Unreviewed {} on {}\n\n{}\n",
                            text(&n["kind"]),
                            text(&g["id"]),
                            text(&n["text"])
                        )
                    }
                }
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(options: V) -> V {
        let g = goal("g1".into(), &json!({"statement":"Goal","difficulty":6}), 0).unwrap();
        json!({"limits":limits(&options),"goals":[g],"strategies":[],"status":"running","requirement":"exact"})
    }
    fn next(r: &V, k: usize) -> Vec<(&'static str, String)> {
        select(r, &numbers(r), k)
            .into_iter()
            .map(|n| (n.kind, n.strategy.unwrap_or(n.goal)))
            .collect()
    }
    fn split(r: &mut V, goal: &str, subs: V) -> Result<String> {
        add_strategy(
            r,
            goal,
            &json!({"title":"Split","glue":"Combine","subgoals":subs}),
            "a",
        )
    }

    #[test]
    fn search_order() {
        let mut r = run(json!({}));
        assert_eq!(next(&r, 4), [("prove", "g1".to_owned())]);
        r["goals"][0]["direct_attempts"] = json!(1);
        assert_eq!(next(&r, 4), [("plan", "g1".to_owned())]);
        let mut r = run(json!({"plan_first":true}));
        assert_eq!(next(&r, 4), [("plan", "g1".to_owned())]);
        split(
            &mut r,
            "g1",
            json!([{"statement":"A","difficulty":2},{"statement":"B","difficulty":3,"uses":[1]}]),
        )
        .unwrap();
        assert_eq!(r["goals"][2]["assumptions"], json!(["A"]));
        // Glue first, then the hardest part, and no competing attempt at the whole.
        assert_eq!(next(&r, 4), [("glue", "s1".to_owned())]);
        r["strategies"][0]["glue_status"] = json!("ok");
        assert_eq!(
            next(&r, 4),
            [("prove", "g3".to_owned()), ("prove", "g2".to_owned())]
        );
        assert_eq!(next(&r, 1), [("prove", "g3".to_owned())]);
    }

    #[test]
    fn strategies_share_goals_and_reject_cycles() {
        let mut r = run(json!({}));
        split(&mut r, "g1", json!([{"statement":"A  lemma"}])).unwrap();
        split(&mut r, "g1", json!([{"statement":"A lemma"},{"statement":"C"}])).unwrap();
        assert_eq!(r["strategies"][1]["subgoals"], json!(["g2", "g3"]));
        let before = r.clone();
        for bad in [
            json!([{"statement":"X"},{"statement":" Goal "}]),
            json!([{"statement":"X","uses":[1]}]),
            json!([]),
        ] {
            assert!(split(&mut r, "g2", bad).is_err());
            assert_eq!(r, before);
        }
    }

    #[test]
    fn outcomes_propagate_and_reopen() {
        let mut r = run(json!({"max_direct_attempts":1,"max_expansions":1}));
        split(&mut r, "g1", json!([{"statement":"A"}])).unwrap();
        r["goals"][0]["direct_attempts"] = json!(1);
        r["goals"][0]["expansions"] = json!(1);
        r["strategies"][0]["glue_status"] = json!("ok");
        assert!(settle(&mut r).is_empty());
        r["goals"][1]["status"] = json!("refuted");
        settle(&mut r);
        assert_eq!(r["strategies"][0]["status"], "dead");
        assert_eq!(r["goals"][0]["status"], "dead");
        assert_eq!(r["goals"][0]["notes"][0]["kind"], "failed_strategy");
        assert!(reopen(&mut r, "g2").is_err());
        r["goals"][1]["status"] = json!("dead");
        reopen(&mut r, "g2").unwrap();
        assert_eq!(r["strategies"][0]["status"], "open");
        assert_eq!(r["goals"][0]["status"], "open");
        r["goals"][1]["status"] = json!("proved");
        r["goals"][1]["proof"] = json!({"text":"Because.","author":"a","referees":["b"]});
        settle(&mut r);
        assert_eq!(r["goals"][0]["status"], "proved");
        let text = report(&r);
        assert!(text.contains("Because.") && text.contains("From Part 1") && text.contains("Combine"));
    }

    #[test]
    fn persistent_goals_never_run_out() {
        let mut r = run(json!({}));
        for key in ["direct_attempts", "expansions", "explore_rounds"] {
            r["goals"][0][key] = json!(50);
        }
        let mut limited = r.clone();
        settle(&mut limited);
        assert_eq!(limited["goals"][0]["status"], "dead");
        r["goals"][0]["persistent"] = json!(true);
        assert!(settle(&mut r).is_empty() && can_explore(&r, &r["goals"][0]));
        // Both kinds of work stay in rotation.
        let mut seen = HashSet::new();
        for _ in 0..80 {
            let kind = next(&r, 1)[0].0;
            let key = if kind == "plan" { "explore_rounds" } else { "direct_attempts" };
            r["goals"][0][key] = json!(count(&r["goals"][0], key) + 1);
            seen.insert(kind);
        }
        assert_eq!(seen.len(), 2);
        // A strategy and the goal's own attempts take turns.
        split(&mut r, "g1", json!([{"statement":"A","persistent":true}])).unwrap();
        assert_eq!(r["goals"][1]["persistent"], true);
        r["strategies"][0]["glue_status"] = json!("ok");
        let mut order = vec![];
        for _ in 0..6 {
            let n = select(&r, &numbers(&r), 1).remove(0);
            took_turn(&mut r, &n.goal, n.strategy.as_deref());
            order.push(n.goal);
        }
        assert_eq!(order.iter().filter(|g| *g == "g1").count(), 3, "{order:?}");
    }

    #[test]
    fn turns_are_shared_and_the_most_worked_strategy_retires() {
        let mut r = run(json!({"max_strategies":2}));
        r["goals"][0]["persistent"] = json!(true);
        split(&mut r, "g1", json!([{"statement":"A"},{"statement":"B","difficulty":9}])).unwrap();
        split(&mut r, "g1", json!([{"statement":"C"}])).unwrap();
        for i in 0..2 {
            r["strategies"][i]["glue_status"] = json!("ok");
        }
        let mut seen: HashMap<String, i32> = HashMap::new();
        for _ in 0..24 {
            let n = select(&r, &numbers(&r), 1).remove(0);
            took_turn(&mut r, &n.goal, n.strategy.as_deref());
            *seen.entry(n.goal).or_default() += 1;
        }
        // A third each for the goal and both strategies, and A and B share theirs.
        for (id, n) in [("g1", 8), ("g2", 4), ("g3", 4), ("g4", 8)] {
            assert_eq!(seen[id], n, "{seen:?}");
        }
        r["strategies"][1]["turns"] = json!(99);
        split(&mut r, "g1", json!([{"statement":"D"}])).unwrap();
        assert_eq!(count(&r["strategies"][2], "turns"), 8);
        assert_eq!(retire(&mut r, "g1").len(), 1);
        assert_eq!(r["strategies"][1]["status"], "dead");
    }

    #[test]
    fn critics_revise_up_to_the_limit() {
        let mut r = run(json!({"max_reformulations":1,"plan_first":true}));
        let parts = json!([{"statement":"A"},{"statement":"B"}]);
        split(&mut r, "g1", parts).unwrap();
        r["strategies"][0]["glue_status"] = json!("ok");
        r["goals"][1]["status"] = json!("proved");
        r["goals"][2]["status"] = json!("refuted");
        request_critique(&mut r, "goals", 2, "a", "counterexample");
        settle(&mut r);
        assert_eq!(r["strategies"][0]["status"], "open");
        assert_eq!(next(&r, 4), [("critique", "g3".to_owned())]);
        let same = json!({"title":"Split","glue":"New","subgoals":[{"statement":"B"}]});
        assert!(reformulate(&mut r, "s1", &same, "c").is_err());
        let better = json!({"title":"Split","glue":"New","subgoals":[{"statement":"A"},{"statement":"B if n > 0"}]});
        reformulate(&mut r, "s1", &better, "c").unwrap();
        r["goals"][2]["critique"] = V::Null;
        assert_eq!(r["strategies"][1]["subgoals"], json!(["g2", "g4"])); // A stays proved
        assert_eq!(next(&r, 4), [("glue", "s2".to_owned())]);
        // The lineage has used its one reformulation, so a refutation is final.
        r["goals"][3]["status"] = json!("refuted");
        request_critique(&mut r, "goals", 3, "a", "counterexample");
        assert!(!critiquing(&r["goals"][3]));
        settle(&mut r);
        assert_eq!(r["strategies"][1]["status"], "dead");
        // The root can only be retried, and a critic can be switched off.
        assert_eq!(remedies(&r, &r["goals"][0], &V::Null), ["retry"]);
        r["limits"]["critic"] = json!(false);
        request_critique(&mut r, "goals", 0, "a", "stuck");
        assert!(!critiquing(&r["goals"][0]));
    }

    #[test]
    fn hints_outlast_other_notes() {
        let mut notes = vec![json!({"kind":"hint"})];
        notes.extend((0..9).map(|n| json!({"kind":"insight","n":n})));
        let kept = recent_notes(&notes, 2);
        assert_eq!(kept.len(), 3);
        assert_eq!((&kept[0]["kind"], &kept[2]["n"]), (&json!("hint"), &json!(8)));
    }

    #[test]
    fn lean_goals_need_the_kernel() {
        let mut r = run(json!({}));
        r["goals"][0]["formal"] = json!("True");
        r["goals"][0]["direct_attempts"] = json!(1);
        assert_eq!(next(&r, 4), [("prove", "g1".to_owned())]);
        r["limits"]["reviewed_ok"] = json!(true);
        assert_eq!(next(&r, 4), [("plan", "g1".to_owned())]);
    }

    #[test]
    fn runs_without_recorded_limits_use_defaults() {
        let mut r = run(json!({}));
        r.as_object_mut().unwrap().remove("limits");
        assert_eq!(limit(&r, "max_direct_attempts"), 3);
        assert_eq!(next(&r, 4), [("prove", "g1".to_owned())]);
    }
}

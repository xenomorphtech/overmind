// Independent review of frontier candidates. A reviewer writes its own program to
// reproduce the claimed values, the service runs it, and a judge decides within
// what was measured. The submitter and the experiment's owner never take part.
use super::*;
use db::*;
use rusqlite::{Connection, OptionalExtension};

/// Programs written for one submission before it is left unsettled.
const ATTEMPTS: i64 = 3;
const SECONDS: i64 = 60;

fn entry(board: &V, seq: &V) -> Option<V> {
    tree::list(&board["entries"]).iter().find(|e| &e["seq"] == seq).cloned()
}
fn board(c: &Connection, policy: &access::Policy, id: &str) -> Result<V> {
    let show = Frontier::Show { key: id.into(), at: None };
    frontier::execute(c, "", policy, show)
}
/// Whether this agent may review the submission: it is still a candidate, and
/// neither it nor its experiment is the agent's own.
fn independent(c: &Connection, actor: &str, entry: &V) -> bool {
    entry["tier"] == "candidate"
        && entry["actor"] != actor
        && entry["experiment"]
            .as_str()
            .and_then(|id| get(c, id).ok())
            .is_some_and(|x| x["owner"] != actor)
}
pub fn eligible(c: &Connection, x: &V, actor: &str) -> bool {
    let Some(id) = x["frontier"].as_str() else { return false };
    access::Policy::load(c, actor)
        .and_then(|p| board(c, &p, id))
        .ok()
        .and_then(|b| entry(&b, &x["review"]["submission"]))
        .is_some_and(|e| independent(c, actor, &e))
}
fn text(c: &Connection, digest: &V) -> Result<Option<String>> {
    Ok(c.query_row("SELECT body FROM objects WHERE hash=?", [digest.as_str()], |r| r.get(0))
        .optional()?)
}
/// The submission's files as they were when it was submitted.
pub fn evidence(c: &Connection, x: &V) -> Result<V> {
    let mut out = json!({});
    for (name, digest) in x["files"].as_object().into_iter().flatten() {
        out[name] = json!(text(c, digest)?.context("missing evidence")?);
    }
    Ok(out)
}
fn request(c: &Connection, actor: &str, from: &V, task: &str, title: String, input: V, review: V) -> Result<V> {
    let mut x = json!({"id":allocate(c, "R", "request")?,"kind":"request","created":now(),"creator":actor,
        "implement":null,"tags":from["tags"],"priority":"normal","depends_on":[],"status":"queued",
        "frontier":from["frontier"],"files":from["files"],"title":title,"task":task,"input":input,"review":review});
    x["input"]["requirement"] = json!("review");
    put(c, &x)?;
    Ok(x)
}
/// Drops reviews whose submission was decided in the meantime, then opens a review
/// for the first candidate this agent may judge, by frontier priority. Each
/// submission is taken up once.
pub fn open(c: &Connection, actor: &str, policy: &access::Policy, excluded: &[String]) -> Result<Option<V>> {
    let known: Vec<V> = rows(c, Some("request"))?
        .into_iter()
        .filter(|x| x["review"].is_object())
        .collect();
    let mut boards = vec![];
    for f in rows(c, Some("frontier"))? {
        let id = f["id"].as_str().unwrap();
        if policy.can(id) {
            boards.push((scheduler::rank(f["priority"].as_str().unwrap_or("normal")), board(c, policy, id)?));
        }
    }
    boards.sort_by_key(|(rank, _)| std::cmp::Reverse(*rank));
    for (_, b) in &boards {
        for e in tree::list(&b["entries"]) {
            let taken = known
                .iter()
                .any(|x| x["frontier"] == b["id"] && x["review"]["submission"] == e["seq"]);
            if taken || !independent(c, actor, e) {
                continue;
            }
            let exp = get(c, e["experiment"].as_str().unwrap())?;
            let skip = tree::list(&exp["tags"])
                .iter()
                .any(|t| excluded.iter().any(|s| t == s));
            if skip || !policy.can(exp["id"].as_str().unwrap()) {
                continue;
            }
            let pinned = &e["evidence"];
            let is_file = pinned["files"]
                .as_object()
                .is_some_and(|m| m.values().any(|d| d == &pinned["sha256"]));
            // A later revision may describe something else.
            let described = if !is_file {
                text(c, &pinned["sha256"])?
            } else if exp["revision"] == pinned["revision"] {
                text(c, &exp["sha256"])?
            } else {
                None
            };
            let input = json!({
                "frontier":{"title":b["title"],"scope":b["scope"],"metrics":b["metrics"],"target":b["target"]},
                "claim":{"values":e["values"],"experiment":exp["id"],"report":described},
                "seconds":SECONDS,
            });
            let from = json!({"tags":exp["tags"],"frontier":b["id"],"files":if pinned["files"].is_object() { pinned["files"].clone() } else { json!({}) }});
            let title = format!("Reproduce {} #{}: {}", b["id"].as_str().unwrap(), e["seq"], b["title"].as_str().unwrap_or_default());
            let review = json!({"submission":e["seq"],"experiment":exp["id"],"attempt":1});
            return Ok(Some(request(c, actor, &from, "reproduce", title, input, review)?));
        }
    }
    Ok(None)
}
/// Cancels queued reviews of submissions that are no longer candidates.
pub fn tidy(c: &Connection, tasks: &[V]) -> Result<()> {
    let all = access::Policy::load(c, "operator")?;
    for x in tasks.iter().filter(|x| x["review"].is_object() && x["status"] == "queued") {
        let b = board(c, &all, x["frontier"].as_str().unwrap())?;
        if entry(&b, &x["review"]["submission"]).is_none_or(|e| e["tier"] != "candidate") {
            let mut x = x.clone();
            x["status"] = json!("cancelled");
            x["finished"] = json!(now());
            put(c, &x)?;
        }
    }
    Ok(())
}
/// Runs a reproduction next to the submitted files, or checks a judgement's form.
/// Called without the database lock.
pub fn observe(x: &V, result: &str, evidence: &V) -> Result<Option<V>> {
    let invalid = |e: anyhow::Error| anyhow::anyhow!("{}{e}", roles::INVALID);
    if roles::verdict(result, &["STUCK"]).is_some() {
        return Ok(None);
    }
    if x["task"] == "judge" {
        let allowed: Vec<&str> = tree::list(&x["input"]["allowed"]).iter().filter_map(V::as_str).collect();
        roles::assessment(result, &allowed).map_err(invalid)?;
        return Ok(None);
    }
    let v = roles::submission(result).map_err(invalid)?;
    ensure!(v["files"]["main.py"].is_string(), "{}main.py is missing", roles::INVALID);
    let seconds = x["input"]["seconds"].as_i64().unwrap_or(SECONDS);
    Ok(Some(sandbox::experiment(&v["files"], evidence, seconds)?))
}
/// What a judge may decide. Only a measurement can verify or reject.
fn allowed(outcome: &V, attempt: i64) -> Vec<&'static str> {
    let mut out = match outcome.as_str() {
        Some("SUPPORTED") => vec!["verified"],
        Some("REFUTED") => vec!["rejected"],
        _ => vec![],
    };
    if attempt < ATTEMPTS {
        out.push("redo")
    }
    out.push("unsettled");
    out
}
/// Applies a finished review task.
pub fn complete(c: &Connection, actor: &str, policy: &access::Policy, x: &V) -> Result<()> {
    let id = x["frontier"].as_str().context("no frontier")?;
    let seq = &x["review"]["submission"];
    let current = entry(&board(c, policy, id)?, seq).context("unknown submission")?;
    if current["tier"] != "candidate" {
        return Ok(()); // decided by someone else in the meantime
    }
    ensure!(independent(c, actor, &current), "independent review required");
    let result = x["result"].as_str().unwrap_or_default();
    let name = x["id"].as_str().unwrap();
    let decide = |decision: &str, reason: String| {
        let command = Frontier::Review {
            key: id.into(),
            submission: seq.as_i64().unwrap_or(0),
            decision: decision.into(),
            reason,
        };
        frontier::execute(c, actor, policy, command).map(|_| ())
    };
    if let Some((_, why)) = roles::verdict(result, &["STUCK"]) {
        let why: String = why.chars().take(4000).collect();
        return decide("unsettled", format!("{name}: could not be settled. {why}"));
    }
    let attempt = x["review"]["attempt"].as_i64().unwrap_or(1);
    let title = |verb: &str| {
        let rest = x["title"].as_str().unwrap_or_default().split_once(' ').map_or("", |(_, s)| s);
        format!("{verb} {rest}")
    };
    if x["task"] == "reproduce" {
        let seen: Option<String> = c
            .query_row(
                "DELETE FROM certificates WHERE request=? AND result=? RETURNING proposition",
                (name, result),
                |r| r.get(0),
            )
            .optional()?;
        let run: V = serde_json::from_str(&seen.context("the service has not run this program")?)?;
        let v = roles::submission(result)?;
        let mut input = x["input"].clone();
        input["allowed"] = json!(allowed(&run["outcome"], attempt));
        input["measured"] = run["outcome"].clone();
        input["reproduction"] = json!({"files":v["files"],"notes":v["notes"],"run":run});
        let mut review = x["review"].clone();
        review["reproduction"] = json!(name);
        request(c, actor, x, "judge", title("Judge"), input, review)?;
        return Ok(());
    }
    let options: Vec<&str> = tree::list(&x["input"]["allowed"]).iter().filter_map(V::as_str).collect();
    let v = roles::assessment(result, &options)?;
    let analysis = v["analysis"].as_str().unwrap_or_default();
    let decision = v["decision"].as_str().unwrap_or_default();
    if decision == "redo" {
        let mut input = x["input"].clone();
        for key in ["allowed", "measured"] {
            input.as_object_mut().unwrap().remove(key);
        }
        input["reproduction"]["flaw"] = json!(analysis);
        let review = json!({"submission":seq,"experiment":x["review"]["experiment"],"attempt":attempt + 1});
        request(c, actor, x, "reproduce", title("Reproduce"), input, review)?;
        return Ok(());
    }
    let run = x["review"]["reproduction"].as_str().unwrap_or_default();
    let measured = x["input"]["measured"].as_str().unwrap_or_default();
    decide(decision, format!("{name}: {analysis} (The program in {run} measured {measured}.)"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn measurements_bound_decisions() {
        assert_eq!(allowed(&json!("SUPPORTED"), 1), ["verified", "redo", "unsettled"]);
        assert_eq!(allowed(&json!("REFUTED"), ATTEMPTS), ["rejected", "unsettled"]);
        assert_eq!(allowed(&json!("INCONCLUSIVE"), ATTEMPTS), ["unsettled"]);
    }
}

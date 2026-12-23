use super::*;
use db::*;
use rusqlite::Connection;
use std::cmp::Ordering;

// Compare normalized decimal digits, including exponents, without rounding through f64.
fn decimal(raw: &str) -> Result<(i8, i64, String)> {
    ensure!(raw.len() <= 100, "decimal too long");
    let s = raw.strip_prefix(['-', '+']).unwrap_or(raw);
    let (s, exp) = match s.split_once(['e', 'E']) {
        Some((a, b)) => (a, b.parse::<i32>()? as i64),
        None => (s, 0),
    };
    let (whole, frac) = s.split_once('.').unwrap_or((s, ""));
    let digits = format!("{whole}{frac}");
    ensure!(
        !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit()),
        "expected a finite decimal"
    );
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        return Ok((0, 0, String::new()));
    }
    Ok((
        if raw.starts_with('-') { -1 } else { 1 },
        exp + trimmed.len() as i64 - frac.len() as i64,
        trimmed.trim_end_matches('0').into(),
    ))
}
fn point(m: &V, raw: &str) -> Result<V> {
    let map = m.as_object().unwrap();
    let input: V = if raw.trim_start().starts_with('{') {
        serde_json::from_str(raw)?
    } else {
        ensure!(map.len() == 1, "supply a JSON object");
        json!({(map.keys().next().unwrap()):raw})
    };
    ensure!(
        input.as_object().is_some_and(|o| o.len() == map.len()),
        "wrong metric count"
    );
    let mut out = json!({});
    for k in map.keys() {
        let x = &input[k];
        let s = x
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| x.to_string());
        decimal(&s).with_context(|| format!("invalid {k}"))?;
        out[k] = json!(s);
    }
    Ok(out)
}
fn relation(m: &V, a: &V, b: &V) -> &'static str {
    let (mut better, mut worse) = (false, false);
    for (k, d) in m.as_object().unwrap() {
        let x = decimal(a[k].as_str().unwrap()).unwrap();
        let y = decimal(b[k].as_str().unwrap()).unwrap();
        let mut ord = x.cmp(&y);
        if x.0 < 0 && y.0 < 0 {
            ord = ord.reverse()
        }
        if d == "minimize" {
            ord = ord.reverse()
        }
        better |= ord == Ordering::Greater;
        worse |= ord == Ordering::Less;
    }
    match (better, worse) {
        (true, true) => "tradeoff",
        (true, false) => "better",
        (false, true) => "worse",
        _ => "equal",
    }
}
fn project(events: Vec<V>, at: Option<i64>) -> Result<V> {
    let mut b = V::Null;
    let mut entries: Vec<V> = vec![];
    let mut intents = vec![];
    let mut limitations = vec![];
    for e in events {
        if at.is_some_and(|n| e["seq"].as_i64().unwrap() > n) {
            break;
        }
        match e["frontier"].as_str() {
            Some("propose") => b = e["definition"].clone(),
            Some("tags") => b["tags"] = e["tags"].clone(),
            Some("priority") => b["priority"] = e["priority"].clone(),
            Some("review") => {
                let old = entries
                    .iter_mut()
                    .find(|x| x["seq"] == e["submission"])
                    .context("unknown submission")?;
                if e["decision"] != "unsettled" {
                    old["tier"] = e["decision"].clone();
                }
                old["review"] = e.clone()
            }
            Some("submit" | "intent" | "withdraw") => {
                intents.retain(|x: &V| x["experiment"] != e["experiment"]);
                if e["frontier"] == "submit" {
                    entries.push(e.clone())
                } else if e["frontier"] == "intent" {
                    intents.push(e.clone())
                }
            }
            Some("limitation") => limitations.push(e.clone()),
            _ => continue,
        }
        b["version"] = e["seq"].clone();
        b["updated"] = e["created"].clone();
    }
    ensure!(!b.is_null(), "no frontier at this version");
    for tier in ["candidate", "speculative", "verified"] {
        let mut top: Vec<&V> = vec![];
        for x in entries.iter().filter(|x| x["tier"] == tier) {
            let rel = |y: &&V| relation(&b["metrics"], &x["values"], &y["values"]);
            if !top.iter().any(|y| rel(y) == "worse") {
                top.retain(|y| rel(y) != "better");
                top.push(x)
            }
        }
        b["leaders"][tier] = json!(top);
        b["counts"][tier] = json!(top.len());
    }
    b["pending"] = json!(entries.iter().filter(|x| x["tier"] == "candidate").count());
    b["entries"] = json!(entries);
    b["intents"] = json!(intents);
    b["limitations"] = json!(limitations);
    Ok(b)
}
fn summary(mut b: V) -> V {
    b.as_object_mut().unwrap().remove("entries");
    for key in ["intents", "limitations"] {
        b[key] = json!(b[key].as_array().unwrap().len())
    }
    for tier in ["candidate", "speculative", "verified"] {
        b["leaders"][tier] = json!(
            b["leaders"][tier]
                .as_array()
                .unwrap()
                .iter()
                .take(5)
                .map(|e| json!({"experiment":e["experiment"],"values":e["values"],"seq":e["seq"]}))
                .collect::<Vec<_>>()
        );
    }
    b
}
fn compare(b: &V, v: &V, tier: &str) -> Result<V> {
    let current = b["leaders"][tier].as_array().context("unknown tier")?;
    let mut status = if current.is_empty() {
        "first"
    } else {
        "tradeoff"
    };
    let mut supersedes = vec![];
    for x in current {
        match relation(&b["metrics"], v, &x["values"]) {
            "worse" => {
                status = "dominated";
                break;
            }
            "equal" => {
                status = "tie";
                break;
            }
            "better" => {
                status = "improvement";
                supersedes.push(&x["seq"])
            }
            _ => {}
        }
    }
    Ok(
        json!({"id":b["id"],"version":b["version"],"values":v,"result":status,"tier":tier,"supersedes":supersedes,"meets_target":if b["target"].is_null(){V::Null}else{json!(matches!(relation(&b["metrics"],v,&b["target"]),"equal"|"better"))}}),
    )
}
pub fn visible_events(c: &Connection, p: &access::Policy, id: &str) -> Result<Vec<V>> {
    let mut events = history(c, id)?;
    if !p.all() {
        events.retain(|e| p.event(id, e));
        for e in &mut events {
            p.clean_event(e);
        }
    }
    Ok(events)
}
pub fn filtered(c: &Connection, p: &access::Policy, mut record: V) -> Result<V> {
    let id = record["id"].as_str().unwrap();
    let visible = summary(project(visible_events(c, p, id)?, None)?);
    record
        .as_object_mut()
        .unwrap()
        .extend(visible.as_object().unwrap().clone());
    p.clean(&mut record);
    Ok(record)
}
fn authorize_review(actor: &str, entry: &V, owner: &str, decision: &str) -> Result<()> {
    match (decision, entry["tier"].as_str()) {
        ("verified" | "unsettled", Some("candidate")) => ensure!(
            entry["actor"] != actor && owner != actor,
            "independent review required"
        ),
        ("rejected", Some("verified")) => ensure!(
            actor == "operator",
            "only operator can retract verified results"
        ),
        ("rejected", Some("candidate" | "speculative")) => {}
        _ => bail!("invalid review"),
    }
    Ok(())
}

pub fn execute(c: &Connection, actor: &str, policy: &access::Policy, cmd: Frontier) -> Result<V> {
    use Frontier::*;
    if matches!(cmd, List) {
        let mut list = vec![];
        for b in rows(c, Some("frontier"))? {
            if policy.all() {
                list.push(b)
            } else if policy.can(b["id"].as_str().unwrap()) {
                list.push(filtered(c, policy, b)?)
            }
        }
        return Ok(json!(list));
    }
    let raw = serde_json::to_value(&cmd)?;
    let op = raw["op"].as_str().unwrap();
    let id = if let Some(k) = raw["key"].as_str() {
        let id = canonical(k)?;
        ensure!(id.starts_with('F'), "expected frontier ID");
        ensure!(policy.can(&id), "record unavailable");
        id
    } else {
        allocate(c, "F", "frontier")?
    };
    let mut events = history(c, &id)?;
    let mut e = json!({"frontier":op,"id":id});
    let mut previous = V::Null;
    if let Propose {
        title,
        tags,
        scope,
        objective,
        metrics,
        target,
        priority,
    } = cmd
    {
        ensure!(scheduler::rank(&priority).is_some(), "invalid priority");
        ensure!(
            !title.trim().is_empty()
                && title.len() <= 300
                && !scope.trim().is_empty()
                && scope.len() <= 2000,
            "provide a title and scope"
        );
        let m = match metrics {
            Some(s) => serde_json::from_str(&s)?,
            None => json!({"value":objective}),
        };
        ensure!(
            m.as_object().is_some_and(|o| (1..=8).contains(&o.len())
                && o.iter()
                    .all(|(k, v)| name(k) && (v == "maximize" || v == "minimize"))),
            "use minimize or maximize"
        );
        let target = target.map(|x| point(&m, &x)).transpose()?;
        e["definition"] = json!({"kind":"frontier","tags":access::labels(&tags)?,"priority":priority,"owner":actor,"id":id,"title":title,"scope":scope,"metrics":m,"target":target});
    } else {
        previous = get(c, &id)?;
        let visible = visible_events(c, policy, &id)?;
        if matches!(cmd, History { .. }) {
            return Ok(json!(visible));
        }
        if let Show { at, .. } = cmd {
            let mut snapshot = project(visible, at)?;
            if at.is_none() {
                snapshot["tags"] = previous["tags"].clone()
            }
            return Ok(snapshot);
        }
        let b = project(visible, None)?;
        if let Some(reason) = raw["reason"].as_str() {
            ensure!(!reason.trim().is_empty(), "provide a reason");
            e["reason"] = json!(reason)
        }
        if let Some(x) = raw["value"].as_str() {
            let v = point(&b["metrics"], x)?;
            e["comparison"] = compare(&b, &v, "verified")?["result"].clone();
            e["values"] = v;
        }
        if let Some(x) = raw["experiment"].as_str() {
            let exp = own(c, x, actor)?;
            e["experiment"] = exp["id"].clone();
            if matches!(cmd, Submit { .. } | Limitation { .. }) {
                let hash = raw["evidence"]
                    .as_str()
                    .or_else(|| exp["sha256"].as_str())
                    .context("register evidence first")?;
                ensure!(
                    exp["sha256"] == hash
                        || exp["files"]
                            .as_object()
                            .unwrap()
                            .values()
                            .any(|v| v == hash),
                    "--evidence takes a registered SHA-256. Omit it to use the registered description."
                );
                e["evidence"] = json!({"sha256":hash,"revision":exp["revision"],"source":exp["id"],"files":exp["files"]});
            }
        }
        match cmd {
            Priority { priority, .. } => {
                ensure!(
                    actor == "operator" || b["owner"] == actor,
                    "owner or operator required"
                );
                ensure!(scheduler::rank(&priority).is_some(), "invalid priority");
                e["priority"] = json!(priority)
            }
            Compare { tier, .. } => return compare(&b, &e["values"], &tier),
            Submit { tier, .. } => {
                ensure!(
                    tier == "candidate" || tier == "speculative",
                    "independent review required"
                );
                e["tier"] = json!(tier);
                for old in b["entries"].as_array().unwrap() {
                    if old["experiment"] == e["experiment"]
                        && old["evidence"] == e["evidence"]
                        && (old["tier"] == tier || old["tier"] == "verified")
                        && relation(&b["metrics"], &old["values"], &e["values"]) == "equal"
                    {
                        return Ok(old.clone());
                    }
                }
            }
            Review {
                submission,
                decision,
                ..
            } => {
                let old = b["entries"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|x| x["seq"] == submission)
                    .context("unknown submission")?;
                let experiment = old["experiment"].as_str().context("missing experiment")?;
                ensure!(policy.can(experiment), "record unavailable");
                let record = get(c, experiment)?;
                let owner = record["owner"]
                    .as_str()
                    .context("missing experiment owner")?;
                authorize_review(actor, old, owner, &decision)?;
                e["submission"] = json!(submission);
                e["decision"] = json!(decision);
                e["values"] = old["values"].clone();
                e["experiment"] = old["experiment"].clone();
            }
            Withdraw { .. } => ensure!(
                b["intents"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|v| v["experiment"] == e["experiment"]),
                "no intent"
            ),
            _ => {}
        }
    }
    if op == "review" {
        let before = project(events.clone(), None)?;
        let mut tentative = events.clone();
        tentative.push(e.clone());
        let after = project(tentative, None)?;
        let ids = |board: &V| {
            board["leaders"]["verified"]
                .as_array()
                .unwrap()
                .iter()
                .map(|x| x["seq"].as_i64().unwrap())
                .collect::<std::collections::BTreeSet<_>>()
        };
        let (a, b) = (ids(&before), ids(&after));
        e["gained"] = json!(b.difference(&a).collect::<Vec<_>>());
        e["lost"] = json!(a.difference(&b).collect::<Vec<_>>());
    }
    let mut saved = emit(c, actor, &id, &format!("frontier:{id}"), None, e)?;
    events.push(saved.clone());
    let mut s = summary(project(events, None)?);
    for k in ["links", "techniques", "domains", "objects", "tags"] {
        if !previous[k].is_null() {
            s[k] = previous[k].clone()
        }
    }
    put(c, &s)?;
    if matches!(op, "submit" | "limitation") {
        connect(
            c,
            saved["experiment"].as_str().unwrap(),
            "contributes_to",
            &id,
        )?;
    }
    policy.clean_event(&mut saved);
    Ok(if op == "propose" { s } else { saved })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn independent_review() {
        for (submitter, owner, reviewer, allowed) in [
            ("red", "red", "red", false),
            ("operator", "red", "operator", false),
            ("operator", "red", "red", false),
            ("red", "operator", "operator", false),
            ("red", "red", "blue", true),
            ("red", "red", "operator", true),
        ] {
            let entry = json!({"tier":"candidate", "actor":submitter});
            assert_eq!(
                authorize_review(reviewer, &entry, owner, "verified").is_ok(),
                allowed
            );
            assert!(authorize_review(reviewer, &entry, owner, "rejected").is_ok());
        }
    }

    #[test]
    fn review_transitions() {
        for tier in ["speculative", "verified", "rejected"] {
            let entry = json!({"tier":tier, "actor":"red"});
            assert!(authorize_review("operator", &entry, "red", "verified").is_err());
            assert_eq!(
                authorize_review("blue", &entry, "red", "rejected").is_ok(),
                tier == "speculative"
            );
            assert_eq!(
                authorize_review("operator", &entry, "red", "rejected").is_ok(),
                tier != "rejected"
            );
        }
    }

    #[test]
    fn exact_ordering() {
        let metrics = json!({"cost":"minimize"});
        for (a, b, expected) in [
            ("-0", "0", "equal"),
            ("0.010", "1e-2", "equal"),
            ("-12", "-9", "better"),
            ("9007199254740993", "9007199254740992", "worse"),
        ] {
            assert_eq!(
                relation(
                    &metrics,
                    &point(&metrics, a).unwrap(),
                    &point(&metrics, b).unwrap()
                ),
                expected
            );
        }
        assert!(point(&metrics, "NaN").is_err());
    }

    #[test]
    fn mixed_objectives() {
        let metrics = json!({"cost":"minimize","speed":"maximize"});
        let a = json!({"cost":"3","speed":"9"});
        let b = json!({"cost":"4","speed":"10"});
        assert_eq!(relation(&metrics, &a, &b), "tradeoff");
    }
}

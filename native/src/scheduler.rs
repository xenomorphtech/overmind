use super::*;
use db::*;
use rusqlite::Connection;
pub fn rank(s: &str) -> Option<usize> {
    ["low", "normal", "high", "critical"]
        .iter()
        .position(|x| *x == s)
}
pub fn limits(c: &Connection) -> Result<V> {
    if c.query_row("SELECT COUNT(*) FROM records WHERE id='limits'", [], |r| {
        r.get::<_, i64>(0)
    })? == 0
    {
        return Ok(json!({"compute":4,"providers":{"gemini":{"rpm":60,"inflight":4,"tpm":0},"claude":{"rpm":60,"inflight":2,"tpm":0},"codex":{"rpm":60,"inflight":2,"tpm":0}}}));
    }
    Ok(get(c, "limits")?["limits"].take())
}
pub fn configure(c: &Connection, v: V) -> Result<V> {
    ensure!(
        v["compute"]
            .as_u64()
            .is_some_and(|x| (1..=1024).contains(&x)),
        "expected 1 to 1024 compute slots"
    );
    for (p, l) in v["providers"]
        .as_object()
        .context("provider mapping required")?
    {
        ensure!(
            name(p)
                && l["rpm"]
                    .as_u64()
                    .is_some_and(|x| (1..=1000000).contains(&x))
                && l["inflight"]
                    .as_u64()
                    .is_some_and(|x| (1..=1024).contains(&x))
                && l["tpm"].as_u64().is_some_and(|x| x <= 10_000_000_000),
            "invalid provider limits"
        );
    }
    put(c, &json!({"id":"limits","kind":"config","limits":v}))?;
    Ok(v)
}
pub fn pending(c: &Connection) -> Result<Vec<V>> {
    let mut items = rows(c, Some("request"))?;
    items.retain(|r| r["status"] != "cancelled");
    for x in &mut items {
        if let Some(key) = x["frontier"].as_str() {
            x["priority"] = get(c, key)?["priority"].clone()
        }
        if x["status"] == "paused" {
            continue;
        }
        if x["status"] == "active" && x["until"].as_i64().unwrap() <= now() {
            x["status"] = json!("queued");
            x["owner"] = V::Null;
            x["operation"] = V::Null;
        }
        if x["status"] != "active" && x["status"] != "satisfied" {
            let mut ready = true;
            for dep in x["depends_on"].as_array().unwrap() {
                if get(c, dep.as_str().unwrap())?["status"] != "satisfied" {
                    ready = false;
                    break;
                }
            }
            // A follow-up waits for the answer it replies to, or for that to be stopped.
            let mut before = x["continues"].clone();
            while let Some(id) = before.as_str() {
                let prior = get(c, id)?;
                ready &= matches!(prior["status"].as_str(), Some("satisfied" | "cancelled"));
                // Look past messages that were withdrawn before a worker saw them.
                let withdrawn = prior["status"] == "cancelled" && !prior["started"].is_number();
                before = if withdrawn { prior["continues"].clone() } else { V::Null };
            }
            x["status"] = json!(if ready { "queued" } else { "waiting" });
        }
    }
    items.sort_by_key(|x| {
        (
            std::cmp::Reverse(rank(x["priority"].as_str().unwrap())),
            x["created"].as_i64(),
            x["id"].as_str().unwrap().to_owned(),
        )
    });
    Ok(items)
}
fn usage(c: &Connection, key: &str) -> Result<i64> {
    Ok(c.query_row(
        "SELECT COUNT(*) FROM traffic WHERE provider=? AND started>?",
        (key, now() - 60),
        |r| r.get(0),
    )?)
}
fn tokens(c: &Connection, key: &str) -> Result<i64> {
    Ok(c.query_row(
        "SELECT coalesce(SUM(amount),0) FROM tokens WHERE provider=? AND started>?",
        (key, now() - 60),
        |r| r.get(0),
    )?)
}
pub fn overview(c: &Connection) -> Result<V> {
    let items = pending(c)?;
    let mut streams = vec![];
    let mut workers = json!({});
    let policy = limits(c)?;
    let mut providers = policy["providers"].clone();
    for (k, p) in providers.as_object_mut().unwrap() {
        p["used"] = json!(usage(c, k)?);
        p["active"] = json!(0);
        p["tokens"] = json!(tokens(c, k)?);
        p["waiting"] = json!(0);
    }
    for x in items.iter().filter(|x| x["status"] == "active") {
        let op = &x["operation"];
        let phase = if op.is_null() {
            "ready"
        } else if op["provider"].is_string() {
            "inference"
        } else {
            "compute"
        };
        let stream = json!({"request":x["id"],"title":x["title"],"phase":phase,"run":x["run"],"stream":x["id"],"model":x["owner"],"kind":"research","started":if op["started"].is_number() { &op["started"] } else { &x["started"] },"tail":record::tail(c, x)?});
        if let Some(slot) = op["slot"].as_u64() {
            workers[slot.to_string()] = stream.clone()
        }
        if let Some(p) = op["provider"].as_str() {
            providers[p]["active"] = json!(providers[p]["active"].as_i64().unwrap_or(0) + 1)
        }
        streams.push(stream);
    }
    let mut items = items;
    // Requests cancelled by hand stay listed. A run's own housekeeping does not.
    items.extend(
        rows(c, Some("request"))?
            .into_iter()
            .filter(|x| x["status"] == "cancelled" && x["run"].is_null()),
    );
    for x in &mut items {
        for key in ["input", "result"] {
            x.as_object_mut().unwrap().remove(key); // can be large, see the request itself
        }
    }
    Ok(
        json!({"capacity":policy["compute"],"frontiers":rows(c,Some("frontier"))?,"items":items,"streams":streams,"workers":workers,"providers":providers,"quota":quota::overview(c)?,"automatic":false}),
    )
}
/// Collects what a follow-up needs from the request it continues.
fn follow_up(c: &Connection, policy: &access::Policy, id: &str) -> Result<V> {
    let id = canonical(id)?;
    ensure!(policy.can(&id), "record unavailable");
    let x = get(c, &id)?;
    ensure!(x["kind"] == "request", "expected a request ID");
    ensure!(
        x["run"].is_null() && x["implement"].is_null(),
        "steer runs with hints; code requests cannot be continued"
    );
    let asked = match x["prompt_sha256"].as_str() {
        Some(digest) => c.query_row("SELECT body FROM objects WHERE hash=?", [digest], |r| {
            r.get::<_, String>(0)
        })?,
        None => x["title"].as_str().unwrap_or_default().to_owned(),
    };
    let mut turns = tree::list(&x["input"]["conversation"]).to_vec();
    let mut earlier = V::Null;
    if x["input"]["conversation"].is_null()
        && let Some(before) = x["continues"].as_str()
    {
        // No worker has taken it, so it never got its history.
        earlier = follow_up(c, policy, before)?;
        turns = tree::list(&earlier["conversation"]).to_vec();
    }
    // A message that was withdrawn before a worker saw it was never said.
    let said = x["status"] != "cancelled" || x["started"].is_number();
    if said {
        turns.push(json!({"request":asked,"answer":if x["result"].is_null() { json!("(stopped before an answer)") } else { x["result"].clone() }}));
    }
    // Keep the most recent exchanges within a size that models can read.
    while turns.len() > 1 && json!(turns).to_string().len() > 200_000 {
        turns.remove(0);
    }
    let mut files = earlier["files"].as_object().cloned().unwrap_or_default();
    if said {
        files.extend(x["files"].as_object().cloned().unwrap_or_default());
    }
    files.extend(x["result_files"].as_object().cloned().unwrap_or_default());
    Ok(
        json!({"id":id,"tags":x["tags"],"for_model":x["for_model"],"chat":x["chat"],"conversation":turns,"files":files}),
    )
}
pub fn execute(c: &Connection, actor: &str, a: Action) -> Result<V> {
    use Work::*;
    if let Action::Limits {
        compute,
        provider,
        rpm,
        inflight,
        tpm,
    } = a
    {
        let mut policy = limits(c)?;
        if compute.is_none()
            && provider.is_none()
            && rpm.is_none()
            && inflight.is_none()
            && tpm.is_none()
        {
            return Ok(policy);
        }
        ensure!(actor == "operator", "operator only");
        if let Some(n) = compute {
            policy["compute"] = json!(n)
        }
        if let Some(k) = provider {
            let p = &mut policy["providers"][k];
            if p.is_null() {
                *p = json!({"rpm":60,"inflight":4,"tpm":0})
            }
            if let Some(n) = rpm {
                p["rpm"] = json!(n)
            }
            if let Some(n) = inflight {
                p["inflight"] = json!(n)
            }
            if let Some(n) = tpm {
                p["tpm"] = json!(n)
            }
        } else {
            ensure!(
                rpm.is_none() && inflight.is_none() && tpm.is_none(),
                "specify a provider"
            )
        }
        return configure(c, policy);
    }
    let policy = access::Policy::load(c, actor)?;
    let tasks = pending(c)?;
    let find = |id: &str| -> Result<V> {
        let id = canonical(id)?;
        tasks
            .iter()
            .find(|x| x["id"] == id)
            .cloned()
            .context("unknown request")
    };
    let active = |id: &str| -> Result<V> {
        let x = find(id)?;
        ensure!(
            x["owner"] == actor && x["status"] == "active",
            "claim the request first"
        );
        Ok(x)
    };
    let mut event_sha256: Option<String> = None;
    let mut event_files: Option<V> = None;
    let mut item = match a {
        Action::Work { command: List } => {
            let mut filtered = tasks
                .into_iter()
                .filter(|x| policy.can(x["id"].as_str().unwrap()))
                .collect::<Vec<_>>();
            for x in &mut filtered {
                policy.clean(x)
            }
            return Ok(json!(filtered));
        }
        Action::Work {
            command:
                New {
                    title,
                    implement,
                    tags,
                    priority,
                    depends_on,
                    frontier,
                    prompt_body,
                    files,
                    deliverables,
                    model,
                    continues,
                    chat,
                    ..
                },
        } => {
            let prior = continues
                .map(|id| follow_up(c, &policy, &id))
                .transpose()?
                .unwrap_or_default();
            let chat = chat || prior["chat"] == true;
            ensure!(!chat || actor == "operator", "only the operator can talk to the orchestrator");
            let tags = if tags.is_empty() && prior["tags"].is_array() {
                serde_json::from_value(prior["tags"].clone())?
            } else {
                tags
            };
            let model = model
                .filter(|m| !m.is_empty())
                .or_else(|| prior["for_model"].as_str().map(str::to_owned));
            ensure!(
                rank(&priority).is_some() && !title.trim().is_empty(),
                "invalid title or priority"
            );
            if let Some(lang) = &implement {
                ensure!(
                    matches!(lang.as_str(), "python" | "lean" | "both" | "bash"),
                    "invalid implementation language"
                );
            }
            let frontier = frontier.map(|s| canonical(&s)).transpose()?;
            if let Some(k) = &frontier {
                ensure!(get(c, k)?["kind"] == "frontier", "expected a frontier")
            }
            let mut deps = vec![];
            for dep in depends_on {
                deps.push(find(&dep)?["id"].clone())
            }
            let mut clean_deliverables = vec![];
            for raw in deliverables {
                let name = raw.trim().to_owned();
                ensure!(db::valid_filename(&name), "invalid deliverable filename");
                if !clean_deliverables.contains(&name) {
                    clean_deliverables.push(name);
                }
            }
            ensure!(clean_deliverables.len() <= 32, "too many deliverables");
            let mut stored_files = json!({});
            if let Some(map) = files.as_object() {
                ensure!(map.len() <= 32, "too many files");
                for (key, body) in map {
                    ensure!(db::valid_filename(key), "invalid filename");
                    stored_files[key] =
                        json!(db::store(c, body.as_str().context("expected text")?)?);
                }
            }
            for (name, digest) in prior["files"].as_object().into_iter().flatten() {
                if stored_files[name].is_null() && stored_files.as_object().unwrap().len() < 32 {
                    stored_files[name] = digest.clone();
                }
            }
            let prompt_sha = match prompt_body {
                Some(body) => Some(db::store(c, &body)?),
                None => None,
            };
            let mut rec = json!({"implement":implement,"tags":access::labels(&tags)?,"creator":actor,"id":allocate(c,"R","request")?,"kind":"request","created":now(),"title":title,"priority":priority,"frontier":frontier,"depends_on":deps,"status":if deps.is_empty(){"queued"}else{"waiting"}});
            if let Some(model) = model {
                rec["for_model"] = json!(model);
            }
            if prior.is_object() {
                // The conversation is added when a worker takes it, once it is complete.
                rec["continues"] = prior["id"].clone();
            }
            if chat {
                rec["chat"] = json!(true);
                rec["task"] = json!("chat");
            }
            if let Some(sha) = prompt_sha {
                rec["prompt_sha256"] = json!(sha);
                event_sha256 = Some(sha);
            }
            if !stored_files.as_object().unwrap().is_empty() {
                rec["files"] = stored_files.clone();
                event_files = Some(stored_files);
            }
            if !clean_deliverables.is_empty() {
                rec["deliverables"] = json!(clean_deliverables);
            }
            rec
        }
        Action::Work {
            command:
                Claim {
                    id,
                    implementation,
                    review,
                    chat,
                    exclude_tags,
                },
        } => {
            let excluded = access::labels(&exclude_tags)?;
            if review {
                review::tidy(c, &tasks)?;
            }
            let mut x = if let Some(id) = id {
                find(&id)?
            } else {
                let queued = tasks.iter().find(|x| {
                    x["status"] == "queued"
                        && x["implement"].is_string() == implementation
                        && x["review"].is_object() == review
                        && (x["chat"] == true) == chat
                        && policy.can(x["id"].as_str().unwrap())
                        && (excluded.is_empty()
                            || !x["tags"].as_array().is_some_and(|t| {
                                t.iter().any(|v| {
                                    v.as_str().is_some_and(|s| excluded.iter().any(|e| e == s))
                                })
                            }))
                        && runs::available(c, x, &tasks, actor, &policy.model)
                });
                match queued {
                    Some(x) => x.clone(),
                    None if review => match review::open(c, actor, &policy, &excluded)? {
                        Some(x) => x,
                        None => return Ok(V::Null),
                    },
                    None => return Ok(V::Null),
                }
            };
            ensure!(
                !implementation || x["implement"].is_string(),
                "expected implementation"
            );
            ensure!(x["status"] == "queued", "request unavailable");
            ensure!(
                runs::available(c, &x, &tasks, actor, &policy.model),
                "unavailable to this agent"
            );
            record::close(c, &mut x, "interrupted")?;
            if let Some(before) = x["continues"].as_str() {
                let owner = access::Policy::load(c, x["creator"].as_str().unwrap_or(actor))?;
                let prior = follow_up(c, &owner, before)?;
                x["input"]["conversation"] = prior["conversation"].clone();
                for (name, digest) in prior["files"].as_object().into_iter().flatten() {
                    if x["files"][name].is_null() && x["files"].as_object().map_or(0, |m| m.len()) < 32 {
                        x["files"][name] = digest.clone();
                    }
                }
            }
            if x["chat"] == true {
                x["input"]["requirement"] = json!("chat");
                x["input"]["state"] = chat::state(c, &policy)?;
            }
            x["started"] = json!(now());
            x["owner"] = json!(actor);
            x["status"] = json!("active");
            x["until"] = json!(now() + 300);
            x
        }
        Action::Work {
            command: Renew { id },
        } => {
            let mut x = active(&id)?;
            x["until"] = json!(now() + 300);
            put(c, &x)?;
            return Ok(x);
        }
        Action::Work {
            command: Yield { id },
        } => {
            let mut x = active(&id)?;
            record::close(c, &mut x, "yielded")?;
            x["owner"] = V::Null;
            x["operation"] = V::Null;
            x["status"] = json!("queued");
            x
        }
        Action::Work {
            command: Cancel { id },
        } => {
            let mut x = find(&id)?;
            ensure!(
                actor == "operator" || x["creator"] == actor,
                "creator or operator required"
            );
            ensure!(x["run"].is_null(), "stop or steer the run instead");
            ensure!(x["status"] != "satisfied", "request already finished");
            record::close(c, &mut x, "cancelled")?;
            x["status"] = json!("cancelled");
            x["operation"] = V::Null;
            x["finished"] = json!(now());
            x
        }
        Action::Record { id, events } => {
            let mut x = active(&id)?;
            record::append(c, &mut x, &policy.model, &events)?;
            x["until"] = json!(now() + 300);
            put(c, &x)?;
            return Ok(json!({"until":x["until"]}));
        }
        // Streams hold a worker's prompts and private reasoning. Other agents,
        // referees in particular, judge the submitted result only.
        Action::Log { id, after } => {
            let x = get(c, &canonical(&id)?)?;
            ensure!(x["kind"] == "request", "expected a request ID");
            let started: bool = c.query_row(
                "SELECT EXISTS(SELECT 1 FROM streams WHERE request=? AND actor=?)",
                (x["id"].as_str(), actor),
                |r| r.get(0),
            )?;
            ensure!(
                actor == "operator" || x["creator"] == actor || x["owner"] == actor || started,
                "only the operator, the creator and its own workers can read this log"
            );
            return record::log(c, &x, after);
        }
        Action::Work {
            command: Finish {
                id, result, files, ..
            },
        } => {
            ensure!(!result.trim().is_empty(), "provide result");
            let mut x = active(&id)?;
            if let Some(map) = files.as_object()
                && !map.is_empty()
            {
                ensure!(map.len() <= 32, "too many files");
                let mut stored = json!({});
                for (key, body) in map {
                    ensure!(db::valid_filename(key), "invalid filename");
                    stored[key] = json!(db::store(c, body.as_str().context("expected text")?)?);
                }
                x["result_files"] = stored.clone();
                event_files = Some(stored);
            }
            record::close(c, &mut x, "finished")?;
            x["status"] = json!("satisfied");
            x["finished"] = json!(now());
            x["operation"] = V::Null;
            x["result"] = json!(result);
            x
        }
        Action::Acquire { id, provider } => {
            let mut x = active(&id)?;
            ensure!(
                x["operation"].is_null(),
                "release the current operation first"
            );
            let config = limits(c)?;
            if let Some(key) = provider {
                let p = &config["providers"][&key];
                ensure!(p.is_object(), "unknown provider");
                let count = tasks
                    .iter()
                    .filter(|v| v["operation"]["provider"] == key)
                    .count();
                ensure!(
                    count < p["inflight"].as_u64().unwrap() as usize
                        && usage(c, &key)? < p["rpm"].as_i64().unwrap(),
                    "provider busy"
                );
                let budget = p["tpm"].as_i64().unwrap_or(0);
                ensure!(
                    budget == 0 || tokens(c, &key)? < budget,
                    "provider busy: token limit reached"
                );
                c.execute("DELETE FROM traffic WHERE started<=?", [now() - 60])?;
                c.execute("INSERT INTO traffic VALUES(?,?)", (&key, now()))?;
                x["operation"] = json!({"provider":key,"started":now()});
            } else {
                let slot = (1..=config["compute"].as_u64().unwrap())
                    .find(|i| !tasks.iter().any(|t| t["operation"]["slot"] == *i))
                    .context("compute busy")?;
                x["operation"] = json!({"slot":slot,"started":now()});
            }
            put(c, &x)?;
            return Ok(x);
        }
        Action::Release { id, input, output } => {
            let mut x = active(&id)?;
            if let Some(key) = x["operation"]["provider"].as_str()
                && (input > 0 || output > 0)
            {
                c.execute("DELETE FROM tokens WHERE started<=?", [now() - 60])?;
                c.execute(
                    "INSERT INTO tokens VALUES(?,?,?)",
                    (key, now(), i64::from(input) + i64::from(output)),
                )?;
                if let Some(id) = x["run"].as_str() {
                    let mut r = get(c, id)?;
                    for (key, n) in [("input", input), ("output", output)] {
                        r["tokens"][key] =
                            json!(r["tokens"][key].as_i64().unwrap_or(0) + i64::from(n))
                    }
                    put(c, &r)?;
                }
            }
            x["operation"] = V::Null;
            put(c, &x)?;
            return Ok(x);
        }
        _ => bail!("unknown operation"),
    };
    let mut ev_body = json!({"request":item["id"],"status":item["status"],"title":item["title"]});
    if let Some(sha) = event_sha256 {
        ev_body["sha256"] = json!(sha);
    }
    if let Some(files) = event_files {
        ev_body["files"] = files;
    }
    let event = emit(
        c,
        actor,
        item["id"].as_str().unwrap(),
        "work",
        None,
        ev_body,
    )?;
    item["version"] = event["seq"].clone();
    if item["status"] == "satisfied" && item["chat"] == true {
        chat::complete(c, &mut item)?
    }
    put(c, &item)?;
    if item["status"] == "satisfied" && item["run"].is_string() {
        runs::complete(c, &item)?
    }
    if item["status"] == "satisfied" && item["review"].is_object() {
        review::complete(c, actor, &policy, &item)?
    }
    Ok(item)
}

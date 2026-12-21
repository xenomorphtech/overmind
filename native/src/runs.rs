// Goal trees use the same leased requests as independent research. A candidate
// must be accepted by a different identity before it can close a goal.
use super::*;
use db::*;
use rusqlite::Connection;

#[derive(Subcommand, Serialize, Deserialize, Debug)]
#[serde(tag = "op", rename_all = "kebab-case")]
pub enum Run {
    List,
    New {
        statement: String,
        #[arg(long, value_delimiter = ',', help = "Comma-separated visibility tags")]
        #[serde(default)]
        tags: Vec<String>,
        #[arg(long, default_value = "empirical")]
        requirement: String,
        #[arg(long, default_value = "")]
        context: String,
        #[arg(
            long,
            help = "Lean proposition. Submit a bare proof term to work finish."
        )]
        formal: Option<String>,
    },
    Show {
        id: String,
    },
    Start {
        id: String,
    },
    Pause {
        id: String,
    },
    Stop {
        id: String,
    },
    Report {
        id: String,
    },
    Hint {
        id: String,
        goal: String,
        text: String,
    },
}
fn goal(id: String, v: &V, depth: i64) -> Result<V> {
    let text = v["statement"].as_str().context("statement required")?;
    ensure!(
        !text.trim().is_empty() && depth <= 10,
        "empty goal or depth exceeded"
    );
    Ok(
        json!({"id":id,"statement":text,"difficulty":v["difficulty"].as_i64().unwrap_or(4),"context":v["context"],"formal":v["formal"],"depth":depth,"notes":[],"assumptions":[],"strategies":[],"status":"open","direct_attempts":0,"expansions":0}),
    )
}
fn load(c: &Connection, id: &str) -> Result<V> {
    let r = get(c, id)?;
    ensure!(
        r["kind"] == "run" && r["status"] != "deleted",
        "unknown run"
    );
    Ok(r)
}
fn save(c: &Connection, r: &V, actor: &str, msg: &str) -> Result<()> {
    put(c, r)?;
    let id = r["id"].as_str().unwrap();
    emit(
        c,
        actor,
        id,
        &format!("run:{id}"),
        None,
        json!({"run":id,"msg":msg,"kind":"run","ts":now(),"status":r["status"]}),
    )?;
    Ok(())
}
fn list(c: &Connection) -> Result<V> {
    let mut v = rows(c, Some("run"))?;
    v.retain(|r| r["status"] != "deleted");
    for r in &mut v {
        for k in ["goals", "strategies", "evidence"] {
            r.as_object_mut().unwrap().remove(k);
        }
    }
    Ok(json!(v))
}
fn create(c: &Connection, actor: &str, b: &V) -> Result<V> {
    let id = allocate(c, "G", "run")?;
    let g = goal("g1".into(), b, 0)?;
    let requirement = b["requirement"].as_str().unwrap_or("empirical");
    ensure!(
        matches!(requirement, "empirical" | "exact"),
        "invalid requirement"
    );
    if g["formal"].as_str().is_some_and(|s| !s.is_empty()) {
        ensure!(
            requirement == "exact",
            "use --requirement exact with --formal"
        );
    }
    let tags = access::labels(&serde_json::from_value::<Vec<String>>(
        b.get("tags").cloned().unwrap_or(json!([])),
    )?)?;
    let r = json!({"tags":tags,"kind":"run","id":id,"owner":actor,"created":now(),"statement":g["statement"],"requirement":requirement,"evidence":b["evidence"],"parallelism":b["parallelism"].as_i64().unwrap_or(4).clamp(1,1024),"root":"g1","goals":[g],"strategies":[],"status":"new","driving":false,"tokens":{"input":0,"output":0},"jobs":0,"max_jobs":100,"max_minutes":60});
    save(c, &r, actor, "Created")?;
    Ok(json!({"run":id}))
}
pub fn available(c: &Connection, x: &V, tasks: &[V]) -> bool {
    let Some(id) = x["run"].as_str() else {
        return true;
    };
    let Ok(r) = load(c, id) else { return false };
    let n = tasks
        .iter()
        .filter(|t| t["run"] == id && t["status"] == "active")
        .count() as i64;
    r["driving"] == true
        && r["deadline"].as_i64().is_some_and(|t| t > now())
        && n < r["parallelism"].as_i64().unwrap()
        && n + r["jobs"].as_i64().unwrap() < r["budget"].as_i64().unwrap()
}
pub fn expire(c: &Connection) -> Result<()> {
    let mut expired=c.prepare("SELECT data FROM records WHERE kind='run' AND json_extract(data,'$.driving')=1 AND json_extract(data,'$.deadline')<=?")?;
    let values = expired
        .query_map([now()], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for raw in values {
        let mut r: V = serde_json::from_str(&raw)?;
        reconcile(c, &mut r)?;
        save(c, &r, "scheduler", "Time limit reached")?
    }
    Ok(())
}
fn reconcile(c: &Connection, r: &mut V) -> Result<()> {
    let id = r["id"].as_str().unwrap().to_string();
    let mut items: Vec<_> = rows(c, Some("request"))?
        .into_iter()
        .filter(|x| x["run"] == id && x["status"] != "satisfied" && x["status"] != "cancelled")
        .collect();
    if r["status"] != "deleted" && r["goals"][0]["status"] != "open" {
        r["status"] = json!(if r["goals"][0]["status"] == "proved" {
            "proved"
        } else {
            "failed"
        });
        r["driving"] = json!(false)
    }
    if r["driving"] == true
        && (r["jobs"].as_i64().unwrap() >= r["budget"].as_i64().unwrap()
            || r["deadline"].as_i64().unwrap() <= now())
    {
        r["driving"] = json!(false);
        r["status"] = json!("paused")
    }
    for t in &mut items {
        if matches!(r["status"].as_str(), Some("failed" | "proved" | "deleted"))
            || !r["goals"]
                .as_array()
                .unwrap()
                .iter()
                .any(|g| g["id"] == t["goal"] && g["status"] == "open")
        {
            t["status"] = json!("cancelled");
            t["operation"] = V::Null;
        } else if r["driving"] != true && (t["status"] != "active" || r["stopped"] == true) {
            t["status"] = json!("paused");
            t["operation"] = V::Null;
            t["owner"] = V::Null;
        } else if r["driving"] == true && t["status"] == "paused" {
            t["status"] = json!("queued")
        }
        put(c, t)?;
    }
    if r["driving"] != true {
        return Ok(());
    }
    for g in r["goals"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|g| g["status"] == "open")
    {
        let review = g["candidate"].is_object();
        let mut context = json!({"statement":g["statement"],"requirement":r["requirement"],"context":g["context"],"formal":g["formal"],"notes":g["notes"],"evidence":r["evidence"],"candidate":g["candidate"]});
        let mut lemmas = vec![];
        for s in r["strategies"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|s| s["goal"] == g["id"])
        {
            for child in s["subgoals"].as_array().unwrap() {
                if let Some(found) = r["goals"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|x| x["id"] == *child && x["status"] == "proved")
                {
                    lemmas.push(json!({"statement":found["statement"],"proof":found["proof"]}))
                }
            }
        }
        context["lemmas"] = json!(lemmas);
        if let Some(prev) = items
            .iter_mut()
            .find(|x| x["goal"] == g["id"] && x["status"] != "cancelled")
        {
            prev["input"] = context;
            put(c, prev)?;
            continue;
        }
        let mut x = scheduler::execute(
            c,
            "operator",
            Action::Work {
                command: Work::New {
                    implement: None,
                    tags: vec![],
                    title: g["statement"].as_str().unwrap().into(),
                    priority: if review || g["depth"] != 0 {
                        "high"
                    } else {
                        "normal"
                    }
                    .into(),
                    depends_on: vec![],
                    frontier: None,
                    prompt: None,
                    prompt_body: None,
                    file: vec![],
                    files: V::Null,
                    deliverables: vec![],
                },
            },
        )?;
        x["task"] = json!(if review { "verify" } else { "prove" });
        x["run"] = json!(id);
        x["goal"] = g["id"].clone();
        x["input"] = context;
        x["exclude"] = g["candidate"]["author"].clone();
        put(c, &x)?;
    }
    Ok(())
}
pub fn complete(c: &Connection, t: &V) -> Result<()> {
    let mut r = load(c, t["run"].as_str().unwrap())?;
    let g = r["goals"]
        .as_array_mut()
        .unwrap()
        .iter_mut()
        .find(|g| g["id"] == t["goal"])
        .context("unknown goal")?;
    let actor = t["owner"].as_str().unwrap();
    ensure!(g["status"] == "open", "goal closed");
    if g["formal"].as_str().is_some_and(|x| !x.is_empty()) {
        // Only the service can produce this ephemeral certificate. It is consumed
        // in the same transaction as completion.
        ensure!(
            c.execute(
                "DELETE FROM certificates WHERE request=? AND result=? AND proposition=?",
                (t["id"].as_str(), t["result"].as_str(), g["formal"].as_str())
            )? == 1,
            "kernel verification required"
        );
        g["proof"] = json!({"via":"lean","author":actor,"referees":["Lean kernel"],"text":t["result"],"lean":t["result"]});
        g["trust"] = json!("formal");
        g["status"] = json!("proved");
    } else if t["task"] == "verify" {
        let text = t["result"].as_str().unwrap();
        let verdict = text.split_whitespace().next().unwrap_or("");
        ensure!(
            matches!(verdict, "ACCEPT" | "REJECT") && text.len() > verdict.len() + 1,
            "review must start with ACCEPT or REJECT followed by rationale"
        );
        ensure!(
            g["candidate"]["author"] != actor,
            "different reviewer required"
        );
        let mut candidate = g["candidate"].take();
        g["notes"]
            .as_array_mut()
            .unwrap()
            .push(json!({"kind":"review","model":actor,"text":text}));
        if verdict == "ACCEPT" {
            candidate["referees"] = json!([actor]);
            g["proof"] = candidate;
            g["status"] = json!("proved");
            g["trust"] = json!("reviewed");
        } else {
            g["last_proof"] = candidate["text"].clone()
        }
    } else {
        g["direct_attempts"] = json!(g["direct_attempts"].as_u64().unwrap() + 1);
        g["candidate"] = json!({"kind":"proof","author":actor,"text":t["result"],"attempt":t["id"],"referees":[]});
    }
    if g["status"] == "proved" {
        use sha2::{Digest, Sha256};
        let key = json!([
            g["statement"],
            g["context"],
            g["formal"],
            t["input"]["requirement"],
            t["input"]["evidence"]
        ]);
        let digest = format!("library:{:x}", Sha256::digest(key.to_string()));
        let entry = json!({"id":digest,"kind":"library","statement":g["statement"],"formal":g["formal"],"context":g["context"],"trust":g["trust"],"proof":g["proof"],"run":t["run"],"goal":g["id"],"updated":now()});
        put(c, &entry)?;
    }
    r["jobs"] = json!(r["jobs"].as_i64().unwrap() + 1);
    reconcile(c, &mut r)?;
    save(c, &r, actor, &format!("{} completed", t["id"]))
}
fn command(c: &Connection, actor: &str, id: &str, b: &V) -> Result<V> {
    let mut r = load(c, id)?;
    ensure!(
        actor == "operator" || r["owner"] == actor,
        "operator or run owner required"
    );
    let op = b["op"].as_str().context("operation required")?;
    match op {
        "start" => {
            ensure!(
                !matches!(r["status"].as_str(), Some("proved" | "running")),
                "run cannot start"
            );
            r["driving"] = json!(true);
            r["stopped"] = json!(false);
            r["status"] = json!("running");
            r["budget"] = json!(
                r["jobs"].as_i64().unwrap()
                    + b["max_jobs"].as_i64().unwrap_or(100).clamp(1, 100000)
            );
            r["deadline"] =
                json!(now() + 60 * b["max_minutes"].as_i64().unwrap_or(60).clamp(1, 100000));
        }
        "pause" | "stop" => {
            r["driving"] = json!(false);
            r["stopped"] = json!(op == "stop");
            r["status"] = json!("paused")
        }
        "delete" => {
            ensure!(r["driving"] != true, "stop first");
            r["status"] = json!("deleted");
            r["stopped"] = json!(true)
        }
        _ => {
            let i = r["goals"]
                .as_array()
                .unwrap()
                .iter()
                .position(|g| g["id"] == b["goal"])
                .context("unknown goal")?;
            ensure!(r["goals"][i]["status"] != "proved", "goal already settled");
            match op {
                "hint" => {
                    let text = b["text"].as_str().context("hint required")?;
                    r["goals"][i]["notes"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!({"kind":"hint","text":text}))
                }
                "set" => {
                    r["goals"][i]["difficulty"] = json!(
                        b["difficulty"]
                            .as_i64()
                            .context("difficulty required")?
                            .clamp(1, 10)
                    )
                }
                "reopen" => {
                    r["goals"][i]["status"] = json!("open");
                    r["goals"][i]["direct_attempts"] = json!(0)
                }
                "abandon" => r["goals"][i]["status"] = json!("dead"),
                "add_strategy" => {
                    let sid = format!("s{}", r["strategies"].as_array().unwrap().len() + 1);
                    let depth = r["goals"][i]["depth"].as_i64().unwrap() + 1;
                    let mut ids = vec![];
                    for sub in b["subgoals"].as_array().context("missing subgoals")? {
                        let child = format!("g{}", r["goals"].as_array().unwrap().len() + 1);
                        r["goals"]
                            .as_array_mut()
                            .unwrap()
                            .push(goal(child.clone(), sub, depth)?);
                        ids.push(child)
                    }
                    ensure!(!ids.is_empty(), "provide a subgoal");
                    r["strategies"].as_array_mut().unwrap().push(json!({"id":sid,"goal":b["goal"],"title":b["title"],"subgoals":ids,"glue":b["glue"],"author":actor,"status":"open","glue_status":"pending"}));
                    r["goals"][i]["strategies"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!(sid));
                }
                _ => bail!("unknown command"),
            }
        }
    }
    reconcile(c, &mut r)?;
    save(c, &r, actor, op)?;
    Ok(json!({"run":id,"status":r["status"]}))
}
fn attempt(t: &V) -> V {
    json!({"id":t["id"],"node":t["goal"],"title":t["title"],"kind":t["task"],"started":t["started"].as_i64().unwrap_or(0),"status":match t["status"].as_str(){Some("active")=>"running",Some("satisfied")=>"done",_=>"queued"},"model":t["owner"].as_str().unwrap_or("available agent"),"summary":t["result"],"result":t["result"],"given":[],"left":[],"transcript":[]})
}
fn report(r: &V) -> V {
    let mut md = format!(
        "# {}\n\nStatus {}\n",
        r["statement"].as_str().unwrap(),
        r["status"].as_str().unwrap()
    );
    for g in r["goals"].as_array().unwrap() {
        md.push_str(&format!(
            "\n## {}\n\n{}\n",
            g["statement"].as_str().unwrap(),
            g["proof"]["text"]
                .as_str()
                .or(g["candidate"]["text"].as_str())
                .unwrap_or("Open")
        ))
    }
    json!({"markdown":md})
}
pub fn execute(c: &Connection, actor: &str, a: Run) -> Result<V> {
    match a {
        Run::List => {
            let p = access::Policy::load(c, actor)?;
            let mut data = list(c)?;
            data.as_array_mut()
                .unwrap()
                .retain(|v| p.can(v["id"].as_str().unwrap()));
            Ok(data)
        }
        Run::New { .. } => create(c, actor, &serde_json::to_value(a)?),
        Run::Show { id } => load(c, &id),
        Run::Report { id } => Ok(report(&load(c, &id)?)),
        _ => {
            let b = serde_json::to_value(a)?;
            command(c, actor, b["id"].as_str().unwrap(), &b)
        }
    }
}
pub fn http(c: &Connection, method: &str, url: &url::Url, mut b: V) -> Result<V> {
    let path = url.path().split('/').skip(2).collect::<Vec<_>>();
    let q: std::collections::HashMap<_, _> = url.query_pairs().into_owned().collect();
    match (method, path.as_slice()) {
        ("GET", ["capacity"]) => {
            Ok(json!({"workers":scheduler::limits(c)?["compute"],"max_streams":1024}))
        }
        ("GET", ["models"]) => Ok(json!([])),
        ("GET", ["runs"]) => list(c),
        ("POST", ["runs"]) => create(c, "operator", &b),
        ("POST", ["runs", id, op @ ("command" | "start" | "delete")]) => {
            if *op != "command" {
                b["op"] = json!(op)
            }
            command(c, "operator", id, &b)
        }
        ("GET", ["runs", id, "report"]) => Ok(report(&load(c, id)?)),
        ("GET", ["attempts", id]) => {
            let t = get(c, &canonical(id)?)?;
            ensure!(t["kind"] == "request", "unknown attempt");
            Ok(attempt(&t))
        }
        ("GET", ["runs", id, "attempts"]) => Ok(json!(
            scheduler::pending(c)?
                .iter()
                .filter(|t| t["run"] == *id
                    && t["started"].is_number()
                    && q.get("node").is_none_or(|n| t["goal"] == *n))
                .map(attempt)
                .collect::<Vec<_>>()
        )),
        ("GET", ["runs", id]) => {
            let r = load(c, id)?;
            let after = q.get("after").and_then(|v| v.parse().ok()).unwrap_or(0);
            let tasks = scheduler::pending(c)?;
            let by_status = |s: &str| {
                tasks
                    .iter()
                    .filter(|t| t["run"] == *id && t["status"] == s)
                    .map(attempt)
                    .collect::<Vec<_>>()
            };
            let events = history(c, id)?
                .into_iter()
                .filter(|x| x["seq"].as_i64().unwrap() > after)
                .collect::<Vec<_>>();
            Ok(
                json!({"run":r,"goals":r["goals"],"root":"g1","strategies":r["strategies"],"models":[],"limits":{"max_jobs":100,"max_minutes":60,"max_direct_attempts":100,"max_expansions":10,"max_depth":10},"events":events,"now":now(),"running":by_status("active"),"pending":by_status("queued")}),
            )
        }
        _ => bail!("unknown run operation"),
    }
}

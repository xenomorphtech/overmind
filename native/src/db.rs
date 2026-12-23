use super::*;
use rusqlite::{Connection, OptionalExtension, params};
use sha2::{Digest, Sha256};

pub fn schema(c: &Connection) -> Result<()> {
    c.execute_batch(
        "PRAGMA journal_mode=WAL;
 CREATE TABLE IF NOT EXISTS client_credentials(actor TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL);
 CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY,kind TEXT,data TEXT);
 CREATE TABLE IF NOT EXISTS objects(hash TEXT PRIMARY KEY,body TEXT);
 CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,entity TEXT,body TEXT);
 CREATE INDEX IF NOT EXISTS entity_events ON events(entity,id);
 CREATE TABLE IF NOT EXISTS subs(actor TEXT,topic TEXT,PRIMARY KEY(actor,topic));
 CREATE TABLE IF NOT EXISTS inbox(actor TEXT,event INTEGER,PRIMARY KEY(actor,event));
 CREATE TABLE IF NOT EXISTS traffic(provider TEXT,started INTEGER);
 CREATE INDEX IF NOT EXISTS recent ON traffic(provider,started);
 CREATE TABLE IF NOT EXISTS tokens(provider TEXT,started INTEGER,amount INTEGER);",
    )?;
    c.execute_batch(record::SCHEMA)?;
    Ok(())
}
pub fn canonical(id: &str) -> Result<String> {
    let id = id.to_ascii_uppercase();
    let n = id
        .find(|c: char| c.is_ascii_digit())
        .context("expected an entity ID")?;
    ensure!(
        matches!(&id[..n], "T" | "F" | "C" | "B" | "TH" | "R" | "G"),
        "unknown ID type"
    );
    ensure!(id[n..].bytes().all(|x| x.is_ascii_digit()), "invalid ID");
    Ok(format!("{}{:03}", &id[..n], id[n..].parse::<u32>()?))
}
pub fn allocate(c: &Connection, prefix: &str, kind: &str) -> Result<String> {
    let start = (prefix.len() + 1) as i64;
    let next: i64 = c.query_row(
        "SELECT max(count(*), coalesce(max(CASE WHEN id GLOB ?1 || '[0-9]*' THEN CAST(substr(id, ?2) AS INTEGER) END), 0)) + 1 FROM records WHERE kind=?3",
        params![prefix, start, kind],
        |r| r.get(0),
    )?;
    Ok(format!("{prefix}{next:03}"))
}
pub fn get(c: &Connection, id: &str) -> Result<V> {
    let raw: String = c
        .query_row("SELECT data FROM records WHERE id=?", [id], |r| r.get(0))
        .optional()?
        .with_context(|| format!("unknown ID {id}"))?;
    Ok(serde_json::from_str(&raw)?)
}
pub fn put(c: &Connection, v: &V) -> Result<()> {
    c.execute(
        "INSERT OR REPLACE INTO records VALUES(?,?,?)",
        params![v["id"].as_str(), v["kind"].as_str(), v.to_string()],
    )?;
    Ok(())
}
pub fn rows(c: &Connection, kind: Option<&str>) -> Result<Vec<V>> {
    let mut stmt=c.prepare("SELECT data FROM records WHERE (?1 IS NULL OR kind=?1) AND kind!='config' ORDER BY rowid DESC")?;
    let mut data = vec![];
    for r in stmt.query_map([kind], |r| r.get::<_, String>(0))? {
        data.push(serde_json::from_str(&r?)?)
    }
    Ok(data)
}
pub fn history(c: &Connection, id: &str) -> Result<Vec<V>> {
    ensure!(!id.is_empty(), "missing ID");
    let mut stmt = c.prepare("SELECT body FROM events WHERE entity=? ORDER BY id")?;
    let mut data = vec![];
    for r in stmt.query_map([id], |r| r.get::<_, String>(0))? {
        data.push(serde_json::from_str(&r?)?)
    }
    Ok(data)
}
pub fn emit(
    c: &Connection,
    actor: &str,
    entity: &str,
    topic: &str,
    to: Option<&str>,
    mut event: V,
) -> Result<V> {
    c.execute("INSERT INTO events(entity) VALUES(?)", [entity])?;
    let seq = c.last_insert_rowid();
    event["seq"] = json!(seq);
    event["actor"] = json!(actor);
    event["created"] = json!(now());
    event["topic"] = json!(topic);
    c.execute(
        "UPDATE events SET body=? WHERE id=?",
        params![event.to_string(), seq],
    )?;
    if let Some(name) = to {
        c.execute("INSERT INTO inbox VALUES(?,?)", params![name, seq])?;
    } else {
        let wildcard = if topic.starts_with("frontier:") {
            "frontier:*"
        } else {
            topic
        };
        c.execute(
            "INSERT OR IGNORE INTO inbox SELECT actor,? FROM subs WHERE topic IN (?,?)",
            params![seq, topic, wildcard],
        )?;
        // A graph event may match several subscriptions. The delivery key
        // (recipient, sequence) coalesces the overlap within this transaction.
        for id in [
            Some(entity),
            event["target"].as_str(),
            event["experiment"].as_str(),
        ]
        .into_iter()
        .flatten()
        .filter(|id| !id.is_empty())
        {
            c.execute(
                "INSERT OR IGNORE INTO inbox
              SELECT actor,?1 FROM subs JOIN records ON records.id=?2
              WHERE topic=kind||':'||records.id
              OR (topic='breakthroughs' AND kind='breakthrough')
              OR topic IN (SELECT 'technique:'||value FROM json_each(data,'$.techniques')
                          UNION ALL SELECT 'domain:'||value FROM json_each(data,'$.domains')
                          UNION ALL SELECT 'object:'||value FROM json_each(data,'$.objects'))",
                (seq, id),
            )?;
        }
    }
    Ok(event)
}

pub fn connect(c: &Connection, source: &str, relation: &str, target: &str) -> Result<V> {
    ensure!(name(relation) && source != target, "invalid relationship");
    let edge = json!({"source":source,"relation":relation,"target":target});
    for k in [source, target] {
        let mut v = get(c, k)?;
        let mut links = v["links"].as_array().cloned().unwrap_or_default();
        if !links.contains(&edge) {
            links.push(edge.clone());
            v["links"] = json!(links);
            put(c, &v)?;
        }
    }
    Ok(edge)
}
pub fn inbox(c: &Connection, actor: &str, after: i64) -> Result<V> {
    let policy = access::Policy::load(c, actor)?;
    let mut stmt=c.prepare("SELECT id,body,entity FROM inbox JOIN events ON event=id WHERE actor=? AND event>? ORDER BY event")?;
    let mut out = vec![];
    for r in stmt.query_map((actor, after), |r| {
        Ok((
            r.get::<_, i64>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
        ))
    })? {
        let (id, body, entity) = r?;
        let mut event: V = serde_json::from_str(&body)?;
        if !policy.event(&entity, &event) {
            continue;
        }
        policy.clean_event(&mut event);
        out.push(json!({"id":id,"event":event}));
        if out.len() == 50 {
            break;
        }
    }
    Ok(json!(out))
}
pub fn name(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}
fn topic(s: &str) -> Result<String> {
    if matches!(s, "work" | "frontier:*" | "breakthroughs") {
        return Ok(s.into());
    }
    let (kind, key) = s
        .split_once(':')
        .context("try frontier:F001, frontier:*, experiment:T001, work or topic:NAME")?;
    if matches!(kind, "topic" | "technique" | "domain" | "object") && name(key) {
        return Ok(s.into());
    }
    let id = canonical(key)?;
    if matches!(
        kind,
        "run" | "theorem" | "conjecture" | "breakthrough" | "request"
    ) && id.starts_with(match kind {
        "run" => "G",
        "theorem" => "TH",
        "conjecture" => "C",
        "breakthrough" => "B",
        _ => "R",
    }) {
        return Ok(format!("{kind}:{id}"));
    }
    ensure!(
        (kind == "frontier" && id.starts_with('F'))
            || (kind == "experiment" && id.starts_with('T') && !id.starts_with("TH")),
        "invalid topic"
    );
    Ok(format!("{kind}:{id}"))
}
pub(crate) fn valid_filename(key: &str) -> bool {
    key.len() <= 120 && !key.contains(['/', '\\']) && !matches!(key, "." | ".." | "")
}
pub(crate) fn store(c: &Connection, body: &str) -> Result<String> {
    ensure!(
        !body.trim().is_empty() && body.len() <= 500000,
        "artifact size must be 1–500000 bytes"
    );
    let digest = format!("{:x}", Sha256::digest(body));
    c.execute("INSERT OR IGNORE INTO objects VALUES(?,?)", (&digest, body))?;
    Ok(digest)
}
pub fn own(c: &Connection, id: &str, actor: &str) -> Result<V> {
    let v = get(c, &canonical(id)?)?;
    ensure!(
        v["kind"] == "experiment" && (v["owner"] == actor || actor == "operator"),
        "use your own experiment"
    );
    Ok(v)
}
fn experiment(c: &Connection, actor: &str, op: Experiment) -> Result<V> {
    let mut v = match op {
        Experiment::New { tags } => {
            json!({"id":allocate(c,"T","experiment")?,"kind":"experiment","owner":actor,"tags":access::labels(&tags)?,"status":"reserved","files":{}})
        }
        Experiment::Show { id } => {
            let record = get(c, &canonical(&id)?)?;
            ensure!(record["kind"] == "experiment", "expected an experiment");
            return Ok(record);
        }
        Experiment::Register {
            id,
            description,
            files,
            ..
        } => {
            let mut v = own(c, &id, actor)?;
            let map = files.as_object().context("expected files")?;
            ensure!(map.len() <= 32, "too many files");
            v["files"] = json!({});
            for (key, body) in map {
                ensure!(valid_filename(key), "invalid filename");
                v["files"][key] = json!(store(c, body.as_str().context("expected text")?)?)
            }
            v["sha256"] = json!(store(c, &description)?);
            v["title"] = json!(description.chars().take(160).collect::<String>());
            v["status"] = json!("unreviewed");
            v
        }
    };
    let id = v["id"].as_str().unwrap().to_owned();
    let e = emit(
        c,
        actor,
        &id,
        &format!("experiment:{id}"),
        None,
        json!({"experiment":id,"status":v["status"],"sha256":v["sha256"],"files":v["files"]}),
    )?;
    v["revision"] = e["seq"].clone();
    v["updated"] = e["created"].clone();
    put(c, &v)?;
    Ok(v)
}
pub fn execute(c: &Connection, actor: &str, peers: &[String], a: Action) -> Result<V> {
    use Action::*;
    let policy = access::Policy::load(c, actor)?;
    policy.authorize(c, &a)?;
    match a {
        Provision {
            agent,
            model,
            fingerprint,
        } => {
            ensure!(actor == "operator", "operator only");
            ensure!(
                name(&agent) && agent != "operator",
                "invalid or reserved agent name"
            );
            ensure!(
                fingerprint.len() == 64 && fingerprint.bytes().all(|b| b.is_ascii_hexdigit()),
                "invalid credential fingerprint"
            );
            ensure!(
                c.execute(
                    "INSERT OR IGNORE INTO agents(actor,model) VALUES(?1,?1)",
                    [&agent]
                )? == 1,
                "agent already exists"
            );
            access::set(c, &model, Some(&agent), &V::Null)?;
            c.execute(
                "INSERT INTO client_credentials VALUES(?,?)",
                [&agent, &fingerprint],
            )?;
            Ok(json!({"actor":agent,"model":model}))
        }
        Models => {
            ensure!(actor == "operator", "operator only");
            access::settings(c)
        }
        Model { agent, model, tags } => {
            ensure!(actor == "operator", "operator only");
            let value = match tags.as_deref() {
                Some("all") => json!("all"),
                Some(s) => json!(s.split(',').collect::<Vec<_>>()),
                None => V::Null,
            };
            access::set(c, &model, agent.as_deref(), &value)?;
            access::settings(c)
        }
        Whoami => {
            let mut info = policy.info();
            info["actor"] = json!(actor);
            info["peers"] = json!(peers);
            let mut after = 0;
            let mut count = 0;
            loop {
                let page = inbox(c, actor, after)?;
                let rows = page.as_array().unwrap();
                count += rows.len();
                if rows.len() < 50 {
                    break;
                }
                after = rows.last().unwrap()["id"].as_i64().unwrap();
            }
            info["pending"] = json!(count);
            Ok(info)
        }
        Send { to, text, tags } => {
            ensure!(peers.contains(&to), "unknown recipient");
            ensure!(
                !text.trim().is_empty() && text.len() <= 8192,
                "invalid message"
            );
            emit(
                c,
                actor,
                "",
                "direct",
                Some(&to),
                json!({"to":to,"text":text,"tags":access::labels(&tags)?}),
            )
        }
        Publish {
            topic: t,
            text,
            tags,
        } => {
            ensure!(
                t.starts_with("topic:") && text.len() <= 8192 && !text.trim().is_empty(),
                "use topic:NAME and a message"
            );
            emit(
                c,
                actor,
                "",
                &topic(&t)?,
                None,
                json!({"text":text,"tags":access::labels(&tags)?}),
            )
        }
        Subscribe { topic: t } => {
            let t = topic(&t)?;
            c.execute("INSERT OR IGNORE INTO subs VALUES(?,?)", (actor, &t))?;
            Ok(json!({"subscribed":t}))
        }
        Unsubscribe { topic: t } => {
            let t = topic(&t)?;
            c.execute("DELETE FROM subs WHERE actor=? AND topic=?", (actor, &t))?;
            Ok(json!({"unsubscribed":t}))
        }
        Subscriptions => {
            let mut s = c.prepare("SELECT topic FROM subs WHERE actor=? ORDER BY topic")?;
            Ok(json!(
                s.query_map([actor], |r| r.get::<_, String>(0))?
                    .collect::<rusqlite::Result<Vec<_>>>()?
            ))
        }
        Notifications { after } | Wait { after, .. } => inbox(c, actor, after),
        Ack { id } => Ok(
            json!({"acknowledged":c.execute("DELETE FROM inbox WHERE actor=? AND event=?",(actor,id))?==1,"id":id}),
        ),
        Quota { report } => quota::store(c, actor, &report),
        Experiment { command } => experiment(c, actor, command),
        Frontier { command } => frontier::execute(c, actor, &policy, command),
        Read { digest } => Ok(
            json!({"text":c.query_row("SELECT body FROM objects WHERE hash=?",[digest],|r|r.get::<_,String>(0))?}),
        ),
        Show { id } => {
            let path = id.trim_matches('/').split('/').collect::<Vec<_>>();
            let mut entity = get(c, &canonical(path.last().unwrap())?)?;
            policy.clean(&mut entity);
            if entity["kind"] == "frontier" && !policy.all() {
                entity = frontier::filtered(c, &policy, entity)?;
            }
            let ok = match path.as_slice() {
                [_] => true,
                [ns, _] => format!("{}s", entity["kind"].as_str().unwrap()) == *ns,
                ["related", source, _] => {
                    let key = canonical(source)?;
                    entity["links"].as_array().is_some_and(|links| {
                        links.iter().any(|l| {
                            entity["id"] != key && (l["target"] == key || l["source"] == key)
                        })
                    })
                }
                [ns @ ("techniques" | "domains" | "objects"), label, _] => entity[*ns]
                    .as_array()
                    .is_some_and(|items| items.contains(&json!(label))),
                _ => false,
            };
            ensure!(ok, "unknown virtual path");
            Ok(entity)
        }
        History { id } => {
            let id = canonical(&id)?;
            Ok(json!(frontier::visible_events(c, &policy, &id)?))
        }
        Entity { kind, title, tags } => {
            let prefix = match kind.as_str() {
                "theorem" => "TH",
                "breakthrough" => "B",
                "conjecture" => "C",
                _ => bail!("expected theorem, conjecture or breakthrough"),
            };
            let id = allocate(c, prefix, &kind)?;
            let v = json!({"kind":kind,"title":title,"tags":access::labels(&tags)?,"id":id,"owner":actor,"status":"open"});
            put(c, &v)?;
            emit(c, actor, &id, &format!("{kind}:{id}"), None, v.clone())?;
            Ok(v)
        }
        Tag {
            id,
            tags,
            technique,
            domain,
            object,
        } => {
            let id = canonical(&id)?;
            let mut v = get(c, &id)?;
            if let Some(tags) = tags {
                ensure!(
                    actor == "operator"
                        || v["creator"] == actor
                        || (v["kind"] != "request" && v["owner"] == actor),
                    "creator or operator required"
                );
                v["tags"] = json!(access::labels(&tags)?);
                if v["kind"] == "frontier" {
                    v["updated"] = json!(now());
                }
            }
            for (key, raw) in [
                ("techniques", technique),
                ("domains", domain),
                ("objects", object),
            ] {
                if let Some(raw) = raw {
                    let mut labels = v[key].as_array().cloned().unwrap_or_default();
                    for label in raw.split(',') {
                        ensure!(name(label), "invalid label");
                        if !labels.contains(&json!(label)) {
                            labels.push(json!(label))
                        }
                    }
                    v[key] = json!(labels)
                }
            }
            put(c, &v)?;
            let mut event = json!({"op":"tag","entity":id});
            if v["kind"] == "frontier" {
                event["frontier"] = json!("tags");
                event["tags"] = v["tags"].clone();
            }
            let saved = emit(
                c,
                actor,
                &id,
                &format!("{}:{id}", v["kind"].as_str().unwrap()),
                None,
                event,
            )?;
            if v["kind"] == "frontier" {
                v["version"] = saved["seq"].clone();
                put(c, &v)?;
            }
            Ok(v)
        }
        Link {
            id,
            relation,
            target,
        } => {
            let id = canonical(&id)?;
            let target = canonical(&target)?;
            let edge = connect(c, &id, &relation, &target)?;
            emit(c, actor, &id, "graph", None, edge)
        }
        Search {
            query,
            kind,
            technique,
            domain,
            object,
            related,
        } => {
            let related = related.as_deref().map(canonical).transpose()?;
            let mut out = vec![];
            for mut v in rows(c, kind.as_deref())? {
                if !policy.can(v["id"].as_str().unwrap()) {
                    continue;
                }
                policy.clean(&mut v);
                if v["kind"] == "frontier" && !policy.all() {
                    v = frontier::filtered(c, &policy, v)?;
                }

                if !v.to_string().to_lowercase().contains(&query.to_lowercase()) {
                    continue;
                }
                if let Some(k) = &related
                    && !v["links"].as_array().is_some_and(|a| {
                        a.iter()
                            .any(|e| v["id"] != *k && (e["source"] == *k || e["target"] == *k))
                    })
                {
                    continue;
                }
                if [
                    ("techniques", &technique),
                    ("domains", &domain),
                    ("objects", &object),
                ]
                .iter()
                .all(|(field, x)| {
                    x.as_ref().is_none_or(|s| {
                        s.split(',')
                            .all(|l| v[*field].as_array().is_some_and(|a| a.contains(&json!(l))))
                    })
                }) {
                    out.push(v)
                }
            }
            Ok(json!(out))
        }
        Library { query } => Ok(json!(
            rows(c, Some("library"))?
                .into_iter()
                .filter(|v| v["status"] != "open") // only attempts so far
                .filter(|v| policy.can(v["id"].as_str().unwrap()))
                .filter(|v| v.to_string().to_lowercase().contains(&query.to_lowercase()))
                .collect::<Vec<_>>()
        )),
        Action::Run { command } => runs::execute(c, actor, command),
        other => scheduler::execute(c, actor, other),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn allocate_skips_gaps() {
        let c = Connection::open_in_memory().unwrap();
        schema(&c).unwrap();
        assert_eq!(allocate(&c, "T", "experiment").unwrap(), "T001");
        put(&c, &json!({"id":"T007","kind":"experiment"})).unwrap();
        put(&c, &json!({"id":"T251","kind":"experiment"})).unwrap();
        assert_eq!(allocate(&c, "T", "experiment").unwrap(), "T252");
        put(&c, &json!({"id":"TH141","kind":"theorem"})).unwrap();
        assert_eq!(allocate(&c, "TH", "theorem").unwrap(), "TH142");
    }
}

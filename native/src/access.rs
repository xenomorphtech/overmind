// Credentials authenticate agent identities. Only the operator can change
// their model bindings or the model-wide visibility policy.
use super::*;
use rusqlite::{Connection, OptionalExtension};
use std::collections::{BTreeMap, BTreeSet, HashSet};

pub fn schema(c: &Connection, peers: &[String]) -> Result<()> {
    c.execute_batch("CREATE TABLE IF NOT EXISTS agents(actor TEXT PRIMARY KEY,model TEXT NOT NULL);
                     CREATE TABLE IF NOT EXISTS model_policy(model TEXT PRIMARY KEY,tags TEXT NOT NULL);")?;
    for peer in peers.iter().filter(|p| p.as_str() != "operator") {
        c.execute("INSERT OR IGNORE INTO agents VALUES(?1,?1)", [peer])?;
    }
    Ok(())
}
pub fn labels(tags: &[String]) -> Result<Vec<String>> {
    let mut out = BTreeSet::new();
    for raw in tags {
        let s = raw.trim().to_ascii_lowercase();
        ensure!(
            db::name(&s),
            "tags must contain 1–64 letters, digits, dashes or underscores"
        );
        out.insert(s);
    }
    ensure!(out.len() <= 64, "maximum 64 tags");
    Ok(out.into_iter().collect())
}
pub fn settings(c: &Connection) -> Result<V> {
    let mut list = BTreeMap::new();
    let mut stmt=c.prepare("SELECT a.actor,a.model,p.tags FROM agents a LEFT JOIN model_policy p USING(model) ORDER BY a.actor")?;
    for row in stmt.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, Option<String>>(2)?,
        ))
    })? {
        let (agent, model, raw) = row?;
        let tags = raw
            .map(|s| serde_json::from_str::<V>(&s))
            .transpose()?
            .unwrap_or(json!("all"));
        let entry = list
            .entry(model.clone())
            .or_insert_with(|| json!({"model":model,"agents":[],"tags":tags}));
        entry["agents"].as_array_mut().unwrap().push(json!(agent));
    }
    Ok(json!(list.into_values().collect::<Vec<_>>()))
}
pub fn set(c: &Connection, model: &str, agent: Option<&str>, tags: &V) -> Result<()> {
    ensure!(
        !model.is_empty()
            && model.len() <= 150
            && model
                .chars()
                .all(|ch| ch.is_ascii_alphanumeric() || "-_:./".contains(ch)),
        "invalid model"
    );
    if let Some(agent) = agent {
        ensure!(
            c.execute("UPDATE agents SET model=? WHERE actor=?", (model, agent))? == 1,
            "unknown agent"
        );
    }
    let exists: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM agents WHERE model=?)",
        [model],
        |r| r.get(0),
    )?;
    ensure!(exists, "unknown model");
    if tags == "all" {
        c.execute("DELETE FROM model_policy WHERE model=?", [model])?;
    } else if !tags.is_null() {
        let tags = labels(&serde_json::from_value::<Vec<String>>(tags.clone())?)?;
        ensure!(
            !tags.is_empty(),
            "choose All tags or specify at least one tag"
        );
        c.execute(
            "INSERT OR REPLACE INTO model_policy VALUES(?,?)",
            (model, json!(tags).to_string()),
        )?;
    }
    Ok(())
}

pub struct Policy {
    pub model: String,
    actor: String,
    tags: Option<Vec<String>>,
    visible: HashSet<String>,
}
impl Policy {
    pub fn load(c: &Connection, actor: &str) -> Result<Self> {
        let mut p = Self {
            model: actor.to_owned(),
            actor: actor.to_owned(),
            tags: None,
            visible: HashSet::new(),
        };
        if actor == "operator" {
            return Ok(p);
        }
        let (model,tags):(String,Option<String>)=c.query_row("SELECT a.model,p.tags FROM agents a LEFT JOIN model_policy p USING(model) WHERE actor=?",[actor],|r|Ok((r.get(0)?,r.get(1)?)))?;
        p.model = model;
        let Some(tags) = tags else { return Ok(p) };
        p.tags = Some(serde_json::from_str(&tags)?);
        // Load only access metadata. Child work and library entries inherit
        // their parent policy, including after a change to that policy.
        let mut stmt=c.prepare("SELECT id,json_object('tags',json_extract(data,'$.tags'),'creator',coalesce(json_extract(data,'$.creator'),CASE WHEN kind!='request' THEN json_extract(data,'$.owner') END),'run',json_extract(data,'$.run'),'frontier',json_extract(data,'$.frontier'),'evidence',json_extract(data,'$.review.experiment'),'kind',kind) FROM records WHERE kind!='config'")?;
        let mut children = vec![];
        for row in stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))? {
            let (id, raw) = row?;
            let v: V = serde_json::from_str(&raw)?;
            if let Some(parent) = v["run"].as_str().or(v["frontier"].as_str()) {
                children.push((id, parent.to_owned(), v));
            } else if p.matches(&v["tags"], &v["creator"]) {
                p.visible.insert(id);
            }
        }
        for (id, parent, v) in children {
            // A review shows the experiment it checks.
            if p.visible.contains(&parent)
                && v["evidence"].as_str().is_none_or(|id| p.visible.contains(id))
                && (v["tags"].as_array().is_none_or(Vec::is_empty)
                    || p.matches(&v["tags"], &v["creator"]))
            {
                p.visible.insert(id);
            }
        }
        Ok(p)
    }
    pub fn all(&self) -> bool {
        self.tags.is_none()
    }
    fn matches(&self, labels: &V, creator: &V) -> bool {
        let Some(allowed) = &self.tags else {
            return true;
        };
        match labels.as_array() {
            Some(tags) if !tags.is_empty() => tags.iter().any(|v| allowed.iter().any(|a| v == a)),
            _ => creator == &self.actor,
        }
    }
    pub fn can(&self, id: &str) -> bool {
        self.all() || self.visible.contains(id)
    }
    pub fn event(&self, entity: &str, e: &V) -> bool {
        if self.all() {
            return true;
        }
        if entity.is_empty() {
            return self.matches(&e["tags"], &e["actor"]);
        }
        self.can(entity)
            && ["experiment", "source", "target", "request", "run"]
                .iter()
                .all(|k| e[*k].as_str().is_none_or(|id| self.can(id)))
    }
    // Global leader changes and comparisons can reveal hidden submissions.
    pub fn clean_event(&self, event: &mut V) {
        if !self.all() {
            for key in ["gained", "lost", "comparison"] {
                event.as_object_mut().unwrap().remove(key);
            }
        }
    }
    pub fn clean(&self, v: &mut V) {
        if self.all() {
            return;
        }
        if let Some(edges) = v["links"].as_array_mut() {
            edges.retain(|e| {
                ["target", "source"]
                    .iter()
                    .all(|k| e[*k].as_str().is_some_and(|id| self.can(id)))
            })
        }
        if let Some(deps) = v["depends_on"].as_array_mut() {
            deps.retain(|x| x.as_str().is_some_and(|id| self.can(id)))
        }
    }
    fn require(&self, raw: &str) -> Result<()> {
        let id = db::canonical(raw.trim_matches('/').rsplit('/').next().unwrap())?;
        ensure!(self.can(&id), "record unavailable");
        Ok(())
    }
    pub fn authorize(&self, c: &Connection, a: &Action) -> Result<()> {
        let args = serde_json::to_value(a)?;
        if let Some(raw) = args["tags"].as_array() {
            let labels = labels(&serde_json::from_value::<Vec<String>>(json!(raw))?)?;
            if let Some(allowed) = &self.tags {
                ensure!(
                    labels.iter().all(|l| allowed.contains(l)),
                    "tag outside model policy"
                )
            }
        }
        if self.all() {
            return Ok(());
        }
        for key in ["id", "key", "experiment", "related", "frontier"] {
            if let Some(k) = args[key].as_str() {
                self.require(k)?
            }
        }
        if let Action::Link { target, .. } = a {
            self.require(target)?
        }
        if let Action::Work {
            command: Work::New { depends_on, .. },
        } = a
        {
            for k in depends_on {
                self.require(k)?
            }
        }
        if let Action::Read { digest } = a {
            let mut q=c.prepare("SELECT DISTINCT entity FROM events WHERE json_extract(body,'$.sha256')=?1 OR EXISTS(SELECT 1 FROM json_each(body,'$.files') WHERE value=?1)")?;
            let mut found = false;
            for id in q.query_map([digest], |r| r.get::<_, String>(0))? {
                if self.can(&id?) {
                    found = true;
                    break;
                }
            }
            ensure!(found, "artifact unavailable");
        }
        if let Action::Ack { id } = a {
            let row: Option<(String, String)> = c
                .query_row(
                    "SELECT entity,body FROM events JOIN inbox ON id=event WHERE id=? AND actor=?",
                    (id, &self.actor),
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            if let Some((entity, raw)) = row {
                ensure!(
                    self.event(&entity, &serde_json::from_str(&raw)?),
                    "delivery unavailable"
                )
            }
        }
        Ok(())
    }
    pub fn info(&self) -> V {
        json!({"model":self.model,"tags":self.tags.as_ref().map_or(json!("all"),|v|json!(v))})
    }
}

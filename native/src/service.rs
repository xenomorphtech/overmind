use super::*;
use rusqlite::Connection;
use std::io::Write;
use std::{
    collections::BTreeMap,
    io::Read,
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    sync::{Arc, Mutex, mpsc},
    time::Instant,
};
use tiny_http::{Header, Request, Response, Server};
pub fn write_private(path: PathBuf, v: &V) -> Result<()> {
    fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)?
        .write_all(v.to_string().as_bytes())?;
    Ok(())
}
pub fn init(dir: PathBuf, mut agents: Vec<String>, port: u16) -> Result<()> {
    agents.push("operator".into());
    agents.sort();
    ensure!(
        port > 0 && agents.iter().all(|s| db::name(s)) && agents.windows(2).all(|a| a[0] != a[1]),
        "choose distinct names; operator is reserved"
    );
    fs::DirBuilder::new().mode(0o700).create(&dir)?;
    let mut users = BTreeMap::new();
    for name in agents {
        let token = profile::token()?;
        write_private(
            dir.join(format!("{name}.json")),
            &json!({"url":format!("http://127.0.0.1:{port}"),"token":token}),
        )?;
        users.insert(token, name);
    }
    write_private(
        dir.join("server.config"),
        &json!({"users":users,"port":port}),
    )?;
    println!(
        "Profiles ready. Start with overmind serve {}",
        dir.display()
    );
    Ok(())
}
struct Waiter {
    actor: String,
    after: i64,
    deadline: Instant,
}
enum Wake {
    Poll(Box<Request>, Waiter),
    Change,
}
struct State {
    users: BTreeMap<String, String>,
    operator_token: Option<String>,
    auth: Option<auth::UiAuth>,
    conn: Mutex<Connection>,
    wake: mpsc::Sender<Wake>,
    /// When each agent last called, last asked for work, and last asked for chats.
    seen: Mutex<BTreeMap<String, (i64, i64, i64)>>,
}
impl State {
    fn session_valid(&self, req: &Request) -> bool {
        let Some(ui_auth) = &self.auth else {
            return false;
        };
        let cookie = req
            .headers()
            .iter()
            .filter(|h| h.field.equiv("Cookie"))
            .find_map(|h| auth::extract_cookie(h.value.as_str(), auth::COOKIE));
        ui_auth.valid(cookie)
    }
    fn is_https(req: &Request) -> bool {
        req.headers().iter().any(|h| {
            h.field.equiv("X-Forwarded-Proto") && h.value.as_str().eq_ignore_ascii_case("https")
        })
    }
    fn client_ip(req: &Request) -> String {
        req.headers()
            .iter()
            .find(|h| h.field.equiv("X-Forwarded-For"))
            .and_then(|h| h.value.as_str().split(',').next())
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
            .or_else(|| req.remote_addr().map(|a| a.ip().to_string()))
            .unwrap_or_else(|| "unknown".into())
    }
    fn redirect(req: Request, location: &str, cookie: Option<&str>) {
        let mut response = Response::empty(303);
        response.add_header(Header::from_bytes("Location", location).unwrap());
        if let Some(c) = cookie {
            response.add_header(Header::from_bytes("Set-Cookie", c).unwrap());
        }
        for (k, v) in [
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ] {
            response.add_header(Header::from_bytes(k, v).unwrap());
        }
        let _ = req.respond(response);
    }
    fn process(&self, actor: &str, a: Action) -> Result<V> {
        let mut db = self.conn.lock().unwrap();
        // Formal checks can take seconds. Release the DB lock, then recheck the
        // lease after the kernel exits. Never trust a worker-supplied verdict.
        let mut certificate = None;
        if let Action::Run { command } = &a
            && matches!(command, runs::Run::New { .. })
        {
            drop(db);
            runs::vet_new(&serde_json::to_value(command)?)?;
            db = self.conn.lock().unwrap();
        }
        if let Action::Work {
            command: Work::Finish { id, result, .. },
        } = &a
        {
            access::Policy::load(&db, actor)?.authorize(&db, &a)?;
            let id = db::canonical(id)?;
            let t = db::get(&db, &id)?;
            let prop = t["input"]["formal"]
                .as_str()
                .filter(|_| runs::needs_kernel(&t, result));
            let reviews = t["review"].is_object();
            if prop.is_some() || reviews || t["chat"] == true || t["input"]["requirement"] == "poc" {
                ensure!(
                    t["status"] == "active"
                        && t["owner"] == actor
                        && t["until"].as_i64().unwrap_or(0) > now(),
                    "claim first"
                );
                let evidence = if reviews { review::evidence(&db, &t)? } else { V::Null };
                drop(db);
                let observed = if let Some(prop) = prop {
                    lean::check(prop, result)?;
                    Some(prop.to_owned())
                } else if t["chat"] == true {
                    chat::vet(result)?;
                    None
                } else if reviews {
                    review::observe(&t, result, &evidence)?.map(|v| v.to_string())
                } else {
                    runs::observe(&t, result)?.map(|v| v.to_string())
                };
                db = self.conn.lock().unwrap();
                ensure!(
                    db::get(&db, &id)?["version"] == t["version"],
                    "lease changed while verifying"
                );
                certificate = observed.map(|v| (id, result, v));
            }
        }
        let tx = db.transaction()?;
        if let Some(data) = certificate {
            tx.execute("INSERT INTO certificates VALUES(?,?,?)", data)?;
        }
        // Output arrives every second and notifies nobody.
        let recording = matches!(a, Action::Record { .. });
        let before = tx.total_changes();
        let mut peers = vec![];
        if matches!(a, Action::Whoami | Action::Send { .. }) {
            peers.extend(self.users.values().cloned());
            peers.extend(
                tx.prepare("SELECT actor FROM client_credentials ORDER BY actor")?
                    .query_map([], |row| row.get::<_, String>(0))?
                    .collect::<rusqlite::Result<Vec<_>>>()?,
            );
        }
        let mut v = db::execute(&tx, actor, &peers, a)?;
        if v.is_object()
            && (v["links"].is_array() || v["depends_on"].is_array() || v["kind"] == "frontier")
        {
            let p = access::Policy::load(&tx, actor)?;
            p.clean(&mut v);
            if !p.all() && v["kind"] == "frontier" && !v["entries"].is_array() {
                v = frontier::filtered(&tx, &p, v)?;
            }
        }
        let changed = before != tx.total_changes() && !recording;
        tx.commit()?;
        if changed {
            let _ = self.wake.send(Wake::Change);
        }
        Ok(v)
    }
    fn route(&self, r: &mut Request, park: &mut Option<Waiter>) -> Result<V> {
        let url = url::Url::parse(&format!("http://localhost{}", r.url()))?;
        let path = url.path();
        let method = r.method().as_str().to_string();
        let token = r
            .headers()
            .iter()
            .find_map(|h| {
                if h.field.equiv("Authorization") {
                    h.value.as_str().strip_prefix("Bearer ")
                } else if h.field.equiv("X-Overmind-Token") {
                    Some(h.value.as_str())
                } else {
                    None
                }
            })
            .unwrap_or("");
        let provisioned;
        let actor: &str = if !token.is_empty() && token != "native-session" {
            if let Some(actor) = self.users.get(token) {
                actor.as_str()
            } else {
                use rusqlite::OptionalExtension;
                provisioned = self
                    .conn
                    .lock()
                    .unwrap()
                    .query_row(
                        "SELECT actor FROM client_credentials WHERE fingerprint=?",
                        [profile::fingerprint(token)],
                        |row| row.get::<_, String>(0),
                    )
                    .optional()?
                    .context("unauthorized")?;
                &provisioned
            }
        } else if self.session_valid(r) && (method == "GET" || token == "native-session") {
            "operator"
        } else {
            bail!("unauthorized");
        };
        let mut body = json!({});
        if method == "POST" {
            ensure!(
                r.body_length().is_some_and(|n| n <= 2_000_000),
                "provide a body up to 2 MB"
            );
            body = serde_json::from_reader(r.as_reader().take(2_000_001))?;
            ensure!(body.is_object(), "expected JSON object");
        }
        if path == "/api/agent" && method == "POST" {
            let action = serde_json::from_value(body)?;
            // Asking for work or sending output shows that a worker is connected.
            let (works, chats) = match &action {
                Action::Record { .. } => (true, true),
                Action::Work {
                    command: Work::Claim { implementation, review, chat, .. },
                } => (!implementation && !review && !chat, *chat),
                _ => (false, false),
            };
            // Output shows only that whatever the worker does is still going on.
            let output = matches!(action, Action::Record { .. });
            {
                let mut seen = self.seen.lock().unwrap();
                let entry = seen.entry(actor.to_owned()).or_default();
                entry.0 = now();
                if works && (!output || entry.1 > 0) {
                    entry.1 = now()
                }
                if chats && (!output || entry.2 > 0) {
                    entry.2 = now()
                }
            }
            if let Action::Wait { timeout, after } = action {
                ensure!(timeout <= 60, "maximum timeout 60");
                *park = Some(Waiter {
                    actor: actor.to_owned(),
                    after,
                    deadline: Instant::now() + Duration::from_secs(timeout),
                });
                return Ok(V::Null);
            }
            return self.process(actor, action);
        }
        ensure!(actor == "operator", "operator required");
        match (method.as_str(), path) {
            (_, p)
                if p.starts_with("/api/runs")
                    || p.starts_with("/api/attempts/")
                    || matches!(p, "/api/models" | "/api/capacity") =>
            {
                if p == "/api/runs" && method == "POST" {
                    runs::vet_new(&body)?;
                }
                let mut db = self.conn.lock().unwrap();
                let tx = db.transaction()?;
                let v = runs::http(&tx, &method, &url, body)?;
                tx.commit()?;
                if method == "POST" {
                    let _ = self.wake.send(Wake::Change);
                }
                Ok(v)
            }
            ("GET", "/api/work") => {
                let db = self.conn.lock().unwrap();
                let mut v = scheduler::overview(&db)?;
                let seen = self.seen.lock().unwrap();
                let mut agents = vec![];
                for m in tree::list(&access::settings(&db)?) {
                    for a in tree::list(&m["agents"]) {
                        let (last, asked, chats) = seen
                            .get(a.as_str().unwrap_or_default())
                            .copied()
                            .unwrap_or_default();
                        agents.push(json!({"name":a,"model":m["model"],"seen":last,"waiting":asked > now() - 20,"chats":chats > now() - 20}));
                    }
                }
                v["agents"] = json!(agents);
                v["now"] = json!(now());
                Ok(v)
            }
            ("GET", p) if p.starts_with("/api/work/") && p.ends_with("/log") => {
                let after = url
                    .query_pairs()
                    .find(|(k, _)| k == "after")
                    .and_then(|(_, v)| v.parse().ok())
                    .unwrap_or(0);
                let id = p[10..p.len() - 4].into();
                self.process(actor, Action::Log { id, after })
            }
            ("POST", p) if p.starts_with("/api/work/") && p.ends_with("/cancel") => {
                let id = p[10..p.len() - 7].into();
                self.process(
                    actor,
                    Action::Work {
                        command: Work::Cancel { id },
                    },
                )
            }
            ("GET", p) if p.starts_with("/api/work/") => {
                self.process(actor, Action::Show { id: p[10..].into() })
            }
            ("POST", "/api/work") => self.process(
                actor,
                Action::Work {
                    command: Work::New {
                        implement: None,
                        tags: serde_json::from_value(
                            body.get("tags").cloned().unwrap_or(json!([])),
                        )?,
                        title: body["title"].as_str().context("title required")?.into(),
                        priority: body["priority"].as_str().unwrap_or("normal").into(),
                        depends_on: vec![],
                        frontier: None,
                        prompt: None,
                        prompt_body: body["prompt"].as_str().map(str::to_owned),
                        file: vec![],
                        files: body["files"].clone(),
                        deliverables: vec![],
                        model: body["model"].as_str().map(str::to_owned),
                        continues: body["continues"].as_str().map(str::to_owned),
                        chat: body["chat"] == true,
                    },
                },
            ),
            ("GET", "/api/settings/models") => access::settings(&self.conn.lock().unwrap()),
            ("POST", "/api/settings/models") => {
                let mut db = self.conn.lock().unwrap();
                let tx = db.transaction()?;
                for (model, tags) in body["updates"]
                    .as_object()
                    .context("provide model settings")?
                {
                    ensure!(!tags.is_null(), "provide all or a list");
                    access::set(&tx, model, None, tags)?;
                }
                let result = access::settings(&tx)?;
                tx.commit()?;
                let _ = self.wake.send(Wake::Change);
                Ok(result)
            }
            ("GET", "/api/settings/providers") => {
                let limits = scheduler::limits(&self.conn.lock().unwrap())?;
                Ok(limits["providers"]
                    .as_object()
                    .into_iter()
                    .flat_map(|m| m.keys())
                    .map(|k| json!({"provider":k}))
                    .collect())
            }
            ("GET", "/api/settings/limits") => scheduler::limits(&self.conn.lock().unwrap()),
            ("POST", "/api/settings/limits") => {
                scheduler::configure(&self.conn.lock().unwrap(), body)
            }
            ("POST", "/api/frontiers") => {
                if body["op"] == "tags" {
                    return self.process(
                        actor,
                        Action::Tag {
                            id: body["key"].as_str().context("frontier ID required")?.into(),
                            tags: Some(serde_json::from_value(body["tags"].clone())?),
                            domain: None,
                            object: None,
                            technique: None,
                        },
                    );
                }
                for k in ["value", "target", "metrics"] {
                    if body[k].is_object() {
                        body[k] = json!(body[k].to_string())
                    }
                }
                if body["op"] == "compare" && body["tier"].is_null() {
                    body["tier"] = json!("verified")
                }
                if body["op"] == "submit" && body["tier"].is_null() {
                    body["tier"] = json!("candidate")
                }
                self.process(
                    actor,
                    Action::Frontier {
                        command: serde_json::from_value(body)?,
                    },
                )
            }
            ("GET", p) if p.starts_with("/api/frontiers/") => self.process(
                actor,
                Action::Frontier {
                    command: Frontier::Show {
                        key: p[15..].into(),
                        at: None,
                    },
                },
            ),
            ("GET", p) if p.starts_with("/api/research/") => self.process(
                actor,
                Action::Read {
                    digest: p[14..].into(),
                },
            ),
            ("GET", "/api/research") => {
                let q: BTreeMap<_, _> = url.query_pairs().into_owned().collect();
                let mut items = vec![];
                for mut v in db::rows(&self.conn.lock().unwrap(), Some("experiment"))? {
                    v["summary"] = v["title"].as_str().map_or(v["id"].clone(), |s| json!(s));
                    v["created"] = v["updated"].clone();
                    v["run"] = v["owner"].clone();
                    v["path"] = v["id"].clone();
                    if v["status"] == "reserved" {
                        v["kind"] = json!("slot")
                    }
                    v["tags"] = json!(
                        ["techniques", "domains", "objects"]
                            .iter()
                            .filter_map(|k| v[*k].as_array())
                            .flatten()
                            .collect::<Vec<_>>()
                    );
                    if q.iter().all(|(k, s)| {
                        s.is_empty()
                            || match k.as_str() {
                                "kind" | "run" | "status" => v[k] == *s,
                                "tag" => v["tags"].as_array().unwrap().contains(&json!(s)),
                                "q" => v.to_string().to_lowercase().contains(&s.to_lowercase()),
                                "prefix" => v["path"].as_str().unwrap().starts_with(s),
                                _ => true,
                            }
                    }) {
                        items.push(v)
                    }
                }
                let n = q
                    .get("offset")
                    .and_then(|s| s.parse::<usize>().ok())
                    .unwrap_or(0);
                Ok(
                    json!({"more":items.len()>n.saturating_add(25),"items":items.into_iter().skip(n).take(25).collect::<Vec<_>>()}),
                )
            }
            _ => bail!("unsupported route"),
        }
    }
    fn handle(&self, mut req: Request) {
        let mut park = None;
        let parsed = url::Url::parse(&format!("http://localhost{}", req.url())).ok();
        let path = parsed
            .as_ref()
            .map(|u| u.path().to_owned())
            .unwrap_or_else(|| req.url().split('?').next().unwrap_or("/").to_owned());
        let suffix = parsed
            .as_ref()
            .and_then(|u| {
                u.query_pairs().find(|(k, _)| k == "catalog").map(|(_, v)| {
                    let clipped: String = v.chars().take(240).collect();
                    let encoded: String = url::form_urlencoded::Serializer::new(String::new())
                        .append_pair("catalog", &clipped)
                        .finish();
                    format!("?{encoded}")
                })
            })
            .unwrap_or_default();
        let method = req.method().as_str().to_owned();
        let secure = if Self::is_https(&req) { "; Secure" } else { "" };

        if path == "/logout" && method == "POST" {
            let clear = format!(
                "{}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0{secure}",
                auth::COOKIE
            );
            Self::redirect(req, "/login", Some(&clear));
            return;
        }
        if path == "/login" {
            let Some(ui_auth) = &self.auth else {
                Self::redirect(req, &format!("/{suffix}"), None);
                return;
            };
            let form = auth::LOGIN_PAGE
                .replace("action=\"/login\"", &format!("action=\"/login{suffix}\""));
            if method == "GET" {
                if self.session_valid(&req) {
                    Self::redirect(req, &format!("/{suffix}"), None);
                } else {
                    Self::respond(
                        req,
                        200,
                        "text/html; charset=utf-8",
                        form.replace("__ERROR__", "").into_bytes(),
                    );
                }
                return;
            }
            if method == "POST" {
                let mut raw = Vec::new();
                let _ = req.as_reader().take(4096).read_to_end(&mut raw);
                let password = url::form_urlencoded::parse(&raw)
                    .find(|(k, _)| k == "password")
                    .map(|(_, v)| v.into_owned())
                    .unwrap_or_default();
                let client = Self::client_ip(&req);
                match ui_auth.login(&password, self.operator_token.as_deref(), &client) {
                    Ok(Some(cookie)) => {
                        let header = format!(
                            "{}={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={}{secure}",
                            auth::COOKIE,
                            auth::SESSION_SECONDS
                        );
                        Self::redirect(req, &format!("/{suffix}"), Some(&header));
                    }
                    Ok(None) => {
                        Self::respond(
                            req,
                            401,
                            "text/html; charset=utf-8",
                            form.replace("__ERROR__", "Wrong password.").into_bytes(),
                        );
                    }
                    Err(msg) => {
                        Self::respond(
                            req,
                            429,
                            "text/html; charset=utf-8",
                            form.replace("__ERROR__", &msg).into_bytes(),
                        );
                    }
                }
                return;
            }
        }
        if path == "/" && self.auth.is_some() && !self.session_valid(&req) {
            Self::redirect(req, &format!("/login{suffix}"), None);
            return;
        }

        let (status, kind, data) = match path.as_str() {
            "/" => {
                let (tok, auth_flag) = if self.auth.is_some() {
                    ("native-session", "1")
                } else {
                    ("native", "")
                };
                (
                    200,
                    "text/html; charset=utf-8",
                    include_str!("../ui/ui.html")
                        .replace("__TOKEN__", tok)
                        .replace("__AUTH__", auth_flag)
                        .into_bytes(),
                )
            }
            "/overmind.webp" => (
                200,
                "image/webp",
                include_bytes!("../ui/overmind.webp").to_vec(),
            ),
            _ => {
                let (code, out) = match self.route(&mut req, &mut park) {
                    Ok(v) => (200, v),
                    Err(e) => {
                        let msg = format!("{e:#}");
                        (
                            if msg == "unauthorized" { 401 } else { 400 },
                            json!({"error":msg}),
                        )
                    }
                };
                (code, "application/json", out.to_string().into_bytes())
            }
        };
        if let Some(waiter) = park {
            let _ = self.wake.send(Wake::Poll(Box::new(req), waiter));
        } else {
            Self::respond(req, status, kind, data)
        }
    }
    // Waiting clients do not occupy request-handler threads. The inbox remains
    // the durable source, so a restart or failed socket write loses no events.
    fn deliver(&self, rx: mpsc::Receiver<Wake>) {
        let mut pending: Vec<(Request, Waiter)> = Vec::new();
        loop {
            let delay = pending
                .iter()
                .map(|(_, w)| w.deadline.saturating_duration_since(Instant::now()))
                .min()
                .unwrap_or(Duration::from_secs(60));
            let first = match rx.recv_timeout(delay) {
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
                Err(mpsc::RecvTimeoutError::Timeout) => None,
                Ok(e) => Some(e),
            };
            for event in first.into_iter().chain(rx.try_iter().take(1024)) {
                if let Wake::Poll(req, w) = event {
                    let req = *req;
                    if pending.len() < 2048 {
                        pending.push((req, w))
                    } else {
                        Self::respond(
                            req,
                            503,
                            "application/json",
                            br#"{"error":"too many waiting clients"}"#.to_vec(),
                        )
                    }
                }
            }
            let mut i = 0;
            while i < pending.len() {
                let w = &pending[i].1;
                let result = db::inbox(&self.conn.lock().unwrap(), &w.actor, w.after);
                let (code, msg) = match result {
                    Ok(v)
                        if v.as_array().is_some_and(Vec::is_empty)
                            && w.deadline > Instant::now() =>
                    {
                        i += 1;
                        continue;
                    }
                    Ok(v) => (200, v),
                    Err(e) => (500, json!({"error":e.to_string()})),
                };
                Self::respond(
                    pending.swap_remove(i).0,
                    code,
                    "application/json",
                    msg.to_string().into_bytes(),
                );
            }
        }
    }
    fn respond(req: Request, status: u16, kind: &str, data: Vec<u8>) {
        let mut response = Response::from_data(data).with_status_code(status);
        for (k, v) in [
            ("Content-Type", kind),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            (
                "Content-Security-Policy",
                "default-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'",
            ),
        ] {
            response.add_header(Header::from_bytes(k, v).unwrap());
        }
        let _ = req.respond(response);
    }
}
pub fn serve(dir: PathBuf) -> Result<()> {
    let cfg: V = serde_json::from_slice(&fs::read(dir.join("server.config"))?)?;
    let conn = Connection::open(dir.join("service.sqlite"))?;
    db::schema(&conn)?;
    conn.execute_batch(
        "CREATE TEMP TABLE certificates(request TEXT PRIMARY KEY, result TEXT, proposition TEXT)",
    )?;
    let users: BTreeMap<String, String> = serde_json::from_value(cfg["users"].clone())?;
    let operator_token = users
        .iter()
        .find_map(|(tok, name)| (name == "operator").then(|| tok.clone()));
    let ui_auth = auth::UiAuth::load(&dir)?;
    access::schema(&conn, &users.values().cloned().collect::<Vec<_>>())?;
    let (wake, rx) = mpsc::channel();
    let state = Arc::new(State {
        users,
        operator_token,
        auth: ui_auth,
        conn: Mutex::new(conn),
        wake,
        seen: Mutex::default(),
    });
    let server = Arc::new(
        Server::http(format!("127.0.0.1:{}", cfg["port"])).map_err(|e| anyhow::anyhow!("{e}"))?,
    );
    let delivery = state.clone();
    std::thread::spawn(move || delivery.deliver(rx));
    let timer = state.clone();
    std::thread::spawn(move || {
        loop {
            std::thread::sleep(Duration::from_secs(2));
            let mut db = timer.conn.lock().unwrap();
            let result = (|| -> Result<()> {
                let tx = db.transaction()?;
                runs::expire(&tx)?;
                tx.commit()?;
                Ok(())
            })();
            if let Err(e) = result {
                eprintln!("scheduler: {e}")
            }
        }
    });
    for _ in 0..32 {
        let s = server.clone();
        let shared = state.clone();
        std::thread::spawn(move || {
            for req in s.incoming_requests() {
                shared.handle(req)
            }
        });
    }
    loop {
        std::thread::park()
    }
}

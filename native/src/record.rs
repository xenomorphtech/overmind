// Records what workers produce while they work: prompts, thinking, answers, tool
// calls and errors. Each claim of a request has its own stream. Nothing here is
// ever deleted or rewritten.
use super::*;
use rusqlite::{Connection, OptionalExtension};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
    mpsc,
};

const KINDS: [&str; 10] = [
    "system", "prompt", "thinking", "text", "call", "output", "log", "notice", "error", "usage",
];
/// Characters per stored piece. Longer texts are split and joined by the reader.
const PIECE: usize = 50_000;

pub const SCHEMA: &str = "
 CREATE TABLE IF NOT EXISTS streams(id INTEGER PRIMARY KEY,request TEXT,actor TEXT,model TEXT,started INTEGER,finished INTEGER,status TEXT);
 CREATE INDEX IF NOT EXISTS request_streams ON streams(request);
 CREATE TABLE IF NOT EXISTS stream_events(id INTEGER PRIMARY KEY,stream INTEGER,seq INTEGER,ts INTEGER,body TEXT,UNIQUE(stream,seq));";

/// Appends events to the stream of an active request, opening it on first use.
/// Repeated sequence numbers are ignored, so a client may safely resend.
pub fn append(c: &Connection, item: &mut V, model: &str, events: &[V]) -> Result<()> {
    if events.is_empty() {
        return Ok(());
    }
    ensure!(events.len() <= 1000, "at most 1000 events at once");
    let stream = if let Some(id) = item["stream"].as_i64() {
        id
    } else {
        c.execute(
            "INSERT INTO streams(request,actor,model,started,status) VALUES(?,?,?,?,'open')",
            (
                item["id"].as_str(),
                item["owner"].as_str(),
                model,
                item["started"].as_i64().unwrap_or_else(now),
            ),
        )?;
        let id = c.last_insert_rowid();
        item["stream"] = json!(id);
        id
    };
    for e in events {
        let kind = e["kind"].as_str().unwrap_or_default();
        ensure!(KINDS.contains(&kind), "unknown stream event kind");
        let body = json!({"kind":kind,"part":e["part"].as_i64().unwrap_or(0),
            "name":e["name"].as_str(),"text":e["text"].as_str().context("event text required")?});
        c.execute(
            "INSERT OR IGNORE INTO stream_events(stream,seq,ts,body) VALUES(?,?,?,?)",
            (
                stream,
                e["seq"].as_i64().context("event sequence required")?,
                now(),
                body.to_string(),
            ),
        )?;
    }
    Ok(())
}
pub fn close(c: &Connection, item: &mut V, status: &str) -> Result<()> {
    if let Some(id) = item["stream"].as_i64() {
        c.execute(
            "UPDATE streams SET finished=?,status=? WHERE id=? AND finished IS NULL",
            (now(), status, id),
        )?;
        item["stream"] = V::Null;
    }
    Ok(())
}
/// Every stream of a request, and its events after the given event ID.
pub fn log(c: &Connection, item: &V, after: i64) -> Result<V> {
    let id = item["id"].as_str().unwrap_or_default();
    let mut q = c.prepare(
        "SELECT id,actor,model,started,finished,status FROM streams WHERE request=? ORDER BY id",
    )?;
    let streams = q
        .query_map([id], |r| {
            let id = r.get::<_, i64>(0)?;
            let mut status = r.get::<_, String>(5)?;
            // A lease can also end by expiry or because its run moved on.
            if status == "open" && !(item["status"] == "active" && item["stream"] == id) {
                status = "interrupted".into()
            }
            Ok(json!({"id":id,"actor":r.get::<_, String>(1)?,"model":r.get::<_, String>(2)?,
                "started":r.get::<_, i64>(3)?,"finished":r.get::<_, Option<i64>>(4)?,"status":status}))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut q = c.prepare(
        "SELECT e.id,e.stream,e.ts,e.body FROM stream_events e JOIN streams s ON s.id=e.stream
         WHERE s.request=? AND e.id>? ORDER BY e.id",
    )?;
    let mut rows = q.query((id, after))?;
    let (mut events, mut size, mut next, mut more) = (vec![], 0, after, false);
    while let Some(r) = rows.next()? {
        if size > 1_000_000 {
            more = true;
            break;
        }
        let body: String = r.get(3)?;
        size += body.len();
        next = r.get(0)?;
        let mut e: V = serde_json::from_str(&body)?;
        e["stream"] = json!(r.get::<_, i64>(1)?);
        e["ts"] = json!(r.get::<_, i64>(2)?);
        events.push(e);
    }
    Ok(
        json!({"id":id,"status":item["status"],"owner":item["owner"],"streams":streams,"events":events,
        "next":next,"more":more,"now":now()}),
    )
}
/// The latest output of an active request, for lists.
pub fn tail(c: &Connection, item: &V) -> Result<V> {
    let Some(id) = item["stream"].as_i64() else {
        return Ok(V::Null);
    };
    let raw: Option<String> = c
        .query_row(
            "SELECT body FROM stream_events WHERE stream=? ORDER BY id DESC LIMIT 1",
            [id],
            |r| r.get(0),
        )
        .optional()?;
    let Some(raw) = raw else { return Ok(V::Null) };
    let e: V = serde_json::from_str(&raw)?;
    let text: Vec<char> = e["text"].as_str().unwrap_or_default().chars().collect();
    let text: String = text[text.len().saturating_sub(200)..].iter().collect();
    Ok(json!({"kind":e["kind"],"name":e["name"],"text":text}))
}

struct Buffer {
    events: Vec<V>,
    seq: i64,
    part: i64,
    open: Option<&'static str>,
}
struct Shared {
    profile: V,
    id: String,
    buffer: Mutex<Buffer>,
    sending: Mutex<()>,
    stopped: AtomicBool,
}
/// Sends a worker's output to the service about once a second, or an empty update
/// every 5 seconds. This notices a stopped task and renews
/// the lease. Recording problems never fail the task itself.
#[derive(Clone)]
pub struct Recorder {
    shared: Arc<Shared>,
    _alive: Arc<mpsc::Sender<()>>,
}
impl Recorder {
    pub fn new(profile: &V, id: &str) -> Self {
        let shared = Arc::new(Shared {
            profile: profile.clone(),
            id: id.into(),
            buffer: Mutex::new(Buffer {
                events: vec![],
                seq: 0,
                part: 0,
                open: None,
            }),
            sending: Mutex::new(()),
            stopped: AtomicBool::new(false),
        });
        let (alive, gone) = mpsc::channel::<()>();
        let sender = shared.clone();
        std::thread::spawn(move || {
            let mut idle = 0;
            while gone.recv_timeout(Duration::from_secs(1)) == Err(mpsc::RecvTimeoutError::Timeout)
            {
                idle += 1;
                if !sender.buffer.lock().unwrap().events.is_empty() || idle >= 5 {
                    sender.send();
                    idle = 0;
                }
            }
        });
        Self {
            shared,
            _alive: Arc::new(alive),
        }
    }
    /// Adds streamed text. Consecutive pieces of one kind form one part.
    pub fn delta(&self, kind: &'static str, text: &str) {
        if text.is_empty() {
            return;
        }
        let mut b = self.shared.buffer.lock().unwrap();
        if b.open != Some(kind) {
            b.part += 1;
            b.open = Some(kind);
        }
        b.push(kind, None, text);
    }
    /// Adds a complete entry.
    pub fn event(&self, kind: &'static str, name: Option<&str>, text: &str) {
        let mut b = self.shared.buffer.lock().unwrap();
        b.part += 1;
        b.open = None;
        b.push(kind, name, text);
    }
    /// Starts a new part even if the next text is of the same kind.
    pub fn split(&self) {
        self.shared.buffer.lock().unwrap().open = None;
    }
    pub fn used(&self) -> bool {
        self.shared.buffer.lock().unwrap().seq > 0
    }
    /// Sends everything recorded so far. Call before finishing or yielding.
    pub fn flush(&self) {
        for _ in 0..3 {
            if self.shared.send() {
                return;
            }
            std::thread::sleep(Duration::from_millis(500));
        }
    }
    /// Fails once the service says that this worker no longer holds the task.
    pub fn check(&self) -> Result<()> {
        ensure!(
            !self.shared.stopped.load(Ordering::Relaxed),
            "the task was stopped or its lease ended"
        );
        Ok(())
    }
}
impl Buffer {
    fn push(&mut self, kind: &str, name: Option<&str>, text: &str) {
        if let Some(last) = self.events.last_mut()
            && last["part"] == self.part
            && let Some(old) = last["text"].as_str()
            && old.len() + text.len() <= PIECE
        {
            last["text"] = json!(format!("{old}{text}"));
            return;
        }
        let mut rest = text;
        loop {
            let cut = rest
                .char_indices()
                .nth(PIECE)
                .map_or(rest.len(), |(i, _)| i);
            self.seq += 1;
            self.events.push(
                json!({"seq":self.seq,"part":self.part,"kind":kind,"name":name,"text":&rest[..cut]}),
            );
            rest = &rest[cut..];
            if rest.is_empty() {
                break;
            }
        }
    }
}
impl Shared {
    /// Returns whether nothing is left to send.
    fn send(&self) -> bool {
        let _turn = self.sending.lock().unwrap();
        loop {
            if self.stopped.load(Ordering::Relaxed) {
                return true;
            }
            let mut batch: Vec<V> = vec![];
            {
                let mut b = self.buffer.lock().unwrap();
                let mut size = 0;
                let n = b
                    .events
                    .iter()
                    .take(1000)
                    .take_while(|e| {
                        size += e.to_string().len();
                        size <= 1_000_000
                    })
                    .count();
                let n = n.max(usize::from(!b.events.is_empty()));
                batch.extend(b.events.drain(..n));
            }
            let action = Action::Record {
                id: self.id.clone(),
                events: batch.clone(),
            };
            match call(&self.profile, &action) {
                Ok(_) => {}
                Err(e) if e.is::<Rejected>() => {
                    if e.to_string().contains("claim the request first")
                        || e.to_string().contains("unknown request")
                    {
                        self.stopped.store(true, Ordering::Relaxed);
                    } else {
                        eprintln!("{} output not recorded: {e}", self.id);
                    }
                }
                Err(_) => {
                    // Network trouble. Keep the events for the next attempt.
                    let mut b = self.buffer.lock().unwrap();
                    batch.append(&mut b.events);
                    b.events = batch;
                    return false;
                }
            }
            if self.buffer.lock().unwrap().events.is_empty() {
                return true;
            }
        }
    }
}

/// Decodes a byte stream without breaking characters that span two reads.
#[derive(Default)]
pub struct Utf8 {
    rest: Vec<u8>,
}
impl Utf8 {
    pub fn push(&mut self, bytes: &[u8]) -> String {
        self.rest.extend_from_slice(bytes);
        let keep = match std::str::from_utf8(&self.rest) {
            Err(e) if e.error_len().is_none() => self.rest.len() - e.valid_up_to(),
            _ => 0,
        };
        let tail = self.rest.split_off(self.rest.len() - keep);
        let text = String::from_utf8_lossy(&self.rest).into_owned();
        self.rest = tail;
        text
    }
}

/// Prints a stored log as plain text.
pub fn print(profile: &V, id: &str, follow: bool) -> Result<()> {
    use std::io::Write;
    let (mut after, mut last) = (0, (0, 0));
    loop {
        let page = call(
            profile,
            &Action::Log {
                id: id.into(),
                after,
            },
        )?;
        let mut out = std::io::stdout().lock();
        for e in tree::list(&page["events"]) {
            let key = (
                e["stream"].as_i64().unwrap_or(0),
                e["part"].as_i64().unwrap_or(0),
            );
            if key != last {
                last = key;
                let kind = e["kind"].as_str().unwrap_or_default();
                let name = e["name"].as_str().unwrap_or_default();
                writeln!(out, "\n--- {}", format!("{kind} {name}").trim())?;
            }
            write!(out, "{}", e["text"].as_str().unwrap_or_default())?;
        }
        out.flush()?;
        after = page["next"].as_i64().unwrap_or(after);
        if page["more"] == true {
            continue;
        }
        if !follow || matches!(page["status"].as_str(), Some("satisfied" | "cancelled")) {
            writeln!(out)?;
            return Ok(());
        }
        drop(out);
        std::thread::sleep(Duration::from_secs(1));
    }
}
/// Records standard input as the output of a request this agent has claimed.
pub fn pipe(profile: &V, id: &str) -> Result<()> {
    use std::io::Read;
    let recorder = Recorder::new(profile, id);
    let (mut input, mut text, mut bytes) = (std::io::stdin().lock(), Utf8::default(), [0; 8192]);
    // The stream may already hold events from an earlier command.
    let known = call(
        profile,
        &Action::Log {
            id: id.into(),
            after: 0,
        },
    )?;
    let base = known["next"].as_i64().unwrap_or(0) + now();
    {
        let mut b = recorder.shared.buffer.lock().unwrap();
        b.seq = base;
        b.part = base;
    }
    loop {
        let n = input.read(&mut bytes)?;
        if n == 0 {
            break;
        }
        recorder.delta("text", &text.push(&bytes[..n]));
        recorder.check()?;
    }
    recorder.flush();
    recorder.check()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utf8_survives_split_reads() {
        let mut d = Utf8::default();
        let bytes = "a€b".as_bytes();
        let out: String = bytes.iter().map(|b| d.push(&[*b])).collect();
        assert_eq!(out, "a€b");
        assert_eq!(d.push(&[0xff, b'x']), "\u{fffd}x");
    }

    #[test]
    fn long_texts_are_split_and_deltas_joined() {
        let mut b = Buffer {
            events: vec![],
            seq: 0,
            part: 1,
            open: None,
        };
        b.push("text", None, "é");
        b.push("text", None, "a");
        assert_eq!(b.events.len(), 1);
        b.part = 2;
        b.push("output", Some("run"), &"é".repeat(PIECE * 2 + 1));
        assert_eq!(b.events.len(), 4);
        let total: usize = b.events[1..]
            .iter()
            .map(|e| e["text"].as_str().unwrap().chars().count())
            .sum();
        assert_eq!((total, b.seq), (PIECE * 2 + 1, 4));
    }

    #[test]
    fn resent_events_are_stored_once() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(SCHEMA).unwrap();
        let mut item = json!({"id":"R001","owner":"a","status":"active"});
        let e = [json!({"seq":1,"part":1,"kind":"text","text":"hi"})];
        append(&c, &mut item, "m", &e).unwrap();
        append(&c, &mut item, "m", &e).unwrap();
        assert!(append(&c, &mut item, "m", &[json!({"seq":2,"kind":"x","text":""})]).is_err());
        let v = log(&c, &item, 0).unwrap();
        assert_eq!(v["events"].as_array().unwrap().len(), 1);
        assert_eq!(v["streams"][0]["status"], "open");
        assert_eq!(tail(&c, &item).unwrap()["text"], "hi");
        // A lost lease shows as interrupted, and the next claim gets its own stream.
        item["status"] = json!("queued");
        assert_eq!(
            log(&c, &item, 0).unwrap()["streams"][0]["status"],
            "interrupted"
        );
        close(&c, &mut item, "lost").unwrap();
        append(&c, &mut item, "m", &e).unwrap();
        assert_eq!(
            log(&c, &item, 0).unwrap()["streams"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
    }
}

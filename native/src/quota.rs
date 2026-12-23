// How much of each subscription is left, as the signed-in clients report it. None
// of these calls uses a model. The service cannot see the logins, so
// `overmind usage --watch` runs beside it and reports percentages and reset times.
use super::*;
use std::process::{Command as Process, Stdio};

const STALE: i64 = 1800;

/// Output of a client run in an empty folder, for at most 45 seconds.
fn output(program: &str, args: &[&str]) -> Result<String> {
    let dir = tempfile::tempdir()?;
    let out = client(program, args, dir.path())
        .stdin(Stdio::null())
        .output()?;
    ensure!(out.status.success(), "{program} failed ({}); is it installed and signed in?", out.status);
    Ok(String::from_utf8(out.stdout)?)
}
fn client(program: &str, args: &[&str], dir: &std::path::Path) -> Process {
    let mut p = Process::new("/usr/bin/timeout");
    p.args(["-k", "2", "45", program])
        .args(args)
        .current_dir(dir)
        .env_remove("OVERMIND_PROFILE")
        .env_remove("CLAUDECODE")
        .stderr(Stdio::null());
    p
}
fn windows(found: Vec<V>) -> Result<V> {
    ensure!(!found.is_empty(), "no limits in the client's answer");
    Ok(json!(found))
}
fn gemini(raw: &str) -> Result<V> {
    let v: V = serde_json::from_str(raw)?;
    let groups = tree::list(&v["command"]["data"]["groups"]);
    let group = groups
        .iter()
        .find(|g| g["name"].as_str().is_some_and(|s| s.starts_with("Gemini")))
        .context("no Gemini limits")?;
    windows(
        tree::list(&group["buckets"])
            .iter()
            .filter_map(|b| {
                let name = match b["window"].as_str()? {
                    "weekly" => "week",
                    "5h" => "5 hours",
                    other => other,
                };
                Some(json!({"name":name,"left":b["remaining_fraction"].as_f64()? * 100.0,"resets":b["reset_time"]}))
            })
            .collect(),
    )
}
/// Reads lines like "Current week (all models): 10% used · day 4 of 7 · resets Dec 26, 6am (UTC)".
fn claude(raw: &str) -> Result<V> {
    let v: V = serde_json::from_str(raw)?;
    let text = v["result"].as_str().unwrap_or_default();
    windows(
        text.lines()
            .filter_map(|l| {
                let (name, rest) = l.trim().strip_prefix("Current ")?.split_once(": ")?;
                let used: f64 = rest.split_once("% used")?.0.trim().parse().ok()?;
                let resets = rest.split(" · ").find_map(|s| s.trim().strip_prefix("resets "));
                let name = name.replace(" (all models)", "");
                Some(json!({"name":name,"left":100.0 - used,"resets":resets}))
            })
            .collect(),
    )
}
fn codex(v: &V) -> Result<V> {
    let limits = &v["result"]["rateLimits"];
    windows(
        ["primary", "secondary"]
            .iter()
            .filter_map(|k| {
                let w = &limits[k];
                let name = match w["windowDurationMins"].as_i64() {
                    Some(10080) => "week".to_owned(),
                    Some(n) if n % 1440 == 0 => format!("{} days", n / 1440),
                    Some(n) => format!("{} hours", n / 60),
                    None => (*k).to_owned(),
                };
                let resets = w["resetsAt"].as_i64().map(|t| t * 1000);
                Some(json!({"name":name,"left":100.0 - w["usedPercent"].as_f64()?,"resets":resets}))
            })
            .collect(),
    )
}
/// Asks the Codex client's local app server, which answers in JSON lines.
fn ask_codex() -> Result<V> {
    use std::io::{BufRead, Write};
    let dir = tempfile::tempdir()?;
    let mut child = client("codex", &["app-server"], dir.path())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut to = child.stdin.take().unwrap();
    let from = std::io::BufReader::new(child.stdout.take().unwrap());
    let result = (|| {
        for m in [
            json!({"id":1,"method":"initialize","params":{"clientInfo":{"name":"overmind","title":"Overmind","version":env!("CARGO_PKG_VERSION")}}}),
            json!({"method":"initialized"}),
            json!({"id":2,"method":"account/rateLimits/read"}),
        ] {
            writeln!(to, "{m}")?;
        }
        for line in from.lines() {
            if let Ok(v) = serde_json::from_str::<V>(&line?)
                && v["id"] == 2
            {
                return codex(&v);
            }
        }
        bail!("codex gave no answer; is it installed and signed in?")
    })();
    drop(to); // it exits when its input ends, and timeout stops it otherwise
    let _ = child.wait();
    result
}
pub fn collect() -> V {
    let mut out = json!({});
    let answers = [
        ("gemini", output("agy", &["usage", "--json"]).and_then(|s| gemini(&s))),
        ("codex", ask_codex()),
        (
            "claude",
            output(
                "claude",
                &["--print", "/usage", "--output-format", "json", "--no-session-persistence",
                  "--strict-mcp-config", "--setting-sources", ""],
            )
            .and_then(|s| claude(&s)),
        ),
    ];
    for (name, answer) in answers {
        out[name] = match answer {
            Ok(windows) => json!({"windows":windows,"at":now()}),
            Err(e) => json!({"error":format!("{e:#}").chars().take(200).collect::<String>()}),
        };
    }
    out
}
/// Prints what is left, or with `watch` reports it to the service every `every` seconds.
pub fn run(profile: &V, watch: bool, every: u64) -> Result<()> {
    if !watch {
        println!("{}", serde_json::to_string_pretty(&collect())?);
        return Ok(());
    }
    loop {
        if let Err(e) = call(profile, &Action::Quota { report: collect() }) {
            eprintln!("{e:#}");
        }
        std::thread::sleep(Duration::from_secs(every.max(60)));
    }
}
/// Keeps the last known numbers of a client that fails to answer.
pub fn store(c: &rusqlite::Connection, actor: &str, report: &V) -> Result<V> {
    ensure!(actor == "operator", "operator only");
    let mut all = load(c)?;
    for (name, new) in report.as_object().context("expected an object")? {
        ensure!(db::name(name) && new.to_string().len() < 5000, "invalid usage report");
        if new["windows"].is_array() {
            all[name] = new.clone();
        } else {
            all[name]["error"] = new["error"].clone();
        }
    }
    db::put(c, &json!({"id":"quota","kind":"config","quota":all}))?;
    Ok(json!({"stored":true}))
}
fn load(c: &rusqlite::Connection) -> Result<V> {
    use rusqlite::OptionalExtension;
    let raw: Option<String> = c
        .query_row("SELECT data FROM records WHERE id='quota'", [], |r| r.get(0))
        .optional()?;
    Ok(match raw {
        Some(s) => serde_json::from_str::<V>(&s)?["quota"].take(),
        None => json!({}),
    })
}
pub fn overview(c: &rusqlite::Connection) -> Result<V> {
    let mut all = load(c)?;
    for (_, q) in all.as_object_mut().into_iter().flatten() {
        q["stale"] = json!(q["at"].as_i64().unwrap_or(0) < now() - STALE);
    }
    Ok(all)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_client_reports() {
        let g = json!({"command":{"data":{"groups":[
            {"name":"Claude and GPT models","buckets":[{"window":"weekly","remaining_fraction":1}]},
            {"name":"Gemini Models","buckets":[{"window":"weekly","remaining_fraction":0.25,"reset_time":"2026-12-28T00:27:10Z"},{"window":"5h","remaining_fraction":1}]}]}}});
        let g = gemini(&g.to_string()).unwrap();
        assert_eq!((g[0]["name"].as_str(), g[0]["left"].as_f64(), g[1]["name"].as_str()), (Some("week"), Some(25.0), Some("5 hours")));
        let text = "You are using your subscription\n\nCurrent session: 4% used · resets 6am (UTC)\nCurrent week (all models): 10% used · day 4 of 7 · resets Dec 26, 6am (UTC)\n\n  81%  Start fresh";
        let a = claude(&json!({"result":text}).to_string()).unwrap();
        assert_eq!(a.as_array().unwrap().len(), 2);
        assert_eq!(a[1], json!({"name":"week","left":90.0,"resets":"Dec 26, 6am (UTC)"}));
        let c = codex(&json!({"result":{"rateLimits":{"primary":{"usedPercent":9,"windowDurationMins":10080,"resetsAt":5},"secondary":null}}})).unwrap();
        assert_eq!(c, json!([{"name":"week","left":91.0,"resets":5000}]));
        assert!(claude(&json!({"result":"Please sign in"}).to_string()).is_err());
    }
}

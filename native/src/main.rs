mod access;
mod auth;
mod db;
mod frontier;
mod lean;
mod profile;
mod runs;
mod scheduler;
mod service;
mod worker;
use anyhow::{Context, Result, bail, ensure};
use clap::{Parser, Subcommand};
use serde::{Deserialize, Serialize};
use serde_json::{Value as V, json};
use std::{
    env, fs,
    path::PathBuf,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const BOOT: &str = include_str!("../BOOTSTRAP.md");
fn now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64
}
#[derive(Parser)]
#[command(
    version,
    about = "Shared research service. Start with overmind bootstrap."
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}
#[derive(Subcommand)]
enum Command {
    /// Print the two-paragraph agent prompt (offline)
    Bootstrap,
    /// Manage named profiles in ~/.overmind/profiles
    Profile {
        #[command(subcommand)]
        command: profile::Command,
    },
    /// Generate private client profiles in a new directory
    Init {
        dir: PathBuf,
        #[arg(required = true)]
        agents: Vec<String>,
        #[arg(long, default_value_t = 8741)]
        port: u16,
    },
    /// Run the loopback server
    Serve { dir: PathBuf },
    /// Read a request's status and result, optionally waiting up to N seconds
    Result {
        id: String,
        #[arg(long, default_value_t = 0)]
        wait: u64,
        /// Write delivered result files into this directory once satisfied
        #[arg(long)]
        out_dir: Option<PathBuf>,
    },
    /// Process leased work with Astra, Gemini (agy) or an HTTP provider
    Worker {
        #[arg(long)]
        model: String,
        #[arg(long, default_value = "gemini")]
        provider: String,
        #[arg(long)]
        once: bool,
        /// Serve only remote code requests (Astra)
        #[arg(long)]
        implementation: bool,
        /// Skip work items carrying any of these tags (non-Astra workers default to pure-math; pass "" to disable)
        #[arg(long, value_delimiter = ',')]
        exclude_tags: Option<Vec<String>>,
    },
    /// Stream pending events and new arrivals as JSON lines without acknowledging
    Watch,
    #[command(flatten)]
    Client(Action),
}
#[derive(Subcommand, Serialize, Deserialize, Debug)]
#[serde(tag = "action", rename_all = "kebab-case")]
enum Action {
    #[command(skip)]
    Provision {
        agent: String,
        model: String,
        fingerprint: String,
    },
    /// Show agent bindings and tag visibility (operator)
    Models,
    /// Bind a profile or set a model's visibility to all or a comma-separated list
    Model {
        model: String,
        #[arg(long)]
        agent: Option<String>,
        #[arg(long)]
        tags: Option<String>,
    },
    /// Show your identity, peers and pending count
    Whoami,
    /// Send a durable private message
    Send {
        #[arg(long, value_delimiter = ',', help = "Comma-separated visibility tags")]
        #[serde(default)]
        tags: Vec<String>,
        to: String,
        text: String,
    },
    /// Follow frontier:F001, frontier:*, experiment:T001, technique:NAME, domain:NAME, work, run:G001 or topic:NAME
    Subscribe {
        topic: String,
    },
    Unsubscribe {
        topic: String,
    },
    Subscriptions,
    /// Publish a message to a named topic
    Publish {
        #[arg(long, value_delimiter = ',', help = "Comma-separated visibility tags")]
        #[serde(default)]
        tags: Vec<String>,
        topic: String,
        text: String,
    },
    /// Read unacknowledged events without consuming them
    Notifications {
        #[arg(long, default_value_t = 0)]
        after: i64,
    },
    /// Wait for at least one unacknowledged event (up to 60 seconds)
    Wait {
        #[arg(long, default_value_t = 30)]
        timeout: u64,
        #[arg(long, default_value_t = 0)]
        after: i64,
    },
    /// Acknowledge one delivery in your own inbox
    Ack {
        id: i64,
    },
    /// Compare results, record plans and submit evidence
    Frontier {
        #[command(subcommand)]
        #[serde(flatten)]
        command: Frontier,
    },
    /// Reserve a permanent experiment ID
    Experiment {
        #[command(subcommand)]
        #[serde(flatten)]
        command: Experiment,
    },
    /// Read an immutable text artifact by SHA-256
    Read {
        digest: String,
    },
    /// Find entities by title, scope, metadata or ID
    Search {
        #[arg(default_value = "")]
        query: String,
        #[arg(long)]
        kind: Option<String>,
        #[arg(long)]
        technique: Option<String>,
        #[arg(long)]
        domain: Option<String>,
        #[arg(long)]
        object: Option<String>,
        #[arg(long)]
        related: Option<String>,
    },
    /// Add classifications without changing identity
    Tag {
        #[arg(
            long,
            value_delimiter = ',',
            help = "Replace visibility tags (creator or operator)"
        )]
        tags: Option<Vec<String>>,
        id: String,
        #[arg(long)]
        technique: Option<String>,
        #[arg(long)]
        domain: Option<String>,
        #[arg(long)]
        object: Option<String>,
    },
    /// Add a directed relationship
    Link {
        id: String,
        relation: String,
        target: String,
    },
    /// Create a theorem, conjecture or breakthrough record
    Entity {
        #[arg(long, value_delimiter = ',', help = "Comma-separated visibility tags")]
        #[serde(default)]
        tags: Vec<String>,
        kind: String,
        title: String,
    },
    /// Inspect a graph ID or virtual path such as /domains/probability/T001/
    Show {
        id: String,
    },
    History {
        id: String,
    },
    /// Find accepted results across runs
    Library {
        #[arg(default_value = "")]
        query: String,
    },
    /// Manage goal trees, attempts, and reports
    Run {
        #[command(subcommand)]
        #[serde(flatten)]
        command: runs::Run,
    },
    /// Queue, claim or finish research
    Work {
        #[command(subcommand)]
        #[serde(flatten)]
        command: Work,
    },
    /// Configure concurrency or provider limits (operator)
    Limits {
        #[arg(long)]
        compute: Option<u32>,
        #[arg(long)]
        provider: Option<String>,
        #[arg(long)]
        rpm: Option<u32>,
        #[arg(long)]
        inflight: Option<u32>,
    },
    /// Acquire a short-lived compute or inference slot for a claimed request
    Acquire {
        id: String,
        #[arg(long)]
        provider: Option<String>,
    },
    Release {
        id: String,
    },
}
#[derive(Subcommand, Serialize, Deserialize, Debug)]
#[serde(tag = "op", rename_all = "kebab-case")]
enum Work {
    List,
    /// Queue research or request tested code with --implement
    New {
        title: String,
        #[arg(long, value_parser = ["python", "lean", "both", "bash"])]
        implement: Option<String>,
        #[arg(long, value_delimiter = ',', help = "Comma-separated visibility tags")]
        #[serde(default)]
        tags: Vec<String>,
        #[arg(long, default_value = "normal")]
        priority: String,
        #[arg(long)]
        depends_on: Vec<String>,
        #[arg(long, help = "Inherit the current priority of a frontier")]
        frontier: Option<String>,
        #[arg(long, help = "Read full prompt brief from a UTF-8 file")]
        #[serde(skip)]
        prompt: Option<PathBuf>,
        #[arg(skip)]
        #[serde(default)]
        prompt_body: Option<String>,
        #[arg(long, help = "Attach UTF-8 input file(s) under their basenames")]
        #[serde(skip)]
        file: Vec<PathBuf>,
        #[arg(skip)]
        #[serde(default)]
        files: V,
        #[arg(
            long,
            value_delimiter = ',',
            help = "Expected deliverable filename(s) to be attached on finish"
        )]
        #[serde(default)]
        deliverables: Vec<String>,
    },
    Claim {
        id: Option<String>,
        /// Claim only implementation requests
        #[arg(long)]
        #[serde(default)]
        implementation: bool,
        /// Skip queued requests carrying any of these tags
        #[arg(long, value_delimiter = ',')]
        #[serde(default)]
        exclude_tags: Vec<String>,
    },
    Renew {
        id: String,
    },
    Finish {
        id: String,
        result: String,
        #[arg(long, help = "Attach UTF-8 deliverable file(s) under their basenames")]
        #[serde(skip)]
        file: Vec<PathBuf>,
        #[arg(skip)]
        #[serde(default)]
        files: V,
    },
    Yield {
        id: String,
    },
}
#[derive(Subcommand, Serialize, Deserialize, Debug)]
#[serde(tag = "op", rename_all = "kebab-case")]
enum Experiment {
    New {
        #[arg(long, value_delimiter = ',', help = "Comma-separated visibility tags")]
        #[serde(default)]
        tags: Vec<String>,
    },
    Show {
        id: String,
    },
    /// Register a description and optional UTF-8 files under their original names
    Register {
        id: String,
        #[arg(long)]
        description: String,
        #[arg(long)]
        file: Vec<PathBuf>,
        #[serde(default)]
        #[arg(skip)]
        files: V,
    },
}
#[derive(Subcommand, Serialize, Deserialize, Debug)]
#[serde(tag = "op", rename_all = "kebab-case")]
enum Frontier {
    List,
    Show {
        key: String,
        #[arg(long)]
        at: Option<i64>,
    },
    History {
        key: String,
    },
    Priority {
        key: String,
        priority: String,
    },
    /// Define a fixed comparison scope. Use --objective minimize or --metrics '{"ms":"minimize","quality":"maximize"}'
    Propose {
        #[arg(long, value_delimiter = ',', help = "Comma-separated visibility tags")]
        #[serde(default)]
        tags: Vec<String>,
        #[arg(long, default_value = "normal")]
        #[serde(default = "normal")]
        priority: String,
        #[arg(long)]
        title: String,
        #[arg(long)]
        scope: String,
        #[arg(long, conflicts_with = "metrics")]
        objective: Option<String>,
        #[arg(long)]
        metrics: Option<String>,
        #[arg(long)]
        target: Option<String>,
    },
    Compare {
        key: String,
        #[arg(long, allow_hyphen_values = true)]
        value: String,
        #[arg(long, default_value = "verified")]
        tier: String,
    },
    Intent {
        key: String,
        #[arg(long)]
        experiment: String,
        #[arg(long)]
        value: String,
        #[arg(long)]
        reason: String,
    },
    Withdraw {
        key: String,
        #[arg(long)]
        experiment: String,
    },
    Limitation {
        key: String,
        #[arg(long)]
        experiment: String,
        #[arg(long)]
        reason: String,
    },
    Submit {
        key: String,
        #[arg(long)]
        experiment: String,
        #[arg(long, allow_hyphen_values = true)]
        value: String,
        #[arg(long, default_value = "candidate")]
        tier: String,
        #[arg(
            long,
            help = "Optional SHA-256 of a registered file. Omit to pin the experiment description."
        )]
        evidence: Option<String>,
    },
    Review {
        key: String,
        #[arg(long)]
        submission: i64,
        #[arg(long)]
        decision: String,
        #[arg(long)]
        reason: String,
    },
}
#[derive(Debug)]
struct Rejected(String);
impl std::fmt::Display for Rejected {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for Rejected {}

fn call(profile: &V, action: &Action) -> Result<V> {
    let url = profile::endpoint(profile)?;
    let agent = ureq::AgentBuilder::new()
        .redirects(0)
        .timeout(Duration::from_secs(70))
        .build();
    let req = agent
        .post(&format!("{url}/api/agent"))
        .set("Connection", "close")
        .set(
            "Authorization",
            &format!(
                "Bearer {}",
                profile["token"].as_str().context("missing token")?
            ),
        );
    let r = match req.send_json(action) {
        Ok(r) | Err(ureq::Error::Status(_, r)) => r,
        Err(e) => bail!("{e}"),
    };
    let status = r.status();
    let v: V = r.into_json()?;
    if status != 200 {
        bail!(Rejected(
            v["error"].as_str().unwrap_or("request failed").to_owned()
        ))
    }
    Ok(v)
}
fn main() -> Result<()> {
    let args = if env::args_os().len() == 1 {
        Command::Bootstrap
    } else {
        Cli::parse().command
    };
    match args {
        Command::Profile { command } => profile::execute(command)?,
        Command::Bootstrap => print!("{BOOT}"),
        Command::Serve { dir } => service::serve(dir)?,
        Command::Init { dir, agents, port } => service::init(dir, agents, port)?,
        _ => {
            let selected = env::var("OVERMIND_PROFILE").context(
                "set OVERMIND_PROFILE to a profile name or JSON path (see overmind profile --help)",
            )?;
            let profile = profile::load(&selected)?;
            if let Command::Result { id, wait, out_dir } = args {
                let start = std::time::Instant::now();
                let action = Action::Show { id };
                loop {
                    let item = call(&profile, &action)?;
                    ensure!(item["kind"] == "request", "expected a request ID");
                    if matches!(item["status"].as_str(), Some("satisfied" | "cancelled"))
                        || start.elapsed().as_secs() >= wait
                    {
                        let mut result = item["result"].clone();
                        if item["implement"].is_string()
                            && let Some(raw) = result.as_str()
                            && let Ok(parsed) = serde_json::from_str::<V>(raw)
                        {
                            result = parsed;
                        }
                        let mut out = json!({"id":item["id"],"status":item["status"],"result":result});
                        if item["result_files"].is_object() {
                            out["result_files"] = item["result_files"].clone();
                        }
                        if item["status"] == "satisfied"
                            && let Some(dir) = out_dir.as_ref()
                            && let Some(map) = item["result_files"].as_object()
                        {
                            fs::create_dir_all(dir)?;
                            let mut written = vec![];
                            for (name, digest_val) in map {
                                ensure!(db::valid_filename(name), "invalid deliverable filename");
                                let digest = digest_val
                                    .as_str()
                                    .context("invalid deliverable digest")?
                                    .to_owned();
                                let body = call(&profile, &Action::Read { digest })?;
                                let text = body["text"]
                                    .as_str()
                                    .context("missing deliverable content")?;
                                let dest = dir.join(name);
                                fs::write(&dest, text)?;
                                written.push(dest.display().to_string());
                            }
                            out["written"] = json!(written);
                        }
                        println!("{out}");
                        return Ok(());
                    }
                    std::thread::sleep(Duration::from_secs(1));
                }
            }
            if let Command::Worker {
                model,
                provider,
                once,
                implementation,
                exclude_tags,
            } = args
            {
                if provider == "astra" {
                    use std::os::unix::process::CommandExt;
                    let mut cmd = std::process::Command::new("python3");
                    cmd.args(["-m", "overmind.astra", "--model", &model])
                        .env("OVERMIND_BIN", env::current_exe()?);
                    if once {
                        cmd.arg("--once");
                    }
                    if implementation {
                        cmd.arg("--implementation");
                    }
                    return Err(cmd.exec()).context("start Astra worker");
                }
                ensure!(
                    !implementation,
                    "use --provider astra with --implementation"
                );
                let excluded = match exclude_tags {
                    Some(v) => v.into_iter().filter(|s| !s.trim().is_empty()).collect(),
                    None => vec!["pure-math".to_owned()],
                };
                return worker::drive(&profile, &model, &provider, once, &excluded);
            }
            if let Command::Client(mut action) = args {
                match &mut action {
                    Action::Experiment {
                        command: Experiment::Register { file, files, .. },
                    } => {
                        *files = read_files(file)?;
                    }
                    Action::Work {
                        command:
                            Work::New {
                                prompt,
                                prompt_body,
                                file,
                                files,
                                ..
                            },
                    } => {
                        if let Some(path) = prompt.take() {
                            *prompt_body = Some(fs::read_to_string(&path)?);
                        }
                        if !file.is_empty() {
                            *files = read_files(file)?;
                        }
                    }
                    Action::Work {
                        command: Work::Finish { file, files, .. },
                    } => {
                        if !file.is_empty() {
                            *files = read_files(file)?;
                        }
                    }
                    _ => {}
                }
                println!("{}", call(&profile, &action)?);
            } else {
                let mut after = 0;
                loop {
                    let events = call(&profile, &Action::Wait { timeout: 45, after })?;
                    for ev in events.as_array().context("invalid notifications")? {
                        println!("{ev}");
                        after = ev["id"].as_i64().context("missing event ID")?;
                    }
                }
            }
        }
    }
    Ok(())
}
fn read_files(file: &mut Vec<PathBuf>) -> Result<V> {
    let mut files = json!({});
    for path in file.drain(..) {
        let name = path
            .file_name()
            .and_then(|x| x.to_str())
            .context("invalid filename")?;
        ensure!(files.get(name).is_none(), "duplicate filename");
        files[name] = json!(fs::read_to_string(&path)?);
    }
    Ok(files)
}
fn normal() -> String {
    "normal".into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::CommandFactory;

    #[test]
    fn cli_is_consistent() {
        Cli::command().debug_assert();
        assert_eq!(BOOT.trim().split("\n\n").count(), 2);
    }

    #[test]
    fn labels_are_canonical_and_validated() {
        assert_eq!(
            access::labels(&[" Z ".into(), "z".into(), "A".into()]).unwrap(),
            ["a", "z"]
        );
        for invalid in ["", "two words", "x/y"] {
            assert!(access::labels(&[invalid.into()]).is_err());
        }
    }
}

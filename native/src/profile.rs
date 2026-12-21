use super::*;
use sha2::{Digest, Sha256};
use std::os::unix::fs::DirBuilderExt;

#[derive(Subcommand)]
pub enum Command {
    /// Import an issued JSON file or provision an agent with an operator profile
    #[command(group(clap::ArgGroup::new("source").required(true).args(["from","operator"])))]
    Create {
        name: String,
        /// Copy client JSON from a file or - for stdin without contacting the service
        #[arg(long)]
        from: Option<PathBuf>,
        /// Operator profile name or JSON path for a new server identity
        #[arg(long)]
        operator: Option<String>,
        /// Bind the new agent to this model (defaults to the agent name)
        #[arg(long, requires = "operator")]
        model: Option<String>,
    },
    /// List saved names without printing credentials
    List,
}

pub fn token() -> Result<String> {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).map_err(|_| anyhow::anyhow!("random source unavailable"))?;
    Ok(bytes.iter().map(|x| format!("{x:02x}")).collect())
}
pub fn fingerprint(token: &str) -> String {
    format!("{:x}", Sha256::digest(token))
}

fn directory() -> Result<PathBuf> {
    Ok(PathBuf::from(env::var_os("HOME").context("HOME is unset")?).join(".overmind/profiles"))
}

pub fn endpoint(profile: &V) -> Result<&str> {
    let raw = profile["url"]
        .as_str()
        .context("missing service URL")?
        .trim_end_matches('/');
    let u = url::Url::parse(raw)?;
    ensure!(
        u.host().is_some()
            && u.username().is_empty()
            && u.password().is_none()
            && u.query().is_none()
            && u.fragment().is_none()
            && (u.scheme() == "https"
                || (u.scheme() == "http" && u.host_str() == Some("127.0.0.1"))),
        "use an HTTPS or loopback service URL"
    );
    Ok(raw)
}

fn read(path: &std::path::Path) -> Result<V> {
    let data = fs::read(path).with_context(|| format!("cannot read profile {}", path.display()))?;
    parse(&data, path)
}

fn parse(data: &[u8], path: &std::path::Path) -> Result<V> {
    let v: V = serde_json::from_slice(data)
        .with_context(|| format!("invalid JSON in {}", path.display()))?;
    let url = endpoint(&v)?;
    let token = v["token"]
        .as_str()
        .filter(|t| !t.is_empty() && t.bytes().all(|b| b.is_ascii_graphic()))
        .context("missing or invalid profile token")?;
    Ok(json!({"url":url,"token":token}))
}

pub fn load(selected: &str) -> Result<V> {
    if db::name(selected) {
        let path = directory()?.join(format!("{selected}.json"));
        ensure!(
            path.try_exists()?,
            "unknown profile '{selected}'. Run overmind profile create {selected} --from /path/to/client.json or set OVERMIND_PROFILE to a JSON path"
        );
        read(&path)
    } else {
        read(std::path::Path::new(selected))
    }
}

pub fn execute(command: Command) -> Result<()> {
    let dir = directory()?;
    match command {
        Command::List => {
            let mut names = vec![];
            if dir.try_exists()? {
                for entry in fs::read_dir(dir)? {
                    let file = entry?;
                    if file.file_type()?.is_file()
                        && let Some(name) = file
                            .file_name()
                            .to_str()
                            .and_then(|s| s.strip_suffix(".json"))
                            .filter(|s| db::name(s))
                    {
                        names.push(name.to_string());
                    }
                }
            }
            names.sort();
            println!("{}", json!(names));
        }
        Command::Create {
            name,
            from,
            operator,
            model,
        } => {
            ensure!(
                db::name(&name),
                "use 1–64 ASCII letters, digits, dashes or underscores"
            );
            let path = dir.join(format!("{name}.json"));
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(&dir)?;
            ensure!(!path.try_exists()?, "profile '{name}' already exists");
            let temp = tempfile::NamedTempFile::new_in(&dir)?;
            let mut registration = None;
            let value = if let Some(from) = from {
                if from.as_os_str() == "-" {
                    use std::io::Read;
                    let mut data = Vec::new();
                    std::io::stdin().take(65537).read_to_end(&mut data)?;
                    ensure!(data.len() <= 65536, "profile is too large");
                    parse(&data, &from)?
                } else {
                    read(&from)?
                }
            } else {
                let admin = load(&operator.context("operator profile required")?)?;
                let secret = token()?;
                let value = json!({"url":admin["url"],"token":secret});
                registration = Some((
                    admin,
                    Action::Provision {
                        agent: name.clone(),
                        model: model.unwrap_or_else(|| name.clone()),
                        fingerprint: fingerprint(&secret),
                    },
                ));
                value
            };
            serde_json::to_writer(temp.as_file(), &value)?;
            temp.as_file().sync_all()?;
            if let Some((admin, action)) = registration {
                // Keep credentials recoverable if the service commits but the reply is lost.
                let pending = dir.join(format!(".{name}.pending"));
                temp.persist_noclobber(&pending).with_context(|| {
                    format!("check pending credentials at {}", pending.display())
                })?;
                if let Err(err) = call(&admin, &action) {
                    if err.is::<Rejected>() {
                        fs::remove_file(&pending)?;
                        return Err(err.context("could not provision agent"));
                    }
                    bail!(
                        "provisioning status unknown ({err}). Check with OVERMIND_PROFILE={} overmind whoami before importing or discarding the pending file",
                        pending.display()
                    );
                }
                fs::hard_link(&pending, &path).with_context(|| {
                    format!("agent created, credentials saved at {}", pending.display())
                })?;
                fs::remove_file(pending)?;
            } else {
                temp.persist_noclobber(&path)?;
            }
            println!("Saved {}\nexport OVERMIND_PROFILE={name}", path.display());
        }
    }
    Ok(())
}

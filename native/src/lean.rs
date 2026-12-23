// A formal task accepts a proof term only. The service supplies the proposition
// and checks the axiom report from its own isolated Lean invocation.
use super::*;
use std::process::{Command, Stdio};
pub fn check(prop: &str, term: &str) -> Result<()> {
    for input in [prop, term] {
        ensure!(
            !input.trim().is_empty() && input.len() <= 100_000,
            "{}expected a Lean expression",
            roles::INVALID
        );
        ensure!(
            !input.contains('#')
                && !input
                    .split(|c: char| !c.is_alphanumeric() && c != '_')
                    .any(|w| matches!(
                        w,
                        "sorry"
                            | "admit"
                            | "axiom"
                            | "unsafe"
                            | "extern"
                            | "implemented_by"
                            | "run_cmd"
                            | "run_elab"
                            | "run_meta"
                            | "initialize"
                            | "macro"
                            | "syntax"
                            | "import"
                            | "elab"
                    )),
            "{}unsupported Lean expression",
            roles::INVALID
        );
    }
    let mut nonce = [0u8; 16];
    getrandom::fill(&mut nonce).map_err(|_| anyhow::anyhow!("random source unavailable"))?;
    let suffix = u128::from_le_bytes(nonce);
    let name = format!("overmind_check_{suffix}");
    let dir = tempfile::tempdir()?;
    let check = dir.path().join("Check.lean");
    fs::write(
        &check,
        format!(
            "def goal_{suffix} : Prop := (\n{prop}\n)\ntheorem {name} : goal_{suffix} := (\n{term}\n)\n#print axioms {name}\n"
        ),
    )?;
    let log = dir.path().join("log");
    let out = fs::File::create(&log)?;
    let status = if let Some(host) = env::var_os("OVERMIND_SSH") {
        Command::new("/usr/bin/timeout")
            .args([
                "-k",
                "2",
                "60",
                "/usr/bin/ssh",
                "-T",
                "-oBatchMode=yes",
                "-oConnectTimeout=8",
                "--",
            ])
            .arg(host)
            .args(["/usr/local/bin/overmind-run", "lean"])
            .stdin(fs::File::open(&check)?)
            .stderr(out.try_clone()?)
            .stdout(out)
            .status()?
    } else {
        let root = PathBuf::from(
            env::var_os("OVERMIND_LEAN_ROOT")
                .context("formal verification requires OVERMIND_LEAN_ROOT on the service")?,
        )
        .canonicalize()?;
        Command::new("/usr/bin/timeout")
            .env_clear()
            .env("PATH", "/usr/bin")
            .args([
                "-k",
                "2",
                "30",
                "/usr/bin/prlimit",
                "--fsize=1048576",
                "--cpu=25",
                "--",
                "/usr/bin/bwrap",
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
                "--ro-bind",
                "/usr",
                "/usr",
                "--symlink",
                "usr/lib",
                "/lib",
                "--symlink",
                "usr/lib64",
                "/lib64",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--tmpfs",
                "/tmp",
                "--ro-bind",
            ])
            .arg(root)
            .args(["/lean", "--ro-bind"])
            .arg(check)
            .args([
                "/Check.lean",
                "--",
                "/lean/bin/lean",
                "-j1",
                "-M800",
                "/Check.lean",
            ])
            .stdin(Stdio::null())
            .stderr(out.try_clone()?)
            .stdout(out)
            .status()?
    };
    let output = fs::read_to_string(log)?;
    let shown = output.chars().take(1000).collect::<String>();
    // Failures to start the sandbox or reach the executor say nothing about the proof.
    ensure!(
        status.code() != Some(255)
            && !["bwrap:", "timeout:", "prlimit:"]
                .iter()
                .any(|s| output.starts_with(s)),
        "Lean check unavailable ({status}): {shown}"
    );
    ensure!(
        status.success(),
        "{}Lean rejected proof ({status}): {shown}",
        roles::INVALID
    );
    if output.contains(&format!("'{name}' does not depend on any axioms")) {
        return Ok(());
    }
    let report = output
        .split_once(&format!("'{name}' depends on axioms:"))
        .context("missing axiom report")?
        .1
        .trim();
    let list = report
        .strip_prefix('[')
        .and_then(|x| x.split_once(']'))
        .context("malformed axiom report")?
        .0;
    ensure!(
        list.split(',')
            .all(|x| matches!(x.trim(), "propext" | "Classical.choice" | "Quot.sound")),
        "{}non-standard axioms",
        roles::INVALID
    );
    Ok(())
}

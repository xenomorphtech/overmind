// Runs model-written programs for proof-of-concept runs. The service executes
// them itself, so that a result rests on observed output and never on a claim.
// No network, home directory or credentials are visible inside.
use super::*;
use std::{
    os::unix::process::ExitStatusExt,
    process::{Command, Stdio},
    sync::Mutex,
};

/// One program at a time, so that experiments cannot exhaust a small machine.
static BUSY: Mutex<()> = Mutex::new(());
const SHOWN: usize = 8000;
/// Printed by the wrapper script once the sandbox is up.
const READY: &str = "overmind sandbox ready\n";

/// Checks a set of files: safe relative names, text, bounded size.
pub fn files(v: &V) -> Result<()> {
    let map = v.as_object().context("files must be an object")?;
    ensure!((1..=32).contains(&map.len()), "provide 1 to 32 files");
    let mut size = 0;
    for (name, body) in map {
        let parts: Vec<_> = name.split('/').collect();
        ensure!(
            parts.len() <= 4 && parts.iter().all(|p| db::valid_filename(p) && !p.starts_with('.')),
            "invalid file name {name:?}"
        );
        // Python would run these before a check starts.
        ensure!(
            !matches!(parts[0], "sitecustomize.py" | "usercustomize.py" | "sitecustomize" | "usercustomize"),
            "{name} is not allowed"
        );
        size += body.as_str().context("file contents must be text")?.len();
    }
    ensure!(size <= 300_000, "files exceed 300 KB");
    Ok(())
}
fn place(dir: &std::path::Path, files: &V) -> Result<()> {
    for (name, body) in files.as_object().into_iter().flatten() {
        let path = dir.join(name);
        fs::create_dir_all(path.parent().context("invalid file name")?)?;
        fs::write(path, body.as_str().unwrap_or_default())?;
    }
    Ok(())
}
/// Keeps the beginning and, mostly, the end of long output.
fn shorten(text: &str) -> String {
    let n = text.chars().count();
    if n <= SHOWN {
        return text.to_owned();
    }
    let head: String = text.chars().take(SHOWN / 4).collect();
    let tail: String = text.chars().skip(n - SHOWN * 3 / 4).collect();
    format!("{head}\n… {} characters left out …\n{tail}", n - SHOWN)
}
/// Runs on the executor: unpacks the files from standard input, runs Bubblewrap with
/// the given arguments under a total memory limit, and reports the exit code and
/// milliseconds on a last line. Nothing is installed there and nothing is left behind.
const REMOTE: &str = r#"set -u
d=$(mktemp -d) || exit 90
trap 'rm -rf "$d"' EXIT
head -c 3000000 | tar -x --no-same-owner -C "$d" || exit 91
chmod -R a+rX "$d"
seconds=$1; shift; args=()
for a; do case $a in @SRC) a=$d/src;; @CHECK) a=$d/check;; esac; args+=("$a"); done
begun=$(date +%s%N)
systemd-run --quiet --wait --pipe --collect -p MemoryMax=1200M -p MemorySwapMax=0 -p TasksMax=80 \
  -p CPUQuota=400% -p RuntimeMaxSec=$((seconds + 10)) -- /usr/bin/timeout -k 2 "$seconds" \
  /usr/bin/bwrap "${args[@]}" </dev/null 2>&1 | { head -c 1000000 >"$d/out"; cat >/dev/null; }
code=${PIPESTATUS[0]}
ended=$(date +%s%N)
cat "$d/out"
printf '\novermind-exit %s %s\n' "$code" "$(((ended - begun) / 1000000))""#;

/// Bubblewrap arguments: no network, home directory or credentials. The files are in
/// the writable /work, the checks in the read-only /check.
fn jail(src: &str, check: &str, script: &str, seconds: i64) -> Vec<String> {
    let program = if script.ends_with(".sh") { "bash" } else { "python3 -B" };
    let start = format!("printf '{READY}' && cp -r /src/. /work && exec {program} \"$1\"").replace('\n', "\\n");
    let cpu = format!("--cpu={seconds}");
    [
        "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
        "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/tmp",
        "--setenv", "PYTHONPATH", "/work", "--setenv", "PYTHONUNBUFFERED", "1",
        "--setenv", "LC_ALL", "C.UTF-8",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--dev", "/dev",
        "--size", "33554432", "--tmpfs", "/tmp", "--size", "67108864", "--tmpfs", "/work",
        "--ro-bind", src, "/src", "--ro-bind", check, "/check",
        "--chdir", "/work", "--", "/usr/bin/prlimit",
        "--nproc=64", "--as=805306368", "--fsize=16777216", "--core=0", &cpu,
        "--", "/bin/sh", "-c", &start, "sh", script,
    ]
    .map(str::to_owned)
    .to_vec()
}
/// Runs the jail on the executor. Returns the exit code, seconds and output.
fn remote(host: &str, dir: &std::path::Path, script: &str, seconds: i64) -> Result<(i32, f64, String)> {
    let bundle = dir.join("bundle.tar");
    let packed = Command::new("tar").arg("-cf").arg(&bundle).arg("-C").arg(dir).args(["src", "check"]).status()?;
    ensure!(packed.success(), "cannot pack the files");
    let mut line = vec!["bash".to_owned(), "-c".into(), REMOTE.into(), "overmind".into(), seconds.to_string()];
    line.extend(jail("@SRC", "@CHECK", script, seconds));
    let line = line.iter().map(|s| astra::quote(s)).collect::<Vec<_>>().join(" ");
    let done = Command::new("/usr/bin/timeout")
        .args(["-k", "2", &(seconds + 40).to_string(), "ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=8", "--", host, &line])
        .stdin(fs::File::open(&bundle)?)
        .output()?;
    let text = String::from_utf8_lossy(&done.stdout).into_owned();
    let end = text.trim_end().rsplit_once("\novermind-exit ").and_then(|(out, end)| {
        let (code, ms) = end.split_once(' ')?;
        Some((code.parse().ok()?, ms.parse::<f64>().ok()? / 1000.0, out.to_owned()))
    });
    end.with_context(|| {
        format!("sandbox unavailable: the executor did not answer ({}). {}", done.status, String::from_utf8_lossy(&done.stderr).trim())
    })
}
fn local(dir: &std::path::Path, script: &str, seconds: i64) -> Result<(i32, f64, String)> {
    let _turn = BUSY.lock().unwrap_or_else(|e| e.into_inner());
    let log = dir.join("log");
    let out = fs::File::create(&log)?;
    let begun = std::time::Instant::now();
    let status = Command::new("/usr/bin/timeout")
        .env_clear()
        .env("PATH", "/usr/bin")
        .args(["-k", "2", &seconds.to_string()])
        // If memory runs out, this goes first.
        .args(["/usr/bin/choom", "-n", "1000", "--", "/usr/bin/bwrap"])
        .args(jail(&dir.join("src").to_string_lossy(), &dir.join("check").to_string_lossy(), script, seconds))
        .stdin(Stdio::null())
        .stderr(out.try_clone()?)
        .stdout(out)
        .status()?;
    let took = begun.elapsed().as_millis() as f64 / 1000.0;
    let exit = status.code().or(status.signal().map(|s| 128 + s)).unwrap_or(255);
    Ok((exit, took, String::from_utf8_lossy(&fs::read(&log)?).into_owned()))
}
/// Runs `script` from `check` with `files` as the writable working directory, on the
/// executor at OVERMIND_SSH if there is one. Returns the exit code, output, duration
/// and whether it ran out of time.
pub fn run(files: &V, check: &V, script: &str, seconds: i64) -> Result<V> {
    let dir = tempfile::tempdir()?;
    for (name, content) in [("src", files), ("check", check)] {
        fs::create_dir(dir.path().join(name))?;
        place(&dir.path().join(name), content)?;
    }
    let host = env::var("OVERMIND_SSH").ok().filter(|s| !s.is_empty());
    let (exit, took, output) = match &host {
        Some(host) => remote(host, dir.path(), script, seconds)?,
        None => local(dir.path(), script, seconds)?,
    };
    // A sandbox that does not start says nothing about the program.
    let Some(output) = output.strip_prefix(READY) else {
        bail!("sandbox unavailable (exit {exit}): {}", shorten(&output))
    };
    Ok(json!({"exit":exit,"timeout":took >= seconds as f64 && exit != 0,"seconds":took,"output":shorten(output)}))
}
pub fn describe(name: &str, r: &V) -> String {
    let end = if r["timeout"] == true {
        "ran out of time".to_owned()
    } else {
        format!("exit {}", r["exit"])
    };
    format!(
        "{name}: {end} after {}s\n{}",
        r["seconds"],
        r["output"].as_str().unwrap_or_default().trim_end()
    )
}
/// Runs an experiment's main.py, with `given` read-only in /check. Its last RESULT
/// line is the measured outcome.
pub fn experiment(files: &V, given: &V, seconds: i64) -> Result<V> {
    let mut r = run(files, given, "/work/main.py", seconds)?;
    ensure!(
        r["exit"] == 0,
        "{}the experiment did not finish. {}",
        roles::INVALID,
        describe("main.py", &r)
    );
    let word = r["output"]
        .as_str()
        .unwrap_or_default()
        .lines()
        .rev()
        .find_map(|l| l.trim().strip_prefix("RESULT:"))
        .map(str::trim)
        .unwrap_or_default()
        .to_owned();
    ensure!(
        matches!(word.as_str(), "SUPPORTED" | "REFUTED" | "INCONCLUSIVE"),
        "{}main.py must print a last line RESULT: SUPPORTED, RESULT: REFUTED or RESULT: INCONCLUSIVE. {}",
        roles::INVALID,
        describe("main.py", &r)
    );
    r["outcome"] = json!(word);
    Ok(r)
}
/// Runs every check against the files. All must exit 0.
pub fn accept(files: &V, checks: &V, seconds: i64) -> Result<V> {
    let mut done = vec![];
    for name in checks.as_object().context("no checks")?.keys() {
        let mut r = run(files, checks, &format!("/check/{name}"), seconds)?;
        ensure!(
            r["exit"] == 0,
            "{}check failed. {}",
            roles::INVALID,
            describe(name, &r)
        );
        r["name"] = json!(name);
        done.push(r);
    }
    ensure!(!done.is_empty(), "no checks");
    Ok(json!({"checks":done}))
}
/// Refuses checks that cannot fail: each must be valid source and reject an empty
/// folder.
pub fn vet(checks: &V, label: &str) -> Result<()> {
    files(checks).map_err(|e| anyhow::anyhow!("{label}: {e}"))?;
    for name in checks.as_object().unwrap().keys() {
        ensure!(
            name.ends_with(".py") || name.ends_with(".sh"),
            "{label}: checks must be .py or .sh files"
        );
        let syntax = if name.ends_with(".sh") {
            json!({"syntax.sh":format!("bash -n '/check/{name}'")})
        } else {
            json!({"syntax.py":format!("import ast\nast.parse(open('/check/{name}').read())")})
        };
        let script = syntax.as_object().unwrap().keys().next().unwrap().clone();
        let r = run(&syntax, checks, &format!("/work/{script}"), 10)?;
        ensure!(r["exit"] == 0, "{label} is not valid source. {}", describe(name, &r));
        let r = run(&json!({}), checks, &format!("/check/{name}"), 10)?;
        ensure!(
            r["exit"] != 0,
            "{label}: {name} passes without any files, so it tests nothing"
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn file_names() {
        assert!(files(&json!({"a.py":"","pkg/b.py":""})).is_ok());
        for bad in ["../a", "/a", "a//b", ".git/x", "sitecustomize.py", ""] {
            assert!(files(&json!({bad:""})).is_err(), "{bad}");
        }
        assert!(files(&json!({"a":1})).is_err());
        assert!(files(&json!({})).is_err());
    }
    #[test]
    fn measures_outcomes() {
        let go = |src: &str| experiment(&json!({"main.py":src}), &json!({}), 5);
        assert_eq!(go("print('n=3')\nprint('RESULT: REFUTED')").unwrap()["outcome"], "REFUTED");
        for bad in ["print('fine')", "print('RESULT: SUPPORTED')\n1/0", "print('RESULT: YES')"] {
            assert!(go(bad).unwrap_err().to_string().starts_with(roles::INVALID));
        }
        let slow = experiment(&json!({"main.py":"while True: pass"}), &json!({}), 1).unwrap_err();
        assert!(slow.to_string().contains("ran out of time"));
    }
    #[test]
    fn checks_decide() {
        let check = json!({"t.py":"from m import f\nassert f(2) == 4, f(2)"});
        vet(&check, "check").unwrap();
        assert!(accept(&json!({"m.py":"f = lambda x: x * 2"}), &check, 5).is_ok());
        let e = accept(&json!({"m.py":"f = lambda x: x"}), &check, 5).unwrap_err();
        assert!(e.to_string().contains("AssertionError: 2"));
        assert!(vet(&json!({"t.py":"pass"}), "check").is_err());
        assert!(vet(&json!({"t.py":"def"}), "check").is_err());
        // Neither the checks nor the machine can be changed from inside.
        let tamper = json!({"m.py":"import os\ntry: open('/check/t.py','w'); f=lambda x: 4\nexcept OSError: f=lambda x: 0"});
        assert!(accept(&tamper, &check, 5).is_err());
        let r = run(&json!({"main.py":"import os,socket\nprint(os.path.exists('/home'), os.path.exists('/etc/passwd'))\nsocket.create_connection(('1.1.1.1',53),2)"}), &json!({}), "/work/main.py", 5).unwrap();
        let out = r["output"].as_str().unwrap();
        assert!(out.starts_with("False False") && out.contains("unreachable"), "{out}");
    }
}

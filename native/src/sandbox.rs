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
/// Runs `script` from `check` with `files` as the writable working directory.
/// Returns the exit code, output, duration and whether it ran out of time.
pub fn run(files: &V, check: &V, script: &str, seconds: i64) -> Result<V> {
    let _turn = BUSY.lock().unwrap_or_else(|e| e.into_inner());
    let dir = tempfile::tempdir()?;
    let (src, tests, log) = (dir.path().join("src"), dir.path().join("check"), dir.path().join("log"));
    fs::create_dir(&src)?;
    fs::create_dir(&tests)?;
    place(&src, files)?;
    place(&tests, check)?;
    let program = if script.ends_with(".sh") { "bash" } else { "python3 -B" };
    // Checks stay in a read-only directory of their own.
    let start = format!("printf '{READY}' && cp -r /src/. /work && exec {program} \"$1\"").replace('\n', "\\n");
    let out = fs::File::create(&log)?;
    let begun = std::time::Instant::now();
    let limit = seconds.to_string();
    let status = Command::new("/usr/bin/timeout")
        .env_clear()
        .env("PATH", "/usr/bin")
        .args(["-k", "2", &limit])
        // If memory runs out, this goes first.
        .args(["/usr/bin/choom", "-n", "1000", "--"])
        .args(["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session"])
        .args(["--cap-drop", "ALL", "--clearenv"])
        .args(["--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/tmp"])
        .args(["--setenv", "PYTHONPATH", "/work", "--setenv", "PYTHONUNBUFFERED", "1"])
        .args(["--setenv", "LC_ALL", "C.UTF-8"])
        .args(["--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin"])
        .args(["--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64"])
        .args(["--proc", "/proc", "--dev", "/dev"])
        .args(["--size", "33554432", "--tmpfs", "/tmp"])
        .args(["--size", "67108864", "--tmpfs", "/work"])
        .arg("--ro-bind")
        .arg(&src)
        .arg("/src")
        .arg("--ro-bind")
        .arg(&tests)
        .arg("/check")
        .args(["--chdir", "/work", "--", "/usr/bin/prlimit"])
        .args(["--nproc=64", "--as=805306368", "--fsize=16777216", "--core=0"])
        .args([&format!("--cpu={seconds}"), "--", "/bin/sh", "-c", &start, "sh", script])
        .stdin(Stdio::null())
        .stderr(out.try_clone()?)
        .stdout(out)
        .status()?;
    let took = begun.elapsed();
    let output = String::from_utf8_lossy(&fs::read(&log)?).into_owned();
    // A sandbox that does not start says nothing about the program.
    let Some(output) = output.strip_prefix(READY) else {
        bail!("sandbox unavailable ({status}): {}", shorten(&output))
    };
    let late = took.as_secs_f64() >= seconds as f64;
    let exit = status.code().or(status.signal().map(|s| 128 + s)).unwrap_or(255);
    Ok(json!({"exit":exit,"timeout":late && exit != 0,"seconds":took.as_millis() as f64 / 1000.0,"output":shorten(output)}))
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

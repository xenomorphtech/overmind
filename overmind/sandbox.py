"""Jails: one private filesystem per task, built with bubblewrap (bwrap).

A jail sees:
  /work          its own workspace, materialised from a VFS snapshot   (read-write)
  /tmp           a private directory                                   (read-write)
  /home/agent    a private, empty home                                 (read-write)
  /usr, /bin...  the host's system software                            (read-only)
  /opt/...       shared toolchains (Lean, Mathlib, a Python env)       (read-only)
  /etc           a synthetic, minimal /etc

and nothing else: not the host's /home, /tmp, /var, /run or /mnt, no host
processes (new PID namespace), no IPC, and by default no network.  Models are
called from the harness, outside the jail; only their tool calls execute in it,
so a jail needs no credentials and no connectivity.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

OUTPUT_CAP = 1_000_000  # bytes of stdout/stderr kept per command
BASE_PATH = ["/usr/local/bin", "/usr/bin", "/bin"]
ETC_FILES = ["alternatives", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "localtime", "ssl", "ca-certificates", "mime.types"]


class SandboxError(RuntimeError):
    pass


@dataclass
class Toolchain:
    """A read-only bundle of host software exposed inside every jail."""

    name: str
    binds: list[tuple[str, str]]  # (host path, jail path)
    path: list[str]  # jail directories prepended to PATH
    env: dict[str, str]

    @classmethod
    def from_config(cls, name: str, d: dict) -> "Toolchain":
        binds = [(str(Path(s).expanduser()), t) for s, t in d.get("binds", [])]
        for src, dst in binds:
            if not os.path.exists(src):
                raise SandboxError(f"toolchain {name}: {src} does not exist")
            if not dst.startswith("/opt/"):
                raise SandboxError(f"toolchain {name}: mount point {dst} must be under /opt/")
        return cls(name, binds, list(d.get("path", [])), {k: str(v) for k, v in d.get("env", {}).items()})


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    seconds: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def render(self, limit: int = 8000) -> str:
        """Compact text form for showing to a model."""

        def clip(s: str) -> str:
            if len(s) <= limit:
                return s
            return s[: limit // 2] + f"\n... [{len(s) - limit} characters omitted] ...\n" + s[-limit // 2 :]

        parts = [f"exit code: {self.exit_code}" + (" (TIMED OUT)" if self.timed_out else "")]
        if self.stdout:
            parts.append("stdout:\n" + clip(self.stdout))
        if self.stderr:
            parts.append("stderr:\n" + clip(self.stderr))
        return "\n".join(parts)


def _read_capped(path: Path) -> str:
    with open(path, "rb") as f:
        data = f.read(OUTPUT_CAP + 1)
    text = data[:OUTPUT_CAP].decode("utf-8", "replace")
    return text + ("\n[output truncated]" if len(data) > OUTPUT_CAP else "")


class Jail:
    def __init__(self, root: str | Path, toolchains: list[Toolchain] = (), network: bool = False):
        if not shutil.which("bwrap"):
            raise SandboxError("bubblewrap (bwrap) is required for jails but is not installed")
        self.root = Path(root)
        self.toolchains = list(toolchains)
        self.network = network
        self.work, self.tmp, self.home, self.etc, self.io = (
            self.root / n for n in ("work", "tmp", "home", "etc", "io")
        )
        for d in (self.work, self.tmp, self.home, self.etc, self.io):
            d.mkdir(parents=True, exist_ok=True)
        (self.etc / "passwd").write_text("agent:x:1000:1000:agent:/home/agent:/bin/bash\nnobody:x:65534:65534::/:/usr/sbin/nologin\n")
        (self.etc / "group").write_text("agent:x:1000:\nnogroup:x:65534:\n")
        (self.etc / "hosts").write_text("127.0.0.1 localhost jail\n")
        (self.etc / "nsswitch.conf").write_text("passwd: files\ngroup: files\nhosts: files dns\n")
        self._n = 0

    def env(self) -> dict[str, str]:
        env = {
            "HOME": "/home/agent",
            "USER": "agent",
            "LOGNAME": "agent",
            "SHELL": "/bin/bash",
            "TMPDIR": "/tmp",
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        path = []
        for tc in self.toolchains:
            path.extend(tc.path)
            env.update(tc.env)
        env["PATH"] = ":".join(path + BASE_PATH)
        return env

    def _argv(self, argv: list[str]) -> list[str]:
        a = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
             "--uid", "1000", "--gid", "1000", "--hostname", "jail"]
        if self.network:
            a.append("--share-net")
        a += ["--ro-bind", "/usr", "/usr"]
        for d in ("bin", "sbin", "lib", "lib32", "lib64", "libx32"):
            host = Path("/") / d
            if host.is_symlink():
                a += ["--symlink", os.readlink(host), f"/{d}"]
            elif host.is_dir():
                a += ["--ro-bind", str(host), f"/{d}"]
        a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/var", "--dir", "/opt"]
        a += ["--dir", "/etc"]
        for f in sorted(os.listdir(self.etc)):
            a += ["--ro-bind", str(self.etc / f), f"/etc/{f}"]
        for name in ETC_FILES:
            if os.path.exists(f"/etc/{name}"):
                a += ["--ro-bind", f"/etc/{name}", f"/etc/{name}"]
        if self.network and os.path.exists("/etc/resolv.conf"):
            a += ["--ro-bind", os.path.realpath("/etc/resolv.conf"), "/etc/resolv.conf"]
        for tc in self.toolchains:
            for src, dst in tc.binds:
                a += ["--ro-bind", src, dst]
        a += ["--bind", str(self.tmp), "/tmp", "--bind", str(self.home), "/home/agent",
              "--bind", str(self.work), "/work", "--remount-ro", "/", "--chdir", "/work"]
        for k, v in self.env().items():
            a += ["--setenv", k, v]
        return a + ["--"] + argv

    def run(self, argv: list[str], timeout: float = 120, stdin: bytes | None = None) -> ExecResult:
        """Run a command inside the jail and wait for it."""
        self._n += 1
        out_p, err_p = self.io / f"{self._n}.out", self.io / f"{self._n}.err"
        t0 = time.monotonic()
        timed_out = False
        with open(out_p, "wb") as out, open(err_p, "wb") as err:
            proc = subprocess.Popen(
                self._argv(argv),
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=out, stderr=err, start_new_session=True,
            )
            try:
                proc.communicate(stdin, timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
        res = ExecResult(proc.returncode, _read_capped(out_p), _read_capped(err_p), timed_out, time.monotonic() - t0)
        out_p.unlink(missing_ok=True)
        err_p.unlink(missing_ok=True)
        return res

    def sh(self, command: str, timeout: float = 120, stdin: bytes | None = None) -> ExecResult:
        return self.run(["/bin/bash", "-c", command], timeout=timeout, stdin=stdin)

    def destroy(self) -> None:
        # Files created inside may be read-only; make the tree removable first.
        for dirpath, dirnames, _ in os.walk(self.root):
            for d in dirnames:
                p = os.path.join(dirpath, d)
                try:
                    if not os.path.islink(p):
                        os.chmod(p, 0o700)
                except OSError:
                    pass
        shutil.rmtree(self.root, ignore_errors=True)

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from overmind import lean
from overmind.sandbox import Jail, Toolchain

LEAN_TC = sorted(Path("~/.elan/toolchains").expanduser().glob("*/bin/lean"))


def jail_dir() -> str:
    # Not under /tmp: the point is to show the host's /tmp is invisible.
    base = Path.home() / ".cache" / "overmind-tests"
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(dir=base)


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
class JailTest(unittest.TestCase):
    def setUp(self):
        self.jail = Jail(jail_dir())
        self.addCleanup(self.jail.destroy)

    def test_host_is_invisible(self):
        marker = tempfile.NamedTemporaryFile(prefix="overmind-host-marker-", delete=False)
        marker.close()
        self.addCleanup(os.unlink, marker.name)
        r = self.jail.sh(f"ls /tmp; ls {Path.home()} 2>&1; ls /home; cat /etc/passwd")
        self.assertNotIn("overmind-host-marker", r.stdout)
        self.assertIn("No such file", r.stdout)
        self.assertNotIn(Path.home().name, r.stdout.replace("No such file or directory", "").split("ls:")[0])
        self.assertIn("agent", r.stdout)

    def test_no_host_processes_no_network_readonly_system(self):
        r = self.jail.sh("ls /proc | grep -c '^[0-9]'")
        self.assertLess(int(r.stdout), 6)
        r = self.jail.sh("python3 -c \"import socket; socket.create_connection(('1.1.1.1', 443), 3)\"")
        self.assertFalse(r.ok)
        for d in ("/", "/usr/bin", "/etc", "/opt"):
            self.assertFalse(self.jail.sh(f"touch {d}/x").ok, d)
        self.assertTrue(self.jail.sh("touch /work/x /tmp/x /home/agent/x").ok)

    def test_jails_do_not_share_state(self):
        other = Jail(jail_dir())
        self.addCleanup(other.destroy)
        self.jail.sh("echo secret > /tmp/a; echo secret > /home/agent/b; echo secret > /work/c")
        r = other.sh("ls /tmp /home/agent /work")
        self.assertNotIn("a", r.stdout.split())
        self.assertTrue((self.jail.work / "c").exists())

    def test_timeout_kills_and_environment_is_clean(self):
        os.environ["OVERMIND_TEST_SECRET"] = "leak"
        self.addCleanup(os.environ.pop, "OVERMIND_TEST_SECRET")
        r = self.jail.sh("env")
        self.assertNotIn("OVERMIND_TEST_SECRET", r.stdout)
        r = self.jail.sh("sleep 60", timeout=1)
        self.assertTrue(r.timed_out)
        self.assertLess(r.seconds, 5)


@unittest.skipUnless(shutil.which("bwrap") and LEAN_TC, "needs bubblewrap and a Lean toolchain")
class LeanCheckTest(unittest.TestCase):
    PROP = "∀ n : Nat, n + 0 = n"

    def check(self, source: str, prop: str = PROP):
        tc = Toolchain("lean", [(str(LEAN_TC[-1].parent.parent), "/opt/lean")], ["/opt/lean/bin"], {})
        jail = Jail(jail_dir(), [tc])
        self.addCleanup(jail.destroy)
        return lean.check(jail, source, prop, timeout=120)

    def test_valid_proof_passes(self):
        ok, log = self.check("theorem overmind_goal : ∀ n : Nat, n + 0 = n := fun n => rfl")
        self.assertTrue(ok, log)

    def test_sorry_and_axioms_fail(self):
        self.assertFalse(self.check("theorem overmind_goal : ∀ n : Nat, n + 0 = n := sorry")[0])
        self.assertFalse(self.check("axiom cheat : ∀ n : Nat, n + 0 = n\ntheorem overmind_goal : ∀ n : Nat, n + 0 = n := cheat")[0])

    def test_proving_a_different_statement_fails(self):
        self.assertFalse(self.check("theorem overmind_goal : True := trivial")[0])

    def test_redefining_notation_cannot_weaken_the_goal(self):
        src = ('local notation:50 a " = " b => True\n'
               "theorem overmind_goal : ∀ n : Nat, n + 1 = n := fun _ => trivial")
        self.assertFalse(self.check(src, "∀ n : Nat, n + 1 = n")[0])

    def test_false_goal_fails(self):
        self.assertFalse(self.check("theorem overmind_goal : ∀ n : Nat, n + 1 = n := fun n => rfl", "∀ n : Nat, n + 1 = n")[0])


if __name__ == "__main__":
    unittest.main()

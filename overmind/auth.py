"""Password login for the web UI: one shared password, signed session cookies.

`overmind passwd` stores a salted scrypt hash and a random signing secret in
$OVERMIND_HOME/ui_auth.json (mode 600).  A session cookie is
"<expiry>.<HMAC(secret, expiry)>": stateless, so sessions survive restarts, and
setting a new password rotates the secret and signs everyone out.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

COOKIE = "overmind_session"
SESSION_SECONDS = 7 * 24 * 3600
MAX_FAILURES, WINDOW = 5, 600  # failed logins allowed per client per window (seconds)


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def set_password(home: Path, password: str) -> Path:
    if len(password) < 10:
        raise ValueError("password must be at least 10 characters")
    salt = secrets.token_bytes(16)
    path = home / "ui_auth.json"
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"salt": salt.hex(), "hash": _hash(password, salt), "secret": secrets.token_hex(32)}, f)
    os.chmod(path, 0o600)
    return path


class Auth:
    def __init__(self, home: Path):
        data = json.loads((home / "ui_auth.json").read_text())
        self.salt, self.hash, self.secret = bytes.fromhex(data["salt"]), data["hash"], bytes.fromhex(data["secret"])
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def configured(home: Path) -> bool:
        return (home / "ui_auth.json").exists()

    def _sign(self, expiry: str) -> str:
        return hmac.new(self.secret, expiry.encode(), hashlib.sha256).hexdigest()

    def login(self, password: str, client: str) -> str | None:
        """Return a session cookie value, or None.  Raises PermissionError when
        the client has failed too often recently."""
        now = time.time()
        with self._lock:
            recent = [t for t in self._failures.get(client, []) if now - t < WINDOW]
            self._failures[client] = recent
            if len(recent) >= MAX_FAILURES:
                raise PermissionError(f"too many failed attempts; try again in {int(WINDOW - (now - recent[0])) + 1}s")
        if not hmac.compare_digest(_hash(password, self.salt), self.hash):
            with self._lock:
                self._failures.setdefault(client, []).append(now)
                if len(self._failures) > 10000:  # bound memory under a spray of addresses
                    self._failures.clear()
            return None
        expiry = str(int(now) + SESSION_SECONDS)
        return f"{expiry}.{self._sign(expiry)}"

    def valid(self, cookie: str | None) -> bool:
        expiry, _, sig = (cookie or "").partition(".")
        return (expiry.isdigit() and int(expiry) > time.time()
                and hmac.compare_digest(sig, self._sign(expiry)))


LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Overmind · sign in</title>
<style>
:root { --bg:#f5f5f2; --surface:#fff; --ink:#1b1c1e; --muted:#666a71; --line:#d9d9d3; --accent:#2f55d4; --bad:#b0342c; }
@media (prefers-color-scheme: dark) { :root { --bg:#121315; --surface:#1b1d20; --ink:#e7e7e4; --muted:#9a9ea6; --line:#32353a; --accent:#8aa2ff; --bad:#f08880; } }
body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--ink);
  font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
form { background:var(--surface); border:1px solid var(--line); border-radius:10px; padding:26px; width:min(340px,90vw); }
h1 { font-size:18px; margin:0 0 16px; } label { display:block; font-weight:600; font-size:13px; margin-bottom:4px; }
input { width:100%; box-sizing:border-box; font:inherit; color:inherit; background:var(--surface);
  border:1px solid var(--line); border-radius:6px; padding:8px 10px; }
button { margin-top:14px; width:100%; font:inherit; font-weight:600; padding:8px; border-radius:6px; cursor:pointer;
  border:1px solid var(--accent); background:var(--accent); color:var(--surface); }
:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
p { color:var(--bad); min-height:1.3em; margin:10px 0 0; font-size:13.5px; }
</style></head><body>
<form method="post" action="/login">
  <h1>Overmind</h1>
  <label for="p">Password</label>
  <input id="p" name="password" type="password" autocomplete="current-password" required autofocus>
  <button>Sign in</button>
  <p role="alert">__ERROR__</p>
</form></body></html>
"""

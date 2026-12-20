"""Per-provider network policy shared by the UI, CLI and worker processes."""
import base64
import fcntl
import json
import os
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .models.base import ModelError


def provider(name, cfg):
    if cfg.get("provider"):
        return cfg["provider"]
    if cfg.get("backend") == "codex":
        return "openai"
    if cfg.get("base_url"):
        host = urlsplit(cfg["base_url"]).hostname
        return {"api.openai.com": "openai", "api.anthropic.com": "anthropic"}.get(host, host or name)
    # Use a stable key even when an endpoint is temporarily unavailable.
    return (cfg.get("base_url_env") or "").removesuffix("_BASE_URL").lower() or name


def parse_proxy(value):
    try:
        if not isinstance(value, str) or not value or len(value) > 2048 or any(
                c.isspace() or ord(c) < 32 or c in "\\?#" for c in value):
            raise ValueError
        p = urlsplit(value)
        if p.scheme not in ("http", "https") or not p.hostname or p.path not in ("", "/") or p.port == 0:
            raise ValueError
        host = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
        endpoint = f"{p.scheme}://{host}" + (f":{p.port}" if p.port else "")
        headers = {}
        if p.username is not None:
            if not p.username or p.password is None:
                raise ValueError
            login = unquote(p.username) + ":" + unquote(p.password)
            headers["Proxy-Authorization"] = "Basic " + base64.b64encode(login.encode()).decode()
        return endpoint, headers
    except (ValueError, UnicodeError):
        raise ValueError("Use http://host:port or https://host:port, optionally with user:password@") from None


def read_routes(home):
    try:
        data = json.loads((Path(home) / "provider-routes.json").read_text())
        if not isinstance(data, dict):
            raise ValueError
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ValueError("Cannot read provider routes") from None


def settings(cfg, updates=None):
    groups = {}
    for name, model in cfg["models"].items():
        if model.get("backend") in ("codex", "openai_chat"):
            groups.setdefault(provider(name, model), []).append(name)
    home = cfg.home
    if updates is not None:
        if not isinstance(updates, dict) or not updates.keys() <= groups.keys():
            raise ValueError("Unknown provider")
        with (home / "provider-routes.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = read_routes(home)
            for key, entry in updates.items():
                if not isinstance(entry, dict) or entry.get("mode") not in ("system", "direct", "proxy"):
                    raise ValueError("Unknown route")
                mode = entry["mode"]
                if mode == "proxy":
                    value = entry.get("url")
                    parse_proxy(value)
                    try:
                        import urllib3
                    except ImportError:
                        raise ValueError("Install the proxy extra to enable proxy routing") from None
                    data[key] = value
                elif mode == "direct":
                    data[key] = "direct"
                else:
                    data.pop(key, None)
            with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as f:
                try:
                    json.dump(data, f)
                    f.flush()
                    os.fsync(f.fileno())
                    os.replace(f.name, home / "provider-routes.json")
                finally:
                    Path(f.name).unlink(missing_ok=True)
    data = read_routes(home)
    rows = []
    for key, models in groups.items():
        value = data.get(key, "system")
        mode = value if value in ("system", "direct") else "proxy"
        endpoint, headers = parse_proxy(value) if mode == "proxy" else ("", {})
        rows.append(dict(provider=key, models=models, mode=mode, endpoint=endpoint, authenticated=bool(headers)))
    return rows


def route_for(home, name, cfg):
    key = provider(name, cfg)

    def route():
        try:
            value = read_routes(home).get(key, "system")
            if value not in ("system", "direct"):
                parse_proxy(value)
            return value
        except ValueError:
            raise ModelError(f"Invalid routing settings for {key}") from None
    return route


def open_request(req, timeout, route):
    if route == "system":
        return urllib.request.urlopen(req, timeout=timeout)
    if route == "direct":
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout)
    return proxy_request(req, timeout, route)


def proxy_request(req, timeout, route):
    # ProxyManager connects only to this proxy, including for NO_PROXY hosts.
    # HTTPS targets use CONNECT, with separate proxy and origin headers.
    try:
        import urllib3
    except ImportError:
        raise ModelError("Proxy transport unavailable. Install the proxy extra.") from None
    endpoint, proxy_headers = parse_proxy(route)
    try:
        manager = urllib3.ProxyManager(endpoint, proxy_headers=proxy_headers)
        response = manager.request("POST", req.full_url, body=req.data, headers=dict(req.header_items()),
                                   timeout=timeout, retries=False, redirect=False, preload_content=False)
    except (urllib3.exceptions.HTTPError, OSError, ValueError) as exc:
        raise urllib.error.URLError(f"proxy connection failed ({type(exc).__name__})") from None
    if not 200 <= response.status < 300:
        response.close()
        manager.clear()
        # Never include a proxy's response body or credentials in diagnostic logs.
        raise urllib.error.HTTPError(req.full_url, response.status, "proxied request failed", {}, None)

    @contextmanager
    def lines():
        def stream():
            try:
                yield from response
            except urllib3.exceptions.HTTPError as exc:
                raise OSError(f"proxy stream failed ({type(exc).__name__})") from None
        try:
            yield stream()
        finally:
            response.close()
            manager.clear()
    return lines()

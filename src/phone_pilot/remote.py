"""Expose the MCP server to Claude: secret URL token and a Cloudflare quick tunnel."""

from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from phone_pilot.adb import PhoneError

TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
# Cloudflare's free quick-tunnel service turns requests away when it's busy or an address has
# asked too often ("quick tunnel provisioning failed with status 429").
BUSY = re.compile(r"status 429|Too Many Requests|Tunnelstore request failed|provisioning failed|status 5\d\d", re.I)


def _retry_delays() -> list[float]:
    raw = os.environ.get("PHONE_PILOT_TUNNEL_RETRY_DELAYS", "20,45,90,180,300")
    return [float(x) for x in raw.split(",") if x.strip()]


class _Busy(Exception):
    pass


def config_dir() -> Path:
    return Path(os.environ.get("PHONE_PILOT_HOME") or Path.home() / ".config" / "phone-pilot")


def load_token(rotate: bool = False) -> str:
    """The secret part of the connector URL. Without it every request gets a 404."""
    path = config_dir() / "token"
    if not rotate and path.exists():
        token = path.read_text().strip()
        if len(token) >= 32:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token + "\n")
    os.chmod(path, 0o600)
    return token


def save_url(url: str, port: int | None = None) -> Path:
    path = config_dir() / "connector-url.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(url + "\n")
    os.chmod(path, 0o600)
    if port:
        (config_dir() / "port").write_text(f"{port}\n")
    return path


def saved_port(default: int = 8765) -> int:
    path = config_dir() / "port"
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return default


def saved_url() -> str | None:
    path = config_dir() / "connector-url.txt"
    return path.read_text().strip() if path.exists() else None


class Tunnel:
    """`cloudflared tunnel --url`: a free, account-less HTTPS address for a local port.

    The address is random and changes every time the tunnel starts.
    """

    def __init__(self, port: int):
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.url: str | None = None
        self.log: deque[str] = deque(maxlen=40)
        self.protocol: str | None = None
        self._found = threading.Event()
        self._registered = threading.Event()

    def start(self, timeout: float = 90, on_wait=None) -> str:
        """Open the tunnel, waiting and retrying while Cloudflare's free service is busy."""
        delays = _retry_delays()
        for attempt in range(len(delays) + 1):
            try:
                return self._start_once(timeout)
            except _Busy as exc:
                if attempt == len(delays):
                    raise PhoneError(
                        "Cloudflare's free tunnel service kept refusing new tunnels (it rate-limits "
                        f"them). Try again in a while.\n{exc}"
                    ) from None
                if on_wait:
                    on_wait(delays[attempt], str(exc))
                time.sleep(delays[attempt])
        raise AssertionError("unreachable")

    def _start_once(self, timeout: float) -> str:
        exe = shutil.which("cloudflared")
        if not exe:
            raise PhoneError("cloudflared isn't installed. In Termux run: pkg install cloudflared")
        self.url, self._found, self._registered = None, threading.Event(), threading.Event()
        self.proc = subprocess.Popen(
            [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        )
        threading.Thread(target=self._read, daemon=True).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._found.wait(0.5):
                return self.url  # type: ignore[return-value]
            if self.proc.poll() is not None:
                break
        self.stop()
        busy = [line for line in self.log if BUSY.search(line)]
        if busy:
            raise _Busy(busy[-1].strip())
        tail = "\n".join(list(self.log)[-8:])
        raise PhoneError(f"The Cloudflare tunnel didn't start. Is the phone online?\n{tail}")

    def _read(self) -> None:
        assert self.proc and self.proc.stderr
        for line in self.proc.stderr:
            self.log.append(line.rstrip())
            if not self._found.is_set():
                m = TUNNEL_URL.search(line)
                if m and "api.trycloudflare.com" not in m.group(0):
                    self.url = m.group(0)
                    self._found.set()
            # cloudflared prints the address before Cloudflare can actually route to it.
            if "Registered tunnel connection" in line:
                proto = re.search(r"protocol=(\w+)", line)
                self.protocol = proto.group(1) if proto else self.protocol
                self._registered.set()

    def wait_registered(self, timeout: float = 90) -> bool:
        """True once Cloudflare has a live connection to this tunnel."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._registered.wait(0.5):
                return True
            if not self.alive():
                return False
        return False

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


@dataclass
class Check:
    ok: bool
    kind: str  # ok, dns, edge, path, tls, timeout, refused, other
    detail: str = ""
    via_public_dns: bool = False  # this phone's DNS couldn't find the name; public DNS could


_INITIALIZE = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "phone-pilot-selftest", "version": "1"},
        },
    }
).encode()


class _HttpStatus(Exception):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


def _post(url: str, ip: str | None = None, timeout: float = 15) -> dict:
    """POST `initialize` to url. With `ip`, connect there but keep the name for TLS and Host,
    so a stale "doesn't exist" answer in this phone's DNS cache can't get in the way."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme == "https":
        context = ssl.create_default_context()
        port = parts.port or 443
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
        if ip:
            def connect() -> None:
                raw = socket.create_connection((ip, port), timeout)
                conn.sock = context.wrap_socket(raw, server_hostname=host)
            conn.connect = connect  # type: ignore[method-assign]
    else:
        port = parts.port or 80
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        if ip:
            def connect() -> None:
                conn.sock = socket.create_connection((ip, port), timeout)
            conn.connect = connect  # type: ignore[method-assign]
    try:
        conn.request("POST", parts.path or "/", _INITIALIZE,
                     {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
        response = conn.getresponse()
        data = response.read()
        if response.status != 200:
            raise _HttpStatus(response.status)
        return json.loads(data)
    finally:
        conn.close()


def public_dns_lookup(host: str) -> list[str]:
    """IPv4 addresses for host from public DNS-over-HTTPS (Cloudflare, then Google)."""
    if os.environ.get("PHONE_PILOT_NO_DOH"):
        return []
    for endpoint in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
        request = urllib.request.Request(
            f"{endpoint}?name={urllib.parse.quote(host)}&type=A", headers={"Accept": "application/dns-json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                answers = json.loads(response.read()).get("Answer", [])
        except (OSError, ValueError):
            continue
        ips = [a["data"] for a in answers if a.get("type") == 1]
        if ips:
            return ips
    return []


def _classify(exc: BaseException) -> Check:
    text = str(exc)
    if isinstance(exc, _HttpStatus):
        if exc.status in (502, 503, 530):
            return Check(False, "edge", f"HTTP {exc.status}: Cloudflare can't reach this phone's tunnel yet")
        if exc.status == 404:
            return Check(False, "path", "HTTP 404: the secret part of the URL doesn't match this server")
        return Check(False, "other", text)
    if isinstance(exc, socket.gaierror):
        return Check(False, "dns", f"this phone can't look up the address ({exc.strerror or text})")
    if isinstance(exc, ssl.SSLError):
        return Check(False, "tls", f"HTTPS certificate problem ({text})")
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return Check(False, "timeout", "no answer within 15 seconds")
    if isinstance(exc, ConnectionRefusedError):
        return Check(False, "refused", "connection refused")
    return Check(False, "other", f"{type(exc).__name__}: {text}")


def _check_once(url: str) -> Check:
    try:
        reply = _post(url)
    except Exception as exc:  # noqa: BLE001 - every failure gets classified
        result = _classify(exc)
        if result.kind != "dns":
            return result
        ips = public_dns_lookup(urllib.parse.urlsplit(url).hostname or "")
        if not ips:
            return Check(False, "dns", result.detail + "; public DNS doesn't have it yet either")
        try:
            reply = _post(url, ip=ips[0])
        except Exception as exc2:  # noqa: BLE001
            retry = _classify(exc2)
            retry.via_public_dns = True
            return retry
        if reply.get("result", {}).get("serverInfo", {}).get("name") == "phone-pilot":
            return Check(True, "ok", via_public_dns=True)
        return Check(False, "other", f"unexpected reply: {str(reply)[:200]}", via_public_dns=True)
    if reply.get("result", {}).get("serverInfo", {}).get("name") == "phone-pilot":
        return Check(True, "ok")
    return Check(False, "other", f"unexpected reply: {str(reply)[:200]}")


def verify(url: str, timeout: float = 90) -> Check:
    """Call `initialize` through the URL, as Claude will, retrying until it works or time runs out."""
    deadline = time.monotonic() + timeout
    while True:
        result = _check_once(url)
        if result.ok or result.kind in ("path", "tls") or time.monotonic() >= deadline:
            return result
        time.sleep(3)


def explain(result: Check) -> str:
    """One line for a person: what the check found and what to do."""
    if result.ok and result.via_public_dns:
        return ("works end to end. (This phone's own DNS hasn't caught up with the new address yet; "
                "that doesn't affect Claude, which looks it up separately.)")
    if result.ok:
        return "works end to end."
    advice = {
        "edge": "The tunnel hasn't finished connecting to Cloudflare (common on mobile data). Wait a "
                "minute, then run `phone-pilot check` in a new Termux session.",
        "dns": "The new address isn't in DNS yet. Wait a minute, then run `phone-pilot check`.",
        "path": "The connector URL is out of date: copy the one `phone-pilot url` prints.",
        "tls": "HTTPS certificates can't be verified on this phone. Run: pkg install ca-certificates",
        "timeout": "Requests time out. Check the phone's internet connection.",
        "refused": "Nothing is listening. Is `phone-pilot start` running?",
    }.get(result.kind, "")
    return f"failed: {result.detail}. {advice}".strip()

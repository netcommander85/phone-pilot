"""Expose the MCP server to Claude: secret URL token and a Cloudflare quick tunnel."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

from phone_pilot.adb import PhoneError

TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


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


def save_url(url: str) -> Path:
    path = config_dir() / "connector-url.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(url + "\n")
    os.chmod(path, 0o600)
    return path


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
        self._found = threading.Event()

    def start(self, timeout: float = 90) -> str:
        exe = shutil.which("cloudflared")
        if not exe:
            raise PhoneError("cloudflared isn't installed. In Termux run: pkg install cloudflared")
        self.url, self._found = None, threading.Event()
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

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def verify(url: str, timeout: float = 60) -> str | None:
    """Call `initialize` through the public URL, as Claude will. Returns None if it works."""
    body = json.dumps(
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
    deadline = time.monotonic() + timeout
    error = "no response"
    while time.monotonic() < deadline:
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.loads(response.read())
            if result.get("result", {}).get("serverInfo", {}).get("name") == "phone-pilot":
                return None
            error = f"unexpected reply: {str(result)[:200]}"
        except urllib.error.HTTPError as exc:
            error = f"HTTP {exc.code}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            error = str(getattr(exc, "reason", exc))
        time.sleep(3)  # a brand-new tunnel hostname can take a few seconds to resolve
    return error

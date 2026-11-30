"""A permanent connector address: a small relay Worker in the user's own Cloudflare account.

`phone-pilot relay setup` deploys `relay_worker.js` through Cloudflare's REST API (no Node or
wrangler needed on the phone). `phone-pilot start` then keeps a WebSocket open from the phone to
the relay, and the relay passes Claude's requests down it. The address never changes.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from importlib import resources
from typing import Any, Callable

from phone_pilot import __version__
from phone_pilot.adb import PhoneError
from phone_pilot.mcp_lite import PROTOCOL_VERSIONS, McpServer
from phone_pilot.remote import config_dir, load_token
from phone_pilot.websocket import WebSocket, WebSocketError

SCRIPT_NAME = "phone-pilot"
COMPATIBILITY_DATE = "2025-09-01"
PING_EVERY = float(os.environ.get("PHONE_PILOT_PING_EVERY", 25))  # idle links get dropped by networks
DEAD_AFTER = 70.0  # no pong for this long means the link is gone


class RelayError(PhoneError):
    pass


@dataclass
class RelayConfig:
    base: str  # https://phone-pilot.<subdomain>.workers.dev
    agent_token: str
    account_id: str = ""
    script: str = SCRIPT_NAME

    def connector_url(self) -> str:
        return f"{self.base}/{load_token()}/mcp"

    def agent_url(self) -> str:
        scheme, rest = self.base.split("://", 1)
        return f"{'wss' if scheme == 'https' else 'ws'}://{rest}/{self.agent_token}/agent"


def _path():
    return config_dir() / "relay.json"


def load_relay() -> RelayConfig | None:
    try:
        return RelayConfig(**json.loads(_path().read_text()))
    except (OSError, ValueError, TypeError):
        return None


def save_relay(cfg: RelayConfig) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), indent=2) + "\n")
    os.chmod(path, 0o600)


def forget_relay() -> bool:
    try:
        _path().unlink()
        return True
    except FileNotFoundError:
        return False


def worker_source() -> str:
    return resources.files("phone_pilot").joinpath("relay_worker.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------- Cloudflare API


class CloudflareAPI:
    def __init__(self, token: str, base: str | None = None):
        self.token = token.strip()
        self.base = (base or os.environ.get("PHONE_PILOT_CF_API") or "https://api.cloudflare.com/client/v4").rstrip("/")

    def call(self, method: str, path: str, body: Any = None, *, multipart: list | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": f"phone-pilot/{__version__}"}
        data = None
        if multipart is not None:
            boundary = "phonepilot" + secrets.token_hex(12)
            data = _encode_multipart(multipart, boundary)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                raise RelayError(f"Cloudflare API {method} {path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise RelayError(f"Couldn't reach Cloudflare's API ({getattr(exc, 'reason', exc)}). Is the phone online?") from None
        if not payload.get("success", False):
            errors = payload.get("errors") or [{"message": "unknown error"}]
            text = "; ".join(f"{e.get('code', '')} {e.get('message', '')}".strip() for e in errors)
            raise RelayError(f"Cloudflare API {method} {path}: {text}")
        return payload.get("result")


def _encode_multipart(parts: list[tuple[str, str | None, str, bytes]], boundary: str) -> bytes:
    out = bytearray()
    for name, filename, content_type, data in parts:
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        out += f"--{boundary}\r\nContent-Disposition: {disposition}\r\nContent-Type: {content_type}\r\n\r\n".encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out)


def _upload(api: CloudflareAPI, account: str, script: str, metadata: dict, source: str) -> None:
    api.call(
        "PUT",
        f"/accounts/{account}/workers/scripts/{script}",
        multipart=[
            ("metadata", None, "application/json", json.dumps(metadata).encode()),
            ("relay.mjs", "relay.mjs", "application/javascript+module", source.encode()),
        ],
    )


def deploy(
    api: CloudflareAPI,
    account: str,
    connector_token: str,
    agent_token: str,
    script: str = SCRIPT_NAME,
    say: Callable[[str], None] = print,
) -> None:
    """Upload the relay with its Durable Object and secrets. Safe to run again (updates it)."""
    metadata: dict[str, Any] = {
        "main_module": "relay.mjs",
        "compatibility_date": COMPATIBILITY_DATE,
        "bindings": [
            {"type": "durable_object_namespace", "name": "RELAY", "class_name": "PhoneRelay"},
            {"type": "secret_text", "name": "CONNECTOR_TOKEN", "text": connector_token},
            {"type": "secret_text", "name": "AGENT_TOKEN", "text": agent_token},
        ],
        # Declarative Durable Object lifecycle: provisions on first deploy, matches afterwards.
        "exports": {"PhoneRelay": {"type": "durable-object", "storage": "sqlite"}},
    }
    source = worker_source()
    try:
        _upload(api, account, script, metadata, source)
        return
    except RelayError as exc:
        if "export" not in str(exc).lower():
            raise
        say("  ...  this account wants the older Durable Object setup; using that")
    # Older flow: a one-time migration, then plain uploads.
    legacy = {k: v for k, v in metadata.items() if k != "exports"}
    try:
        _upload(api, account, script, {**legacy, "migrations": {"new_tag": "v1", "new_sqlite_classes": ["PhoneRelay"]}}, source)
    except RelayError as exc:
        if "migration" not in str(exc).lower() and "tag" not in str(exc).lower():
            raise
        _upload(api, account, script, legacy, source)  # the migration was applied before


def ensure_workers_dev(api: CloudflareAPI, account: str, script: str = SCRIPT_NAME) -> str:
    """Make sure the account has a workers.dev subdomain and the script is served on it."""
    subdomain = None
    try:
        subdomain = (api.call("GET", f"/accounts/{account}/workers/subdomain") or {}).get("subdomain")
    except RelayError:
        subdomain = None
    if not subdomain:
        last: RelayError | None = None
        for _ in range(5):
            try:
                result = api.call("PUT", f"/accounts/{account}/workers/subdomain",
                                  {"subdomain": "phone-" + secrets.token_hex(4)})
                subdomain = result["subdomain"]
                break
            except RelayError as exc:
                last = exc
        if not subdomain:
            raise RelayError(f"Couldn't create a workers.dev subdomain: {last}")
    api.call("POST", f"/accounts/{account}/workers/scripts/{script}/subdomain",
             {"enabled": True, "previews_enabled": False})
    return subdomain


def pick_account(api: CloudflareAPI, wanted: str | None = None) -> tuple[str, str]:
    accounts = api.call("GET", "/accounts") or []
    if not accounts:
        raise RelayError(
            "This API token can't see any Cloudflare account. Create it from the "
            "'Edit Cloudflare Workers' template."
        )
    if wanted:
        for a in accounts:
            if a["id"] == wanted:
                return a["id"], a.get("name", "")
        raise RelayError(f"The token can't see account {wanted}.")
    return accounts[0]["id"], accounts[0].get("name", "")


def wait_until_live(cfg: RelayConfig, timeout: float = 240) -> str | None:
    """A new workers.dev name can take a few minutes to start answering. None when it works."""
    from phone_pilot.remote import _classify, _post

    deadline = time.monotonic() + timeout
    problem = "no answer"
    while time.monotonic() < deadline:
        try:
            reply = _post(cfg.connector_url(), timeout=15)
            if "result" in reply or "error" in reply:
                return None
        except Exception as exc:  # noqa: BLE001
            problem = _classify(exc).detail
        time.sleep(5)
    return problem


# ---------------------------------------------------------------- the phone's side of the link


def status_request() -> dict:
    return {"jsonrpc": "2.0", "id": "status", "method": "phone_pilot/status"}


class RelayAgent:
    """Keeps the phone connected to its relay and answers the requests it passes down."""

    def __init__(self, cfg: RelayConfig, server: McpServer, say: Callable[[str], None] = print):
        self.cfg, self.server, self.say = cfg, server, say
        self.stop = threading.Event()
        self.connected = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="relay")
        self._ws: WebSocket | None = None

    def hello(self) -> dict:
        init = self.server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                   "params": {"protocolVersion": PROTOCOL_VERSIONS[0]}})
        tools = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {"type": "hello", "initialize": init["result"], "tools": tools["result"],
                "versions": list(PROTOCOL_VERSIONS), "version": __version__}

    def run(self) -> None:
        delay, was_up = 1.0, False
        while not self.stop.is_set():
            try:
                ws = WebSocket.connect(self.cfg.agent_url())
            except (WebSocketError, OSError) as exc:
                if was_up or delay == 1.0:
                    self.say(f"can't reach the relay ({exc}); retrying")
                was_up = False
                self.stop.wait(delay)
                delay = min(delay * 2, 30)
                continue
            self._ws = ws
            try:
                ws.send(json.dumps(self.hello()))
                self.connected.set()
                self.say("connected to the relay; Claude can reach this phone")
                was_up, delay = True, 1.0
                self._serve(ws)
            except (WebSocketError, OSError) as exc:
                if not self.stop.is_set():
                    self.say(f"relay link dropped ({exc}); reconnecting")
            finally:
                self.connected.clear()
                ws.close()
                self._ws = None
            if not self.stop.is_set():
                self.stop.wait(1)

    def _serve(self, ws: WebSocket) -> None:
        last_pong = [time.monotonic()]

        def keepalive() -> None:
            while not self.stop.wait(PING_EVERY) and not ws.closed:
                if time.monotonic() - last_pong[0] > DEAD_AFTER:
                    ws.close(4001, "no pong")
                    return
                try:
                    ws.send("ping")
                except (WebSocketError, OSError):
                    return

        threading.Thread(target=keepalive, daemon=True).start()
        while not self.stop.is_set():
            text = ws.recv()
            if text == "pong":
                last_pong[0] = time.monotonic()
                continue
            last_pong[0] = time.monotonic()
            try:
                message = json.loads(text)
            except ValueError:
                continue
            if "id" in message and "body" in message:
                self._pool.submit(self._answer, ws, message)

    def _answer(self, ws: WebSocket, message: dict) -> None:
        try:
            payload = json.loads(message["body"])
            if isinstance(payload, dict) and payload.get("method") == "phone_pilot/status":
                response: Any = {"jsonrpc": "2.0", "id": payload.get("id"),
                                 "result": {"connected": True, "version": __version__}}
            else:
                response = self.server.handle_payload(payload)
        except Exception as exc:  # noqa: BLE001 - always answer, or Claude waits for the timeout
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
        reply = {"id": message["id"], "status": 200 if response is not None else 202,
                 "body": json.dumps(response, ensure_ascii=False) if response is not None else ""}
        try:
            ws.send(json.dumps(reply, ensure_ascii=False))
        except (WebSocketError, OSError):
            pass

    def close(self) -> None:
        self.stop.set()
        if self._ws:
            self._ws.close()
        self._pool.shutdown(wait=False, cancel_futures=True)


def new_agent_token() -> str:
    return secrets.token_urlsafe(32)

"""The permanent-address relay, run for real in Cloudflare's Worker runtime (workerd, via
`wrangler dev`), with the phone side connected to it and the official MCP client on top.

Needs wrangler: set PHONE_PILOT_WRANGLER to its path (CI installs it); skipped otherwise.
"""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import anyio
import pytest
from mcp import Client

from phone_pilot import relay
from phone_pilot.controller import Controller, Settings
from phone_pilot.remote import load_token
from phone_pilot.server import build_server

WRANGLER = os.environ.get("PHONE_PILOT_WRANGLER") or shutil.which("wrangler")
pytestmark = pytest.mark.skipif(not WRANGLER, reason="needs wrangler (set PHONE_PILOT_WRANGLER)")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def worker(tmp_path_factory):
    """`wrangler dev` serving relay_worker.js with known secrets."""
    work = tmp_path_factory.mktemp("worker")
    (work / "relay.mjs").write_text(relay.worker_source())
    (work / "wrangler.json").write_text(json.dumps({
        "name": "phone-pilot-test",
        "main": "relay.mjs",
        "compatibility_date": relay.COMPATIBILITY_DATE,
        "durable_objects": {"bindings": [{"name": "RELAY", "class_name": "PhoneRelay"}]},
        "migrations": [{"tag": "v1", "new_sqlite_classes": ["PhoneRelay"]}],
    }))
    secrets = {"CONNECTOR_TOKEN": "connector-" + "c" * 30, "AGENT_TOKEN": "agent-" + "a" * 30}
    # STALE_MS: treat 2 s without pings as a vanished phone (75 s in production).
    (work / ".dev.vars").write_text("".join(f"{k}={v}\n" for k, v in {**secrets, "STALE_MS": "2000"}.items()))
    port = _free_port()
    env = {**os.environ, "WRANGLER_SEND_METRICS": "false", "CI": "1", "NO_COLOR": "1"}
    proc = subprocess.Popen(
        [WRANGLER, "dev", "--ip", "127.0.0.1", "--port", str(port), "--persist-to", str(work / "state")],
        cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    log: list[str] = []
    threading.Thread(target=lambda: [log.append(line) for line in proc.stdout], daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(base + "/", timeout=2)
        except urllib.error.HTTPError:
            break  # 404 from the worker: it's up
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(0.5)
    else:
        proc.kill()
        pytest.fail("wrangler dev didn't start:\n" + "".join(log[-40:]))
    if proc.poll() is not None:
        pytest.fail("wrangler dev exited:\n" + "".join(log[-40:]))
    yield base, secrets
    proc.terminate()
    try:
        proc.wait(15)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture
def relay_setup(worker, fake, monkeypatch):
    base, secrets = worker
    home = Path(fake.env["PHONE_PILOT_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "token").write_text(secrets["CONNECTOR_TOKEN"] + "\n")
    cfg = relay.RelayConfig(base=base, agent_token=secrets["AGENT_TOKEN"])
    assert load_token() == secrets["CONNECTOR_TOKEN"]
    return cfg


@pytest.fixture(autouse=True)
def fast_pings(monkeypatch):
    # The test relay drops phones after 2 s of silence, so ping faster than that.
    monkeypatch.setattr(relay, "PING_EVERY", 0.5)


def start_agent(cfg):
    ctl = Controller(settings=Settings(settle=0, max_image_bytes=80000))
    agent = relay.RelayAgent(cfg, build_server(ctl), say=lambda m: None)
    threading.Thread(target=agent.run, daemon=True).start()
    assert agent.connected.wait(20), "phone side never connected to the relay"
    return agent


def post(url, payload, method="POST"):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_claude_drives_the_phone_through_the_relay(relay_setup, fake):
    agent = start_agent(relay_setup)
    try:
        async def go():
            async with Client(relay_setup.connector_url()) as client:
                tools = [t.name for t in (await client.list_tools()).tools]
                tapped = await client.call_tool("phone_tap_element", {"text": "Connections", "screenshot": False})
                shot = await client.call_tool("phone_screenshot", {})
                return tools, tapped, shot

        tools, tapped, shot = anyio.run(go)
    finally:
        agent.close()
    assert "phone_screenshot" in tools
    assert not tapped.is_error and "input tap 540 1140" in fake.inputs()
    assert not shot.is_error and shot.content[1].type == "image" and len(shot.content[1].data) > 1000


def test_relay_rejects_wrong_secrets(relay_setup, worker):
    base, secrets = worker
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    assert post(f"{base}/wrong/mcp", init)[0] == 404
    assert post(f"{base}/{secrets['AGENT_TOKEN']}/mcp", init)[0] == 404  # agent secret isn't a connector
    assert post(f"{base}/{secrets['CONNECTOR_TOKEN']}/agent", None, "GET")[0] == 404
    assert post(f"{base}/{secrets['AGENT_TOKEN']}/agent", None, "GET")[0] == 426  # needs a WebSocket
    assert post(relay_setup.connector_url(), None, "GET")[0] == 405


def test_offline_phone_keeps_tools_listed_and_explains(relay_setup):
    agent = start_agent(relay_setup)  # leaves its hello (tool list) cached in the relay
    agent.close()
    time.sleep(1.5)
    status, body = post(relay_setup.connector_url(), relay.status_request())
    assert json.loads(body)["error"]["code"] == -32000

    async def go():
        async with Client(relay_setup.connector_url()) as client:
            tools = [t.name for t in (await client.list_tools()).tools]
            return client.protocol_version, tools, await client.call_tool("phone_info", {})

    version, tools, result = anyio.run(go)
    assert version == "2025-11-25" and "phone_tap" in tools
    assert result.is_error and "phone-pilot start" in result.content[0].text


def test_status_and_reconnect_after_replacement(relay_setup):
    first = start_agent(relay_setup)
    second = start_agent(relay_setup)  # a new connection replaces the old one
    try:
        status, body = post(relay_setup.connector_url(), relay.status_request())
        assert json.loads(body)["result"]["connected"] is True
    finally:
        first.close()
        second.close()


def test_large_responses_cross_the_relay(relay_setup, fake):
    """Screenshots with element lists are the biggest messages (~100-150 KB)."""
    import io
    import random

    from PIL import Image

    rng = random.Random(3)
    noisy = Image.frombytes("RGB", (1080, 2340), bytes(rng.getrandbits(8) for _ in range(1080 * 2340 * 3)))
    buf = io.BytesIO()
    noisy.save(buf, format="PNG")
    (fake.state_path.parent / "screen.png").write_bytes(buf.getvalue())
    fake.update(screen_file=str(fake.state_path.parent / "screen.png"))
    agent = start_agent(relay_setup)
    try:
        payload = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                   "params": {"name": "phone_screenshot", "arguments": {"elements": True}}}
        status, body = post(relay_setup.connector_url(), payload)
    finally:
        agent.close()
    result = json.loads(body)["result"]
    assert status == 200 and not result["isError"] and len(body) > 60000


def test_keepalive_pings_are_answered_by_the_relay(relay_setup, monkeypatch):
    """The phone pings every 25 s; Cloudflare's auto-response answers without waking the relay.
    If pongs didn't come back, the agent would declare the link dead and reconnect."""
    monkeypatch.setattr(relay, "PING_EVERY", 0.3)
    monkeypatch.setattr(relay, "DEAD_AFTER", 1.5)
    messages = []
    ctl = Controller(settings=Settings(settle=0))
    agent = relay.RelayAgent(relay_setup, build_server(ctl), say=messages.append)
    threading.Thread(target=agent.run, daemon=True).start()
    try:
        assert agent.connected.wait(20)
        time.sleep(4)
        assert agent.connected.is_set()
    finally:
        agent.close()
    assert messages == ["connected to the relay; Claude can reach this phone"], messages


def test_start_and_check_commands_in_relay_mode(relay_setup, fake):
    import sys

    relay.save_relay(relay_setup)
    env = {**os.environ, **fake.env, "PYTHONUNBUFFERED": "1", "PHONE_PILOT_PING_EVERY": "0.5"}
    proc = subprocess.Popen([sys.executable, "-m", "phone_pilot", "start"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        lines = []
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            lines.append(line)
            if line.startswith("Activity"):
                break
        output = "".join(lines)
        assert "relay: connected to the relay" in output
        assert relay_setup.connector_url() in output and "This address is permanent" in output
        assert "trycloudflare" not in output

        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "phone_press_key", "arguments": {"key": "back", "screenshot": False}}}
        status, body = post(relay_setup.connector_url(), payload)
        assert status == 200 and json.loads(body)["result"]["isError"] is False
        assert "phone_press_key key=back" in proc.stdout.readline()

        check = subprocess.run([sys.executable, "-m", "phone_pilot", "check"], env=env,
                               capture_output=True, text=True, timeout=60)
        assert "[ok] the relay is up and this phone is connected" in check.stdout
    finally:
        proc.terminate()
        proc.wait(10)
    time.sleep(1.5)
    check = subprocess.run([sys.executable, "-m", "phone_pilot", "relay", "status"], env=env,
                           capture_output=True, text=True, timeout=60)
    assert "the phone isn't connected to it" in check.stdout


def test_a_silent_phone_is_reported_offline_quickly(relay_setup, worker):
    """A connection that stopped pinging (Wi-Fi gone, Termux killed without closing) must not make
    Claude wait for the 230 s timeout. The test worker treats 2 s without pings as stale."""
    from phone_pilot.websocket import WebSocket

    silent = WebSocket.connect(relay_setup.agent_url())
    silent.send(json.dumps({"type": "hello", "initialize": {"protocolVersion": "2025-11-25"}, "tools": {"tools": []}}))
    try:
        time.sleep(2.5)
        started = time.monotonic()
        status, body = post(relay_setup.connector_url(), relay.status_request())
        assert time.monotonic() - started < 5
        assert json.loads(body)["error"]["code"] == -32000
    finally:
        silent.close()


def test_phone_dropping_mid_request_fails_fast(relay_setup):
    """The phone takes a request and then disconnects: the request ends at once, not at 230 s."""
    from phone_pilot.websocket import WebSocket

    phone = WebSocket.connect(relay_setup.agent_url())
    phone.send(json.dumps({"type": "hello", "initialize": {"protocolVersion": "2025-11-25"}, "tools": {"tools": []}}))
    assert json.loads(phone.recv())["type"] == "welcome"
    result = {}

    def call():
        result["reply"] = post(relay_setup.connector_url(), {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                                              "params": {"name": "phone_info", "arguments": {}}})

    caller = threading.Thread(target=call)
    started = time.monotonic()
    caller.start()
    assert "body" in json.loads(phone.recv())  # the relay handed the phone the request...
    phone.close()  # ...and the phone went away without answering
    caller.join(20)
    assert time.monotonic() - started < 10
    reply = json.loads(result["reply"][1])
    assert reply["result"]["isError"] and "isn't connected" in reply["result"]["content"][0]["text"]


def test_after_reboot_start_waits_for_wireless_debugging(relay_setup, fake):
    """`start --wait` (what Termux:Boot runs): the relay link comes up at once; tool calls explain
    that Wireless debugging is off; once it's switched on, the phone connects by itself."""
    import sys

    relay.save_relay(relay_setup)
    fake.update(devices=[], mdns=[], accept_connect=[])  # just rebooted: Wireless debugging off
    log = Path(fake.env["PHONE_PILOT_HOME"]) / "boot.log"
    env = {**os.environ, **fake.env, "PYTHONUNBUFFERED": "1", "PHONE_PILOT_PING_EVERY": "0.5",
           "PHONE_PILOT_LOCAL": "1", "PHONE_PILOT_LOCAL_PORTS": "1-1", "PHONE_PILOT_WAIT_INTERVAL": "0.5"}
    proc = subprocess.Popen([sys.executable, "-m", "phone_pilot", "start", "--wait", "--log", str(log)], env=env)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "phone_info", "arguments": {}}}
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and "connected to the relay" not in (log.read_text() if log.exists() else ""):
            time.sleep(0.3)
        assert "waiting for the phone" in log.read_text()
        result = json.loads(post(relay_setup.connector_url(), call)[1])["result"]
        assert result["isError"] and "Wireless debugging is ON" in result["content"][0]["text"]

        # The user taps the Wireless debugging tile:
        fake.update(mdns=["adb-R5CY\t_adb-tls-connect._tcp\t192.168.1.42:41234"], accept_connect=["127.0.0.1:41234"])
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and "connected to the phone" not in log.read_text():
            time.sleep(0.3)
        assert "connected to the phone (SM-S936B, 127.0.0.1:41234)" in log.read_text()
        result = json.loads(post(relay_setup.connector_url(), call)[1])["result"]
        assert not result["isError"] and "Galaxy S25+" in result["content"][0]["text"]
    finally:
        proc.terminate()
        proc.wait(10)

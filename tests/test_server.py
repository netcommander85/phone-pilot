"""End to end: drive phone-pilot's own MCP server with the official MCP SDK client,
over stdio (desktop apps) and Streamable HTTP (the claude.ai connector path)."""

import base64
import io
import json
import os
import sys
import urllib.error
import urllib.request

import anyio
import pytest
from mcp import Client, ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

from phone_pilot.controller import Controller, Settings
from phone_pilot.mcp_lite import make_http_server, run_http_in_background
from phone_pilot.server import build_server

CALLS = [
    ("phone_screenshot", {}),
    ("phone_tap_element", {"text": "Connections", "screenshot": False}),
    ("phone_tap", {"x": 5000, "y": 10}),
    ("phone_tap", {"x": "left", "y": 10}),
    ("phone_open_app", {"name": "WhatsApp"}),
    ("phone_ui_elements", {}),
]


def _check_results(results, fake):
    assert "phone_screenshot" in results["tools"] and "phone_shell" not in results["tools"]
    assert "Never type passwords" in results["instructions"]

    shot = results["phone_screenshot"][0]
    assert not shot.is_error
    text, image = shot.content
    assert "724x1568" in text.text
    assert image.mime_type == "image/jpeg"
    assert Image.open(io.BytesIO(base64.b64decode(image.data))).size == (724, 1568)

    tapped = results["phone_tap_element"][0]
    assert not tapped.is_error and len(tapped.content) == 1
    assert "input tap 540 1140" in fake.inputs()

    outside, bad_type = results["phone_tap"]
    assert outside.is_error and "outside the 724x1568 screenshot" in outside.content[0].text
    assert bad_type.is_error and "x must be a number" in bad_type.content[0].text

    opened = results["phone_open_app"][0]
    assert not opened.is_error and opened.content[1].type == "image"
    assert "Opened WhatsApp (com.whatsapp)" in opened.content[0].text

    assert "elements" in results["phone_ui_elements"][0].content[0].text


async def _run_session(session, calls):
    results = {"tools": [t.name for t in (await session.list_tools()).tools]}
    for name, args in calls:
        results.setdefault(name, []).append(await session.call_tool(name, args))
    return results


def _stdio_params(env):
    return StdioServerParameters(command=sys.executable, args=["-m", "phone_pilot", "serve"], env={**os.environ, **env})


def test_stdio_with_initialize_handshake(fake):
    async def go():
        async with stdio_client(_stdio_params(fake.env)) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.protocol_version == "2025-11-25"
                assert init.server_info.name == "phone-pilot"
                results = await _run_session(session, CALLS)
                results["instructions"] = init.instructions
                return results

    _check_results(anyio.run(go), fake)


def test_stdio_with_auto_negotiating_client(fake):
    """mcp.Client probes the newer `server/discover` first, then falls back to initialize."""

    async def go():
        async with Client(_stdio_params(fake.env)) as client:
            tools = await client.list_tools()
            result = await client.call_tool("phone_press_key", {"key": "back", "screenshot": False})
            return client.protocol_version, [t.name for t in tools.tools], result

    version, tools, result = anyio.run(go)
    assert version == "2025-11-25" and "phone_press_key" in tools
    assert not result.is_error and fake.inputs()[-1] == "input keyevent KEYCODE_BACK"


def test_shell_tool_only_when_enabled(fake):
    async def go():
        async with Client(_stdio_params({**fake.env, "PHONE_PILOT_ALLOW_SHELL": "1"})) as client:
            names = [t.name for t in (await client.list_tools()).tools]
            return names, await client.call_tool("phone_shell", {"command": "echo hi"})

    names, result = anyio.run(go)
    assert "phone_shell" in names and result.content[0].text.strip() == "hi"


@pytest.fixture
def http_server(fake):
    ctl = Controller(settings=Settings.from_env({**fake.env, "PHONE_PILOT_MAX_IMAGE_BYTES": "80000"}))
    calls = []
    server = build_server(ctl, on_call=lambda name, args: calls.append(name))
    httpd = make_http_server(server, "127.0.0.1", 0, "/s3cret-token/mcp")
    run_http_in_background(httpd)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, calls
    httpd.shutdown()


def test_http_with_official_client(fake, http_server):
    base, calls = http_server

    async def go():
        async with Client(f"{base}/s3cret-token/mcp") as client:
            results = {"instructions": client.instructions}
            results.update(await _run_session(client, CALLS))
            return results

    _check_results(anyio.run(go), fake)
    assert calls[:2] == ["phone_screenshot", "phone_tap_element"]


def _post(url, payload, method="POST"):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_http_secret_path_and_protocol_edges(http_server):
    base, calls = http_server
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    assert _post(f"{base}/mcp", init)[0] == 404  # no token, no service
    assert _post(f"{base}/wrong-token/mcp", init)[0] == 404
    assert _post(f"{base}/.well-known/oauth-protected-resource", None, "GET")[0] == 404
    status, body = _post(f"{base}/s3cret-token/mcp", init)
    assert status == 200 and json.loads(body)["result"]["protocolVersion"] == "2025-06-18"
    assert _post(f"{base}/s3cret-token/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})[0] == 202
    assert _post(f"{base}/s3cret-token/mcp", None, "GET")[0] == 405
    status, body = _post(f"{base}/s3cret-token/mcp", {"jsonrpc": "2.0", "id": 2, "method": "server/discover"})
    assert json.loads(body)["error"]["code"] == -32601
    assert calls == []


def test_connector_screenshots_fit_the_result_limit(fake, http_server):
    """claude.ai caps a tool result at ~150k characters; a noisy screen must still fit."""
    import random

    from PIL import Image as PILImage

    rng = random.Random(1)
    noisy = PILImage.frombytes("RGB", (1080, 2340), bytes(rng.getrandbits(8) for _ in range(1080 * 2340 * 3)))
    buf = io.BytesIO()
    noisy.save(buf, format="PNG")
    (fake.state_path.parent / "screen.png").write_bytes(buf.getvalue())
    fake.update(screen_file=str(fake.state_path.parent / "screen.png"))

    base, _ = http_server
    payload = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
               "params": {"name": "phone_screenshot", "arguments": {"elements": True}}}
    status, body = _post(f"{base}/s3cret-token/mcp", payload)
    assert status == 200
    result = json.loads(body)["result"]
    assert not result["isError"]
    size = sum(len(c.get("text", "")) + len(c.get("data", "")) for c in result["content"])
    assert size < 150_000, size
    text = result["content"][0]["text"]
    width, height = (int(v) for v in text.split("Screenshot is ")[1].split(";")[0].split("x"))
    image = Image.open(io.BytesIO(base64.b64decode(result["content"][1]["data"])))
    assert image.size == (width, height)  # the coordinates Claude is told match the image it gets

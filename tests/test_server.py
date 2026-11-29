"""End to end: start the real MCP server over stdio and drive it like Claude would."""

import base64
import io
import os
import sys

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image


async def _session_calls(env, calls):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "phone_pilot", "serve"], env={**os.environ, **env}
    )
    results = {}
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            results["instructions"] = init.instructions
            results["tools"] = [t.name for t in (await session.list_tools()).tools]
            for name, args in calls:
                results.setdefault(name, []).append(await session.call_tool(name, args))
    return results


def test_mcp_end_to_end(fake):
    calls = [
        ("phone_screenshot", {}),
        ("phone_tap_element", {"text": "Connections", "screenshot": False}),
        ("phone_tap", {"x": 5000, "y": 10}),
        ("phone_open_app", {"name": "WhatsApp"}),
        ("phone_ui_elements", {}),
    ]
    results = anyio.run(_session_calls, fake.env, calls)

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

    bad = results["phone_tap"][0]
    assert bad.is_error and "outside the 724x1568 screenshot" in bad.content[0].text

    opened = results["phone_open_app"][0]
    assert not opened.is_error and opened.content[1].type == "image"
    assert "Opened WhatsApp (com.whatsapp)" in opened.content[0].text

    assert "elements" in results["phone_ui_elements"][0].content[0].text


def test_shell_tool_only_when_enabled(fake):
    results = anyio.run(
        _session_calls, {**fake.env, "PHONE_PILOT_ALLOW_SHELL": "1"}, [("phone_shell", {"command": "echo hi"})]
    )
    assert "phone_shell" in results["tools"]
    assert results["phone_shell"][0].content[0].text.strip() == "hi"

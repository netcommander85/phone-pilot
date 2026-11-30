"""Checks against a real Android device or emulator (CI boots an Android 15 emulator).

Skipped unless PHONE_PILOT_DEVICE_TESTS=1. Screenshots go to $ARTIFACT_DIR for a look afterwards.
"""

import os
import re
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("PHONE_PILOT_DEVICE_TESTS") != "1", reason="needs a real Android device or emulator"
)

ARTIFACTS = Path(os.environ.get("ARTIFACT_DIR", "device-artifacts"))


def save(name: str, result) -> None:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    if result.image:
        (ARTIFACTS / f"{name}.jpg").write_bytes(result.image)
    (ARTIFACTS / f"{name}.txt").write_text(result.text)


@pytest.fixture(scope="module")
def ctl():
    from phone_pilot.controller import Controller, Settings

    controller = Controller(settings=Settings(settle=1.2, max_image_bytes=80000))
    controller.unlock()
    controller.press_key("home", screenshot=False)
    time.sleep(1)
    return controller


def editable(ctl):
    return [e for e in ctl._load_elements() if e.editable]


def test_info_and_screenshot(ctl):
    info = ctl.info()
    save("info", info)
    assert "Android" in info.text and "Display:" in info.text
    shot = ctl.screenshot(with_elements=True)
    save("home", shot)
    assert shot.image and "completely dark" not in shot.text
    assert len(shot.image) <= 80000


def test_open_settings_tap_and_back(ctl):
    ctl.open_app("settings", screenshot=False)
    time.sleep(2)
    assert ctl.phone.foreground().package == "com.android.settings"
    listing = ctl.ui_elements().text
    save("settings", ctl.screenshot(with_elements=True))
    assert re.search(r"Network|Display|Battery", listing)
    ctl.tap_element(text="Network & internet", screenshot=False)
    time.sleep(1.5)
    inner = ctl.ui_elements().text
    save("network", ctl.screenshot())
    assert re.search(r"Internet|Airplane|SIM", inner)
    ctl.press_key("back", screenshot=False)
    time.sleep(1)
    assert re.search(r"Network & internet", ctl.ui_elements().text)


def test_scroll_reveals_more(ctl):
    ctl.open_app("settings", screenshot=False)
    time.sleep(1.5)
    before = {e.label for e in ctl._load_elements()}
    ctl.scroll("down", amount=0.7, screenshot=False)
    time.sleep(1)
    after = {e.label for e in ctl._load_elements()}
    save("scrolled", ctl.screenshot())
    assert after - before, "scrolling showed nothing new"


def test_typing_special_characters_lands_exactly(ctl):
    ctl.open_app("settings", screenshot=False)
    time.sleep(1.5)
    try:
        ctl.tap_element(text="Search settings", screenshot=False)
    except Exception:
        pytest.skip("this Settings build has no search bar")
    time.sleep(2)
    if not editable(ctl):
        pytest.skip("no text field appeared")
    text = "it's 5% off & \"more\" (a|b) $HOME `x` 100%s"
    result = ctl.type_text(text, screenshot=False)
    print("type_text said:", result.text)  # shows whether keys were dropped and repaired
    assert "WARNING" not in result.text
    time.sleep(1)
    fields = editable(ctl)
    save("typed", ctl.screenshot())
    assert any(f.text == text for f in fields), [f.text for f in fields]
    ctl.type_text("battery", clear=True, screenshot=False)
    time.sleep(1)
    assert any(f.text == "battery" for f in editable(ctl)), [f.text for f in editable(ctl)]
    ctl.press_key("back", times=2, screenshot=False)


def test_notifications_are_readable(ctl):
    ctl.phone.shell("cmd notification post -S bigtext -t 'CI title' ci_tag 'Hello from the phone-pilot test'")
    time.sleep(1)
    text = ctl.notifications("read").text
    save("notifications", ctl.notifications("read"))
    assert "CI title" in text and "Hello from the phone-pilot test" in text
    opened = ctl.notifications("open")
    save("shade", opened)
    ctl.notifications("close")


def test_home_key_and_launcher(ctl):
    ctl.press_key("home", screenshot=False)
    time.sleep(1)
    assert "launcher" in (ctl.phone.foreground().package or "")


def test_mcp_server_drives_the_device():
    """The full stack: MCP over HTTP with the official client, against the real device."""
    import anyio
    from mcp import Client

    from phone_pilot.controller import Controller, Settings
    from phone_pilot.mcp_lite import make_http_server, run_http_in_background
    from phone_pilot.server import build_server

    ctl = Controller(settings=Settings(max_image_bytes=80000))
    ctl.phone.shell("am force-stop com.android.settings")  # earlier tests left it scrolled/searching
    httpd = make_http_server(build_server(ctl), "127.0.0.1", 0, "/t0ken/mcp")
    run_http_in_background(httpd)

    async def go():
        async with Client(f"http://127.0.0.1:{httpd.server_address[1]}/t0ken/mcp") as client:
            opened = await client.call_tool("phone_open_app", {"name": "Settings"})
            listed = await client.call_tool("phone_ui_elements", {"query": "network"})
            return opened, listed

    try:
        opened, listed = anyio.run(go)
    finally:
        httpd.shutdown()
    assert not opened.is_error and opened.content[1].type == "image"
    assert "Network" in listed.content[0].text

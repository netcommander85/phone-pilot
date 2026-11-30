import base64
import io

import pytest
from PIL import Image

from phone_pilot.adb import PhoneError
from phone_pilot.controller import Controller, Settings


def test_screenshot_is_scaled_and_described(ctl, fake):
    shot = ctl.screenshot()
    img = Image.open(io.BytesIO(shot.image))
    assert img.size == (724, 1568) and shot.mime == "image/jpeg"
    assert "724x1568" in shot.text and "com.android.settings" in shot.text


def test_screenshot_with_elements_lists_and_numbers(ctl):
    shot = ctl.screenshot(with_elements=True)
    assert "[5] LinearLayout {Connections" in shot.text


def test_black_screen_is_flagged(ctl, fake):
    fake.update(screen_on=False)
    assert "completely dark" in ctl.screenshot().text


def test_tap_maps_to_device_pixels(ctl, fake):
    ctl.screenshot()
    result = ctl.tap(362, 784, screenshot=False)
    assert fake.inputs()[-1] == "input tap 540 1170"
    assert result.image is None


def test_tap_returns_fresh_screenshot(ctl, fake):
    result = ctl.tap(100, 100)
    assert result.image and "Tapped (100, 100)" in result.text


def test_tap_outside_screen_is_rejected(ctl):
    ctl.screenshot()
    with pytest.raises(PhoneError, match="outside the 724x1568"):
        ctl.tap(800, 100)


def test_double_tap_is_one_shell_call(ctl, fake):
    ctl.tap(362, 784, double=True, screenshot=False)
    assert fake.inputs()[-1] == "input tap 540 1170 && input tap 540 1170"


def test_tap_element_by_text(ctl, fake):
    result = ctl.tap_element(text="Connections", screenshot=False)
    assert fake.inputs()[-1] == "input tap 540 1140"
    assert "Connections" in result.text


def test_tap_element_by_index_and_staleness(ctl, fake):
    ctl.ui_elements()
    ctl.tap_element(index=2, screenshot=False)  # the Search button
    assert fake.inputs()[-1] == "input tap 970 667"
    with pytest.raises(PhoneError, match="only valid until the next action"):
        ctl.tap_element(index=2, screenshot=False)


def test_tap_element_no_match_lists_labels(ctl):
    with pytest.raises(PhoneError, match="Visible labels: .*Settings"):
        ctl.tap_element(text="Bluetooth settings page", screenshot=False)


def test_long_press_and_swipe(ctl, fake):
    ctl.screenshot()
    ctl.long_press(362, 784, screenshot=False)
    assert fake.inputs()[-1] == "input swipe 540 1170 540 1170 800"
    ctl.swipe(362, 1200, 362, 400, 250, screenshot=False)
    assert fake.inputs()[-1] == "input swipe 540 1791 540 597 250"


def test_scroll_down_swipes_up_away_from_edges(ctl, fake):
    ctl.scroll("down", amount=0.9, screenshot=False)
    _, _, x1, y1, x2, y2, ms = fake.inputs()[-1].split()
    assert int(y1) > int(y2)  # finger moves up to reveal content below
    assert 0.1 * 2340 <= int(y2) and int(y1) <= 0.9 * 2340
    ctl.scroll("right", screenshot=False)
    _, _, x1, y1, x2, y2, ms = fake.inputs()[-1].split()
    assert int(x1) > int(x2)


def test_type_text_ascii(ctl, fake):
    ctl.type_text("it's 5 o'clock", screenshot=False)
    assert fake.inputs()[-1] == "input text 'it'\"'\"'s%s5%so'\"'\"'clock'"


def test_type_text_into_element_with_clear_and_submit(ctl, fake):
    fake.update(foreground="com.samsung.android.messaging")
    ctl.ui_elements()
    ctl.type_text("On my way", element=5, clear=True, submit=True, screenshot=False)
    sent = fake.inputs()
    assert sent[-5:] == [
        "input tap 514 2080",
        "input keycombination KEYCODE_CTRL_LEFT KEYCODE_A",
        "input keyevent KEYCODE_DEL",
        "input text On%smy%sway",
        "input keyevent KEYCODE_ENTER",
    ]


def test_clear_falls_back_without_keycombination(ctl, fake):
    fake.update(foreground="com.samsung.android.messaging", keycombination=False)
    ctl.ui_elements()
    ctl.type_text("", element=5, clear=True, screenshot=False)
    assert fake.inputs()[-2:] == ["input keyevent KEYCODE_MOVE_END", "input keyevent " + " ".join(["KEYCODE_DEL"] * 13)]


def test_emoji_needs_adbkeyboard(ctl, fake):
    with pytest.raises(PhoneError, match="ADBKeyBoard"):
        ctl.type_text("see you 👋", screenshot=False)


def test_emoji_via_adbkeyboard_restores_keyboard(ctl, fake):
    fake.update(hidden=["com.android.adbkeyboard"])
    result = ctl.type_text("café 👋", screenshot=False)
    payload = base64.b64encode("café 👋".encode()).decode()
    assert fake.inputs()[-3:] == [
        "ime enable com.android.adbkeyboard/.AdbIME; ime set com.android.adbkeyboard/.AdbIME",
        f"am broadcast -a ADB_INPUT_B64 --es msg {payload}",
        "ime set com.samsung.android.honeyboard/.service.HoneyBoardService",
    ]
    assert fake.read()["ime"].startswith("com.samsung.android.honeyboard")
    assert "switched keyboards temporarily" in result.text


def test_keys(ctl, fake):
    ctl.press_key("back", screenshot=False)
    assert fake.inputs()[-1] == "input keyevent KEYCODE_BACK"
    ctl.press_key("volume_down", times=3, screenshot=False)
    assert fake.inputs()[-1] == "input keyevent KEYCODE_VOLUME_DOWN KEYCODE_VOLUME_DOWN KEYCODE_VOLUME_DOWN"
    ctl.press_key("KEYCODE_MEDIA_PLAY", screenshot=False)
    assert fake.inputs()[-1] == "input keyevent KEYCODE_MEDIA_PLAY"
    with pytest.raises(PhoneError, match="Unknown key"):
        ctl.press_key("rm -rf /", screenshot=False)


def test_open_app_by_name(ctl, fake):
    result = ctl.open_app("Messages", screenshot=False)
    assert "com.samsung.android.messaging" in result.text  # Samsung's app preferred over Google's
    assert fake.read()["foreground"] == "com.samsung.android.messaging"
    assert "-n com.samsung.android.messaging/.MainActivity" in fake.inputs()[-1]
    assert ctl.resolve_app("google messages") == "com.google.android.apps.messaging"
    assert ctl.resolve_app("youtube") == "com.google.android.youtube"
    assert ctl.resolve_app("spotify") == "com.spotify.music"
    assert ctl.resolve_app("com.whatsapp") == "com.whatsapp"


def test_open_app_ambiguous_and_missing(ctl):
    with pytest.raises(PhoneError, match="several apps"):
        ctl.resolve_app("google")
    with pytest.raises(PhoneError, match="No installed app"):
        ctl.resolve_app("Instagram")


def test_open_url(ctl, fake):
    ctl.open_url("https://example.com/a b?x='1'", screenshot=False)
    assert fake.inputs()[-1] == "am start -a android.intent.action.VIEW -d 'https://example.com/a b?x='\"'\"'1'\"'\"''"
    with pytest.raises(PhoneError, match="scheme"):
        ctl.open_url("example.com", screenshot=False)


def test_unlock_swipe_lock(ctl, fake):
    fake.update(screen_on=False, locked=True)
    result = ctl.unlock()
    assert "woke the screen" in result.text.lower() and "dismissed the lock screen" in result.text
    assert fake.read()["locked"] is False


def test_unlock_secure_lock_asks_user(ctl, fake):
    fake.update(locked=True, secure_lock=True)
    result = ctl.unlock()
    assert "Ask the user to unlock it" in result.text
    assert not any(c.startswith("input text") for c in fake.inputs())


def test_notifications(ctl, fake):
    text = ctl.notifications("read").text
    assert "WhatsApp" in text and "Alex - Are we still on for tonight?" in text
    assert "(ongoing)" in text
    ctl.notifications("open")
    assert fake.inputs()[-1] == "cmd statusbar expand-notifications"


def test_blocked_app_guard(fake):
    ctl = Controller(settings=Settings(blocked_apps=frozenset({"com.android.settings"}), settle=0))
    shot = ctl.screenshot()
    assert shot.image is None and "withheld" in shot.text
    with pytest.raises(PhoneError, match="blocked-apps list"):
        ctl.tap(10, 10)
    with pytest.raises(PhoneError, match="blocked-apps list"):
        ctl.type_text("hello")
    with pytest.raises(PhoneError, match="blocked-apps list"):
        ctl.open_app("settings")
    ctl.press_key("home", screenshot=False)  # leaving is always allowed
    assert fake.read()["foreground"] == "com.sec.android.app.launcher"
    assert ctl.screenshot().image is not None


def test_blocked_app_notifications_hidden(fake):
    ctl = Controller(settings=Settings(blocked_apps=frozenset({"com.samsung.android.messaging"})))
    text = ctl.notifications("read").text
    assert "482913" not in text and "[hidden: blocked app]" in text


def test_multiple_devices_require_selection(ctl, fake):
    state = fake.read()
    state["devices"].append({"serial": "emulator-5554", "state": "device", "extra": "model:sdk_gphone64"})
    fake.write(state)
    with pytest.raises(PhoneError, match="Several devices"):
        ctl.screenshot()
    listing = ctl.devices(select="R5CY12ABCDE").text
    assert "* R5CY12ABCDE" in listing
    assert ctl.screenshot().image


def test_no_device_and_unauthorized(ctl, fake):
    fake.update(devices=[])
    with pytest.raises(PhoneError, match="No phone is connected"):
        ctl.screenshot()
    fake.update(devices=[{"serial": "R5CY12ABCDE", "state": "unauthorized"}])
    with pytest.raises(PhoneError, match="Allow USB debugging"):
        ctl.screenshot()


def test_connect_discovers_over_mdns(ctl, fake):
    fake.update(devices=[])
    text = ctl.connect().text
    assert "connected to 192.168.1.42:37199" in text
    assert ctl.phone.serial() == "192.168.1.42:37199"


def test_info(ctl):
    text = ctl.info().text
    assert "Galaxy S25+ (SM-S936B)" in text
    assert "Android 15 (SDK 35), One UI 7.0" in text
    assert "Battery: 82% (charging)" in text
    assert "1080x2340" in text and "724x1568" in text


def test_shell_disabled_by_default(ctl):
    with pytest.raises(PhoneError, match="PHONE_PILOT_ALLOW_SHELL"):
        ctl.shell("echo hi")
    ctl.settings.allow_shell = True
    assert ctl.shell("echo hi").text.strip() == "hi"


# ---- typing robustness: real Android 15 dropped keys from a long burst into a search box ----


def test_typing_is_read_back_and_confirmed(ctl, fake):
    fake.update(foreground="com.samsung.android.messaging")
    result = ctl.type_text("On my way", screenshot=False)
    assert "checked: the field shows it correctly" in result.text
    assert fake.read()["field"] == "On my way"


def test_long_text_goes_out_in_short_chunks(ctl, fake):
    fake.update(foreground="com.samsung.android.messaging")
    text = "The quick brown fox jumps over the lazy dog, twice!"
    ctl.type_text(text, screenshot=False)
    chunks = [c for c in fake.inputs() if c.startswith("input text")]
    assert len(chunks) == 4 and fake.read()["field"] == text


def test_dropped_keys_are_repaired_by_slow_retype(ctl, fake):
    fake.update(foreground="com.samsung.android.messaging", drop_burst=10)
    text = "it's 5% off & \"more\" (a|b) $HOME `x` 100%s"
    result = ctl.type_text(text, screenshot=False)
    assert fake.read()["field"] == text
    assert "retyped slowly; checked: correct now" in result.text


def test_dropped_keys_with_existing_text_are_reported_not_wiped(ctl, fake):
    fake.update(foreground="com.samsung.android.messaging", field="Draft: ", drop_burst=10)
    result = ctl.type_text("see you at the station", screenshot=False)
    assert fake.read()["field"].startswith("Draft: ")  # the user's text is untouched
    assert "WARNING: the field shows 'Draft: see you at" in result.text
    assert not result.text.endswith("..")

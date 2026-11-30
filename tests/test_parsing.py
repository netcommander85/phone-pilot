import random
from pathlib import Path

from phone_pilot import parsing
from phone_pilot.adb import input_text_plan
from phone_pilot.imaging import frame_for
from phone_pilot.ui import find_elements, parse_ui, screen_size_from_xml

DATA = Path(__file__).parent / "data"


def test_devices():
    out = (
        "List of devices attached\n"
        "R5CY12ABCDE            device usb:1-1 product:pa2qxxx model:SM_S936B device:pa2q transport_id:3\n"
        "192.168.1.42:37199     device product:pa2qxxx model:SM_S936B device:pa2q transport_id:4\n"
        "R5CY99ZZZZZ            unauthorized usb:1-2 transport_id:5\n\n"
    )
    devices = parsing.parse_devices(out)
    assert [d.serial for d in devices] == ["R5CY12ABCDE", "192.168.1.42:37199", "R5CY99ZZZZZ"]
    assert devices[0].model == "SM S936B" and not devices[0].wireless
    assert devices[1].wireless
    assert devices[2].state == "unauthorized"


def test_foreground_variants():
    fg = parsing.parse_foreground(
        "  mCurrentFocus=Window{9e1d3b0 u0 com.android.chrome/com.google.android.apps.chrome.Main}\n"
    )
    assert (fg.package, fg.activity) == ("com.android.chrome", "com.google.android.apps.chrome.Main")
    fg = parsing.parse_foreground("  mFocusedApp=ActivityRecord{7a2c11 u0 com.whatsapp/.HomeActivity t42}")
    assert fg.activity == "com.whatsapp.HomeActivity"
    fg = parsing.parse_foreground("  mCurrentFocus=Window{4f1c2a u0 NotificationShade}\n")
    assert fg.package is None and fg.window == "NotificationShade" and fg.describe() == "NotificationShade"
    fg = parsing.parse_foreground("    mResumedActivity: ActivityRecord{1 u0 com.spotify.music/.MainActivity t9}")
    assert fg.package == "com.spotify.music"


def test_screen_state():
    s = parsing.parse_screen_state("  mWakefulness=Asleep\n  mScreenLocked=true\n")
    assert (s.screen_on, s.locked) == (False, True)
    s = parsing.parse_screen_state("  mWakefulness=Awake\n  mScreenLocked=true\n    mKeyguardShowing=false\n")
    assert (s.screen_on, s.locked) == (True, False)  # keyguard state wins
    assert parsing.parse_screen_state("").locked is None


def test_battery_and_components():
    b = parsing.parse_battery("  AC powered: false\n  status: 2\n  level: 82\n")
    assert b["level"] == "82" and b["status"] == "charging"
    comps = parsing.parse_components("  Activity #0:\n    priority=0\n    com.android.settings/.Settings\n"
                                     "    com.whatsapp/com.whatsapp.Main\n")
    assert comps == ["com.android.settings", "com.whatsapp"]


def test_notifications():
    items = parsing.parse_notifications((DATA / "notifications.txt").read_text())
    by_pkg = {i.package: i for i in items}
    assert set(by_pkg) == {"com.whatsapp", "android", "com.samsung.android.messaging"}  # summary + snoozed skipped
    assert by_pkg["com.whatsapp"].title == "Alex"
    assert by_pkg["com.whatsapp"].text == "Are we still on for tonight?"
    assert by_pkg["com.whatsapp"].when is not None
    assert by_pkg["android"].ongoing
    assert by_pkg["com.samsung.android.messaging"].title == "Bank"


def test_mdns():
    out = "List of discovered mdns services\nadb-R5CY-x\t_adb-tls-connect._tcp\t192.168.1.42:37199\n"
    assert parsing.parse_mdns(out) == [("_adb-tls-connect._tcp", "192.168.1.42:37199")]


# ---------------------------------------------------------------- typing


def _android_decode(plan):
    """What Android's `input text` + keyevents would produce for a plan."""
    out = []
    for kind, value in plan:
        if kind == "key":
            out.append({"KEYCODE_ENTER": "\n", "KEYCODE_TAB": "\t"}[value])
            continue
        i = 0
        while i < len(value):
            if value[i] == "%" and i + 1 < len(value) and value[i + 1] == "s":
                out.append(" ")
                i += 2
            else:
                out.append(value[i])
                i += 1
    return "".join(out)


def test_input_text_plan_examples():
    assert input_text_plan("hello world") == [("text", "hello%sworld")]
    assert input_text_plan("a\nb") == [("text", "a"), ("key", "KEYCODE_ENTER"), ("text", "b")]
    assert input_text_plan("100% sure") == [("text", "100%%ssure")]
    assert _android_decode(input_text_plan("50%s off")) == "50%s off"


def test_input_text_plan_round_trips():
    rng = random.Random(7)
    alphabet = "as% \n\t'\"`$\\;&|()<>*?!#~-=x"
    for _ in range(2000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 30)))
        assert _android_decode(input_text_plan(text, chunk=5)) == text


# ---------------------------------------------------------------- UI tree


def test_parse_settings_screen():
    xml = (DATA / "settings_ui.xml").read_text()
    assert screen_size_from_xml(xml) == (1080, 2340)
    elements = parse_ui(xml)
    labels = [e.label for e in elements]
    assert "Settings" in labels and "Search" in labels
    row = next(e for e in elements if e.detail.startswith("Connections"))
    assert row.actionable and row.clickable and row.center == (540, 1140)
    switch = next(e for e in elements if e.cls == "Switch")
    assert switch.checkable and not switch.checked and switch.detail == "in: Airplane mode"
    scroller = next(e for e in elements if e.scrollable)
    assert scroller.detail == ""  # big lists don't swallow their children's text
    # Text inside a control is folded into the control, not listed twice.
    assert not any(e.kind == "text" and e.text == "Connections" for e in elements)


def test_find_elements_prefers_exact_and_controls():
    elements = parse_ui((DATA / "settings_ui.xml").read_text())
    assert find_elements(elements, "search")[0].desc == "Search"
    assert find_elements(elements, "connections")[0].detail.startswith("Connections")
    assert find_elements(elements, "airplane mode")[0].cls == "LinearLayout"
    assert find_elements(elements, "bluetooth")[0].detail.startswith("Connections")
    assert find_elements(elements, "nonexistent") == []


def test_frame_scaling():
    f = frame_for(1080, 2340, 1568, 1_150_000)
    assert (f.shot_w, f.shot_h) == (724, 1568)
    assert f.to_device(362, 784) == (540, 1170)
    qhd = frame_for(1440, 3120, 1568, 1_150_000)
    assert qhd.shot_h == 1568 and qhd.to_device(qhd.shot_w, qhd.shot_h) == (1439, 3119)
    landscape = frame_for(2340, 1080, 1568, 1_150_000)
    assert (landscape.shot_w, landscape.shot_h) == (1568, 724)


def test_adb_errors_vs_android_errors():
    from phone_pilot.adb import _ADB_LEVEL_ERROR

    assert _ADB_LEVEL_ERROR.search("adb: device 'R5CY' not found")
    assert _ADB_LEVEL_ERROR.search("error: device unauthorized.\nThis adb server's $ADB_VENDOR_KEYS is not set")
    assert _ADB_LEVEL_ERROR.search("adb: no devices/emulators found")
    # An Android tool complaining is the caller's business, not a connection failure.
    assert not _ADB_LEVEL_ERROR.search("Error: Unknown command: keycombination")
    assert not _ADB_LEVEL_ERROR.search("Error: Activity class {com.x/.Main} does not exist.")


def test_list_containers_dont_lend_their_rows_text():
    """Seen on One UI 9's Clock: a long-clickable alarm list gathered every card's text, and an
    unlabeled row inside it wore that as 'in: Work, 2, ...'."""
    def node(cls, bounds, children="", **attrs):
        extra = " ".join(f'{k.replace("_", "-")}="{v}"' for k, v in attrs.items())
        return f'<node class="{cls}" bounds="{bounds}" package="p" {extra}>{children}</node>'

    card = lambda top, text: node(  # noqa: E731
        "android.widget.FrameLayout", f"[0,{top}][1080,{top + 200}]",
        node("android.widget.TextView", f"[40,{top + 50}][600,{top + 150}]", text=text),
        clickable="true",
    )
    switch_row = node(
        "android.widget.LinearLayout", "[0,800][1080,1000]",
        node("android.widget.TextView", "[40,850][600,950]", text="Vibrate")
        + node("android.widget.Switch", "[900,850][1040,950]", checkable="true", checked="true"),
        clickable="true",
    )
    spacer = node("android.widget.LinearLayout", "[0,1100][1080,1300]", clickable="true")
    grid = node("android.widget.GridView", "[0,0][1080,1400]",
                card(0, "8:30 AM") + card(300, "Work") + switch_row + spacer, long_clickable="true")
    xml = f'<?xml version="1.0"?><hierarchy rotation="0">{grid}</hierarchy>'
    elements = parse_ui(xml, screen=(1080, 2340))
    by_cls = {}
    for e in elements:
        by_cls.setdefault(e.cls, []).append(e)
    assert by_cls["GridView"][0].detail == ""  # not "8:30 AM · Work · Vibrate"
    rows = by_cls["LinearLayout"]
    assert rows[0].detail == "Vibrate"
    assert by_cls["Switch"][0].detail == "in: Vibrate"  # still labeled by its own row
    assert rows[1].detail == ""  # the spacer borrows nothing
    assert [e.detail for e in by_cls["FrameLayout"]] == ["8:30 AM", "Work"]

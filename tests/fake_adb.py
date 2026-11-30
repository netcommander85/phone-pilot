"""A stand-in for the `adb` binary that behaves like a Galaxy S25+ (1080x2340, One UI 7).

State lives in the JSON file named by FAKE_ADB_STATE; every invocation is appended to
FAKE_ADB_LOG so tests can assert exactly what would have been sent to the phone.
"""

import base64
import io
import json
import os
import re
import shlex
import sys
from xml.sax.saxutils import quoteattr
from pathlib import Path

DATA = Path(__file__).parent / "data"
STATE_PATH = Path(os.environ["FAKE_ADB_STATE"])
LOG_PATH = Path(os.environ["FAKE_ADB_LOG"])
LAUNCHER = "com.sec.android.app.launcher"


def load():
    return json.loads(STATE_PATH.read_text())


def save(state):
    STATE_PATH.write_text(json.dumps(state))


def out(text="", code=0, err=""):
    sys.stdout.write(text)
    if err:
        sys.stderr.write(err)
    sys.exit(code)


def screenshot(state) -> bytes:
    from PIL import Image, ImageDraw

    if state.get("screen_file") and state["screen_on"]:
        return Path(state["screen_file"]).read_bytes()

    w, h = (2340, 1080) if state.get("rotation") == 1 else (1080, 2340)
    if not state["screen_on"]:
        img = Image.new("RGB", (w, h), (0, 0, 0))
    else:
        img = Image.new("RGB", (w, h), (245, 245, 247))
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, w, 110), fill=(230, 230, 235))
        for i in range(6):
            top = 780 + i * 250
            d.rounded_rectangle((42, top, w - 42, top + 220), radius=40, fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def android_input_text(raw: str) -> str:
    """Android's `input text` decoding: %s becomes a space."""
    out, i = [], 0
    while i < len(raw):
        if raw[i] == "%" and i + 1 < len(raw) and raw[i + 1] == "s":
            out.append(" ")
            i += 2
        else:
            out.append(raw[i])
            i += 1
    return "".join(out)


def type_into_field(state, command: str) -> None:
    """Model the focused text field. `drop_burst` mimics a search-as-you-type box that loses
    key events once a single burst gets longer than N characters."""
    args = shlex.split(command)
    field = state.get("field", "")
    if args[1] == "text":
        typed = android_input_text(args[2])
        burst = state.get("drop_burst")
        if burst and len(typed) > burst:
            typed = typed[:burst]
        field = "" if state.pop("selected_all", False) else field
        state["field"] = field + typed
    elif args[1] == "keycombination" and args[2:] == ["KEYCODE_CTRL_LEFT", "KEYCODE_A"]:
        state["selected_all"] = True
    elif args[1] == "keyevent":
        for key in args[2:]:
            if key == "KEYCODE_DEL":
                field = "" if state.pop("selected_all", False) else field[:-1]
            elif key == "KEYCODE_MOVE_END":
                state.pop("selected_all", None)
        state["field"] = field


def device(state, command: str):
    fg = state["foreground"]
    command = command.removesuffix(" 2>&1")
    if command.startswith("screencap -p"):
        sys.stdout.buffer.write(screenshot(state))
        sys.exit(0)
    if command == "getprop":
        props = {
            "ro.product.model": "SM-S936B",
            "ro.product.manufacturer": "samsung",
            "ro.build.version.release": "15",
            "ro.build.version.sdk": "35",
            "ro.build.version.oneui": "70000",
        }
        out("".join(f"[{k}]: [{v}]\n" for k, v in props.items()))
    if command.startswith("dumpsys window | grep -E 'mCurrentFocus"):
        if fg == "NotificationShade":
            out("  mCurrentFocus=Window{4f1c2a u0 NotificationShade}\n")
        out(
            f"  mCurrentFocus=Window{{9e1d3b0 u0 {fg}/{fg}.MainActivity}}\n"
            f"  mFocusedApp=ActivityRecord{{7a2c11 u0 {fg}/.MainActivity t42}}\n"
        )
    if command.startswith("dumpsys power"):
        lines = [
            f"  mWakefulness={'Awake' if state['screen_on'] else 'Asleep'}",
            f"    mScreenLocked={'true' if state['locked'] else 'false'}",
            f"    mKeyguardShowing={'true' if state['locked'] else 'false'}",
        ]
        out("\n".join(lines) + "\n")
    if command == "dumpsys battery":
        out("Current Battery Service state:\n  AC powered: false\n  USB powered: true\n  status: 2\n  level: 82\n")
    if "uiautomator dump" in command:
        if fg == "com.samsung.android.messaging":
            xml = (DATA / "messages_ui.xml").read_text()
            # The message box is a live field: it shows what has been typed, or its hint when empty.
            field = state.get("field", "")
            xml = xml.replace('text="Enter message"', f"text={quoteattr(field or 'Enter message')}", 1)
            xml = re.sub(r'(message_edit_text"[^>]*?)focused="false"', r'\1focused="true"', xml, count=1)
            out(xml)
        out((DATA / "settings_ui.xml").read_text())
    if command.startswith("dumpsys notification"):
        out((DATA / "notifications.txt").read_text())
    if command.startswith("cmd package query-activities"):
        body = "".join(
            f"  Activity #{i}:\n    priority=0 preferredOrder=0 match=0x108000\n    {p}/.MainActivity\n"
            for i, p in enumerate(state["installed"])
        )
        out(f"{len(state['installed'])} activities found:\n{body}")
    if command == "pm list packages":
        out("".join(f"package:{p}\n" for p in state["installed"] + state.get("hidden", [])))
    m = re.fullmatch(r"pm path (\S+)", command)
    if m:
        pkgs = state["installed"] + state.get("hidden", [])
        out(f"package:/data/app/~~x/{m.group(1)}/base.apk\n" if m.group(1) in pkgs else "", 0 if m.group(1) in pkgs else 1)
    if command == "settings get secure default_input_method":
        out(state["ime"] + "\n")
    m = re.fullmatch(r"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER (\S+)", command)
    if m:
        if m.group(1) in state["installed"]:
            out(f"priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=false\n{m.group(1)}/.MainActivity\n")
        out("No activity found\n")
    m = re.search(r"am start .*-n '?([A-Za-z0-9_.]+)/", command)
    if m:
        state["foreground"] = m.group(1)
        save(state)
        out(f"Starting: Intent {{ act=android.intent.action.MAIN cmp={m.group(1)}/.MainActivity }}\n")
    if command.startswith("am start -a android.intent.action.VIEW"):
        state["foreground"] = "com.android.chrome"
        save(state)
        out("Starting: Intent { act=android.intent.action.VIEW }\n")
    if command.startswith("am broadcast -a ADB_INPUT_B64"):
        state["field"] = state.get("field", "") + base64.b64decode(command.split()[-1]).decode()
        save(state)
        out("Broadcasting: Intent { act=ADB_INPUT_B64 }\nBroadcast completed: result=0\n")
    if command.startswith("input "):
        type_into_field(state, command)
        if "KEYCODE_HOME" in command:
            state["foreground"] = LAUNCHER
        if "KEYCODE_WAKEUP" in command:
            state["screen_on"] = True
        if command.startswith("input keycombination") and not state.get("keycombination", True):
            out("Error: Unknown command: keycombination\n")
        save(state)
        out("")
    if command.startswith("settings put global "):
        _, _, _, key, value = command.split(maxsplit=4)
        state.setdefault("settings", {})[key] = value
        save(state)
        out("")
    if command.startswith("pm enable "):
        component = shlex.split(command)[2]
        if not state.get("tile_supported", True):
            out(f"Error: java.lang.IllegalArgumentException: Unknown component: {component}\n")
        state.setdefault("enabled_components", []).append(component)
        save(state)
        out(f"Component {{{component}}} new state: enabled\n")
    if command.startswith("cmd statusbar add-tile "):
        state.setdefault("tiles", []).append(shlex.split(command)[3])
        save(state)
        out("")
    if command == "wm dismiss-keyguard":
        if not state.get("secure_lock"):
            state["locked"] = False
            save(state)
        out("")
    if command.startswith("cmd statusbar"):
        if "expand" in command:
            state["previous"] = fg if fg != "NotificationShade" else state.get("previous", LAUNCHER)
            state["foreground"] = "NotificationShade"
        else:
            state["foreground"] = state.get("previous", LAUNCHER)
        save(state)
        out("")
    m = re.match(r"ime (?:enable \S+; ime )?set '?([^' ]+)'?", command)
    if m:
        state["ime"] = m.group(1)
        save(state)
        out(f"Input method {m.group(1)} selected for user #0\n")
    if command.startswith("echo "):
        out(command[5:] + "\n")
    out("", 127, f"/system/bin/sh: {command.split()[0]}: inaccessible or not found\n")


def main(argv):
    with LOG_PATH.open("a") as log:
        log.write(json.dumps(argv) + "\n")
    state = load()
    if argv[:1] == ["version"]:
        out("Android Debug Bridge version 1.0.41\nVersion 36.0.0-fake\n")
    if argv[:1] == ["devices"]:
        rows = "".join(f"{d['serial']}\t{d['state']} {d.get('extra', '')}\n" for d in state["devices"])
        out("List of devices attached\n" + rows + "\n")
    if argv[:1] == ["pair"]:
        out(f"Successfully paired to {argv[1]} [guid=adb-R5CY12ABCDE-x1y2z3]\n")
    if argv[:1] == ["connect"]:
        accept = state.get("accept_connect")
        if accept is not None and argv[1] not in accept:
            out(f"failed to connect to {argv[1]}: Connection refused\n")
        if argv[1] in [d["serial"] for d in state["devices"]]:
            out(f"already connected to {argv[1]}\n")
        state["devices"].append({"serial": argv[1], "state": state.get("connect_state", "device"),
                                 "extra": "product:pa2qxxx model:SM_S936B"})
        save(state)
        out(f"connected to {argv[1]}\n")
    if argv[:1] == ["disconnect"]:
        state["devices"] = [d for d in state["devices"] if d["serial"] != argv[1]]
        save(state)
        out(f"disconnected {argv[1]}\n")
    if argv[:2] == ["mdns", "services"]:
        default = ["adb-R5CY12ABCDE-x1y2z3\t_adb-tls-connect._tcp\t192.168.1.42:37199"]
        out("List of discovered mdns services\n" + "".join(l + "\n" for l in state.get("mdns", default)))
    serial = None
    if argv[:1] == ["-s"]:
        serial, argv = argv[1], argv[2:]
    ready = [d for d in state["devices"] if d["state"] == "device"]
    if serial is None and len(ready) != 1:
        out("", 1, "adb: more than one device/emulator\n" if ready else "adb: no devices/emulators found\n")
    if serial is not None and serial not in [d["serial"] for d in state["devices"]]:
        out("", 1, f"adb: device '{serial}' not found\n")
    if argv[:1] in (["shell"], ["exec-out"]):
        device(state, " ".join(argv[1:]))
    out("", 1, f"adb: unknown command {argv}\n")


if __name__ == "__main__":
    main(sys.argv[1:])

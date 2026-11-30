"""Thin, defensive wrapper around the `adb` command-line tool.

Everything that talks to the phone goes through :class:`Phone`. Commands run
through the device's shell are built as single strings and every value that
comes from outside (text, URLs, package names) is quoted or validated first.
"""

from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from phone_pilot import parsing


class PhoneError(Exception):
    """An anticipated failure whose message is written for the model and the user."""


ADB_KEYBOARD_PKG = "com.android.adbkeyboard"
ADB_KEYBOARD_IME = "com.android.adbkeyboard/.AdbIME"

_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_KEYCODE_RE = re.compile(r"^(KEYCODE_[A-Z0-9_]+|\d{1,3})$")
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]%]+:\d{1,5}$")
_UI_DUMP_PATH = "/data/local/tmp/phone_pilot_ui.xml"

NO_DEVICE_HELP = (
    "No phone is connected to adb. Either:\n"
    "  - USB: plug the phone in, unlock it, and tap 'Allow' on the 'Allow USB debugging?' prompt, or\n"
    "  - Wi-Fi: on the phone open Settings > Developer options > Wireless debugging, then use "
    "phone_connect (or `phone-pilot pair` / `phone-pilot connect` in a terminal).\n"
    "On Samsung phones, also make sure Settings > Security and privacy > Auto Blocker is off "
    "(it blocks USB debugging commands)."
)
UNAUTHORIZED_HELP = (
    "The phone is connected but hasn't authorized this computer. Unlock the phone and tap 'Allow' on "
    "the 'Allow USB debugging?' prompt (tick 'Always allow from this computer'). If no prompt "
    "appears, unplug and replug the cable, or tap 'Revoke USB debugging authorizations' in "
    "Developer options and try again."
)
OFFLINE_HELP = (
    "The phone shows as 'offline' to adb. Unplug and replug the cable (or turn Wireless debugging "
    "off and on), then try again."
)
LOCAL_HELP = (
    "Can't reach this phone's Wireless debugging. Check that:\n"
    "  - Wi-Fi is connected (Wireless debugging only works on Wi-Fi), and\n"
    "  - Settings > Developer options > Wireless debugging is ON (One UI turns it off when Wi-Fi "
    "changes or the phone restarts).\n"
    "Then call phone_connect, or run `phone-pilot connect` in Termux. If this phone was never "
    "paired, run `phone-pilot pair` in Termux first."
)

# Android hands out wireless-debugging ports from the ephemeral range.
def _port_range() -> range:
    low, _, high = os.environ.get("PHONE_PILOT_LOCAL_PORTS", "30000-65535").partition("-")
    return range(int(low), int(high or low) + 1)


LOCAL_PORT_RANGE = _port_range()


def is_termux() -> bool:
    """Running on the phone itself (Termux), controlling it over Wireless debugging to localhost."""
    if os.environ.get("PHONE_PILOT_LOCAL"):
        return os.environ["PHONE_PILOT_LOCAL"].strip().lower() in {"1", "true", "yes", "on"}
    return "TERMUX_VERSION" in os.environ or "com.termux" in os.environ.get("PREFIX", "")


def scan_local_ports(ports=None, skip: set[int] | None = None) -> list[int]:
    """Open TCP ports on 127.0.0.1. Closed ports refuse instantly, so a full sweep takes seconds."""
    skip = skip or set()
    ports = LOCAL_PORT_RANGE if ports is None else ports

    def probe(port: int) -> int | None:
        if port in skip:
            return None
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            return port if sock.connect_ex(("127.0.0.1", port)) == 0 else None

    with ThreadPoolExecutor(max_workers=128) as pool:
        return [p for p in pool.map(probe, ports) if p]


def _candidate_adb_paths() -> list[Path]:
    """Places adb usually lives that a GUI app's PATH (e.g. Claude Desktop's) may not include."""
    home = Path.home()
    exe = "adb.exe" if os.name == "nt" else "adb"
    paths: list[Path] = []
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(var):
            paths.append(Path(os.environ[var]) / "platform-tools" / exe)
    if sys.platform == "darwin":
        paths += [
            Path("/opt/homebrew/bin/adb"),
            Path("/usr/local/bin/adb"),
            home / "Library/Android/sdk/platform-tools/adb",
        ]
    elif os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        paths += [
            local / "Microsoft/WinGet/Links/adb.exe",
            local / "Android/Sdk/platform-tools/adb.exe",
            Path("C:/platform-tools/adb.exe"),
            Path("C:/Android/platform-tools/adb.exe"),
        ]
    else:
        paths += [
            Path("/usr/bin/adb"),
            Path("/usr/local/bin/adb"),
            home / "Android/Sdk/platform-tools/adb",
            home / "platform-tools/adb",
        ]
    return paths


def find_adb() -> str:
    explicit = os.environ.get("PHONE_PILOT_ADB")
    if explicit:
        return explicit
    found = shutil.which("adb")
    if found:
        return found
    for candidate in _candidate_adb_paths():
        if candidate.is_file():
            return str(candidate)
    raise PhoneError(
        "Couldn't find the `adb` tool. Install Android platform-tools "
        "(macOS: `brew install android-platform-tools`, Windows: `winget install Google.PlatformTools`, "
        "Linux: `sudo apt install adb`), or set PHONE_PILOT_ADB to the full path of adb."
    )


def _explain(message: str) -> str:
    low = message.lower()
    if "no devices/emulators found" in low or "no devices found" in low:
        return NO_DEVICE_HELP
    if "unauthorized" in low:
        return UNAUTHORIZED_HELP
    if "offline" in low:
        return OFFLINE_HELP
    if "more than one device" in low:
        return "Several phones/emulators are connected. Pick one with phone_devices(select=SERIAL)."
    if re.search(r"device '.*' not found", low):
        return "The selected phone is no longer connected. Reconnect it, then call phone_devices."
    return f"adb failed: {message}"


# adb's own failures. Case-sensitive on purpose: Android tools print "Error: ..." for their own
# problems, which callers handle; adb itself prints "adb: ..." or lowercase "error: ...".
_ADB_LEVEL_ERROR = re.compile(
    r"(^|\n)(adb: |error: )|no devices/emulators found|device offline|device unauthorized|"
    r"device '.*' not found|more than one device"
)


@dataclass
class Adb:
    """Runs the adb binary. Knows nothing about which device is selected."""

    path_override: str | None = None
    _path: str | None = field(default=None, init=False, repr=False)

    @property
    def path(self) -> str:
        if self._path is None:
            self._path = self.path_override or find_adb()
        return self._path

    def run(
        self,
        args: list[str],
        *,
        serial: str | None = None,
        timeout: float = 20,
        check: bool = True,
    ) -> bytes:
        cmd = [self.path, *(["-s", serial] if serial else []), *args]
        kwargs: dict = {}
        if os.name == "nt":  # don't flash a console window when launched from a GUI app
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **kwargs
            )
        except FileNotFoundError:
            raise PhoneError(
                f"adb isn't at {self.path}. Install Android platform-tools or fix PHONE_PILOT_ADB."
            ) from None
        except subprocess.TimeoutExpired:
            what = " ".join(args[:2])
            raise PhoneError(
                f"`adb {what}` timed out after {timeout:.0f}s. The phone may have disconnected or "
                "be showing a prompt; check it and try again."
            ) from None
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        if check and proc.returncode != 0:
            message = stderr or proc.stdout.decode("utf-8", "replace").strip()
            raise PhoneError(_explain(message))
        if not check and _ADB_LEVEL_ERROR.search(stderr):
            # The remote command's own exit status is ignored (grep without a match exits 1),
            # but a failure of adb itself is not.
            raise PhoneError(_explain(stderr))
        return proc.stdout

    def text(self, args: list[str], **kwargs) -> str:
        return self.run(args, **kwargs).decode("utf-8", "replace")


class Phone:
    """One Android device reached through adb."""

    def __init__(self, adb: Adb | None = None, serial: str | None = None, local: bool | None = None):
        self.adb = adb or Adb()
        self.selected_serial = serial or os.environ.get("ANDROID_SERIAL") or None
        self._auto_serial: str | None = None
        self.local = is_termux() if local is None else local
        self.avoid_ports: set[int] = set()  # our own server's port, never adb

    # ------------------------------------------------------------------ devices
    def devices(self) -> list[parsing.DeviceEntry]:
        return parsing.parse_devices(self.adb.text(["devices", "-l"]))

    def select(self, serial: str | None) -> None:
        self.selected_serial = serial
        self._auto_serial = None

    def serial(self) -> str:
        if self.selected_serial:
            return self.selected_serial
        if self._auto_serial:
            return self._auto_serial
        devices = self.devices()
        ready = [d for d in devices if d.state == "device"]
        if len(ready) == 1:
            self._auto_serial = ready[0].serial
            return self._auto_serial
        if not ready and self.local:
            self.connect_local()
            return self.serial()
        if not ready:
            states = {d.state for d in devices}
            if "unauthorized" in states:
                raise PhoneError(UNAUTHORIZED_HELP)
            if "offline" in states:
                raise PhoneError(OFFLINE_HELP)
            raise PhoneError(NO_DEVICE_HELP)
        if self.local:
            # On the phone itself every entry is this same phone (adb also auto-connects it by its
            # mDNS name); prefer the localhost link.
            ready.sort(key=lambda d: not d.serial.startswith(("127.0.0.1:", "localhost:")))
            self._auto_serial = ready[0].serial
            return self._auto_serial
        listing = ", ".join(f"{d.serial} ({d.model or 'unknown'})" for d in ready)
        raise PhoneError(
            f"Several devices are connected: {listing}. Choose one with phone_devices(select=SERIAL)."
        )

    def _device(self, args: list[str], timeout: float) -> bytes:
        serial = self.serial()
        try:
            return self.adb.run(args, serial=serial, timeout=timeout, check=False)
        except PhoneError as exc:
            self._auto_serial = None
            if not (self.local and _is_connection_loss(str(exc))):
                raise
        # On the phone itself the wireless-debugging link drops now and then (Wi-Fi blips, doze):
        # reconnect once and retry.
        self.select(None)
        self.connect_local()
        return self.adb.run(args, serial=self.serial(), timeout=timeout, check=False)

    def shell(self, command: str, timeout: float = 20) -> str:
        return self._device(["shell", command], timeout).decode("utf-8", "replace")

    def exec_out(self, command: str, timeout: float = 20) -> bytes:
        return self._device(["exec-out", command], timeout)

    # ------------------------------------------------------------- wireless
    def pair(self, address: str, code: str) -> str:
        _check_address(address)
        if not re.fullmatch(r"\d{6}", code.strip()):
            raise PhoneError("The pairing code is the 6-digit number shown on the phone.")
        return self.adb.text(["pair", address, code.strip()], timeout=30, check=False).strip()

    def connect(self, address: str) -> str:
        _check_address(address)
        out = self.adb.text(["connect", address], timeout=20, check=False).strip()
        if _connected(out):
            self.select(address)
        return out

    def connect_local(self) -> str:
        """Connect adb to this same phone through its own Wireless debugging port."""
        for d in self.devices():
            if d.state == "device" and d.serial.startswith(("127.0.0.1:", "localhost:")):
                self.select(d.serial)
                return f"already connected to {d.serial}"
        try:
            advertised = [int(a.rsplit(":", 1)[1]) for kind, a in self.mdns_services() if "connect" in kind]
        except PhoneError:
            advertised = []
        # Ports the phone announces over mDNS first; otherwise sweep localhost for adbd.
        result = self._try_local_ports(advertised)
        if result is None:
            result = self._try_local_ports(scan_local_ports(skip=self.avoid_ports | set(advertised)))
        if result is None:
            raise PhoneError(LOCAL_HELP)
        return result

    def _try_local_ports(self, ports: list[int]) -> str | None:
        for port in dict.fromkeys(ports):
            address = f"127.0.0.1:{port}"
            try:
                out = self.adb.text(["connect", address], timeout=8, check=False).strip()
            except PhoneError:
                continue
            if _connected(out):
                time.sleep(0.5)
                state = next((d.state for d in self.devices() if d.serial == address), None)
                if state == "device":
                    self.select(address)
                    return f"connected to {address}"
                if state == "unauthorized":
                    raise PhoneError(
                        "This phone's Wireless debugging hasn't authorized Termux yet. Run "
                        "`phone-pilot pair` in Termux (one time)."
                    )
                self.adb.text(["disconnect", address], timeout=8, check=False)
        return None

    def pairing_ports(self) -> list[int]:
        """Ports of a 'Pair device with pairing code' dialog that is open right now."""
        try:
            services = self.mdns_services()
        except PhoneError:
            return []
        return [int(a.rsplit(":", 1)[1]) for kind, a in services if "pairing" in kind]

    def mdns_services(self) -> list[tuple[str, str]]:
        out = self.adb.text(["mdns", "services"], timeout=10, check=False)
        return parsing.parse_mdns(out)

    # -------------------------------------------------------------- reading
    def getprops(self) -> dict[str, str]:
        return parsing.parse_getprop(self.shell("getprop"))

    def screencap(self) -> bytes:
        data = self.exec_out("screencap -p", timeout=25)
        start = data.find(b"\x89PNG\r\n\x1a\n")
        if start < 0:
            snippet = data[:300].decode("utf-8", "replace").strip()
            raise PhoneError(f"The phone didn't return a screenshot. Output: {snippet or '(empty)'}")
        return data[start:]

    def foreground(self) -> parsing.Foreground:
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
        fg = parsing.parse_foreground(out)
        if fg.package is None:
            out = self.shell("dumpsys activity activities | grep -E 'topResumedActivity|mResumedActivity'")
            fg = parsing.merge_foreground(fg, parsing.parse_foreground(out))
        return fg

    def screen_state(self) -> parsing.ScreenState:
        out = self.shell(
            "dumpsys power | grep -E 'mWakefulness=|Display Power: state='; "
            "dumpsys deviceidle | grep -E 'mScreenLocked='; "
            "dumpsys window | grep -E 'mKeyguardShowing=|isKeyguardShowing=|mDreamingLockscreen='"
        )
        return parsing.parse_screen_state(out)

    def battery(self) -> dict[str, str]:
        return parsing.parse_battery(self.shell("dumpsys battery"))

    def ui_xml(self) -> str:
        last = ""
        for attempt in range(3):
            raw = self.exec_out(
                f"rm -f {_UI_DUMP_PATH}; uiautomator dump {_UI_DUMP_PATH} >/dev/null 2>&1; "
                f"cat {_UI_DUMP_PATH} 2>/dev/null; rm -f {_UI_DUMP_PATH}",
                timeout=30,
            ).decode("utf-8", "replace")
            start = raw.find("<?xml")
            if start < 0:
                start = raw.find("<hierarchy")
            if start >= 0 and "</hierarchy>" in raw:
                return raw[start:]
            last = raw.strip()
            time.sleep(0.6 * (attempt + 1))
        raise PhoneError(
            "Couldn't read the on-screen elements (uiautomator dump failed"
            + (f": {last[:200]}" if last else "")
            + "). The screen may still be animating, or the app hides its content; "
            "use a screenshot and coordinates instead."
        )

    def notifications_dump(self) -> str:
        return self.shell("dumpsys notification --noredact", timeout=30)

    def launchable_packages(self) -> list[str]:
        out = self.shell(
            "cmd package query-activities --brief -a android.intent.action.MAIN "
            "-c android.intent.category.LAUNCHER"
        )
        packages = parsing.parse_components(out)
        if packages:
            return packages
        return self.installed_packages()

    def installed_packages(self) -> list[str]:
        out = self.shell("pm list packages")
        return sorted({line[8:].strip() for line in out.splitlines() if line.startswith("package:")})

    def current_ime(self) -> str:
        return self.shell("settings get secure default_input_method").strip()

    def has_package(self, package: str) -> bool:
        _check_package(package)
        return bool(self.shell(f"pm path {package}").strip())

    # -------------------------------------------------------------- acting
    def tap(self, x: int, y: int, double: bool = False) -> None:
        command = f"input tap {int(x)} {int(y)}"
        # One shell call for both taps so they land inside the double-tap window.
        self.shell(f"{command} && {command}" if double else command)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        self.shell(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}")

    def keyevent(self, *keycodes: str, longpress: bool = False) -> None:
        for code in keycodes:
            if not _KEYCODE_RE.match(code):
                raise PhoneError(f"Not a valid Android keycode: {code!r}")
        flag = "--longpress " if longpress else ""
        self.shell(f"input keyevent {flag}{' '.join(keycodes)}")

    def keycombination(self, *keycodes: str) -> bool:
        """Press keys together (Android 13+). Returns False if unsupported."""
        for code in keycodes:
            if not _KEYCODE_RE.match(code):
                raise PhoneError(f"Not a valid Android keycode: {code!r}")
        out = self.shell(f"input keycombination {' '.join(keycodes)} 2>&1")
        return not re.search(r"error|unknown|usage", out, re.IGNORECASE)

    def type_text(self, text: str, slow: bool = False) -> str:
        """Type text into the focused field. Returns "" or a note on how it was typed.

        `input text` sends key events in a burst, and some apps (search-as-you-type boxes in
        particular) drop keys from long bursts, so text goes out in short chunks with pauses;
        `slow` makes them shorter still.
        """
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not text:
            return ""
        ime = self.current_ime()
        if ime.startswith(ADB_KEYBOARD_PKG):
            self._adb_keyboard_broadcast(text)
            return "via ADBKeyBoard"
        if _input_text_can_type(text):
            self._input_text(text, chunk=4 if slow else 16, pause=0.15 if slow else 0.05)
            return ""
        if self.has_package(ADB_KEYBOARD_PKG):
            self.shell(f"ime enable {ADB_KEYBOARD_IME}; ime set {ADB_KEYBOARD_IME}")
            time.sleep(0.8)
            try:
                self._adb_keyboard_broadcast(text)
                time.sleep(0.3)
            finally:
                if ime and ime != "null":
                    self.shell(f"ime set {shlex.quote(ime)}")
            return "via ADBKeyBoard (switched keyboards temporarily)"
        raise PhoneError(
            "This text has characters (emoji, accents or non-Latin letters) that adb's built-in "
            "typing can't send. Install the free ADBKeyBoard app on the phone "
            "(https://github.com/senzhk/ADBKeyBoard) and run `adb shell ime enable "
            f"{ADB_KEYBOARD_IME}`; phone-pilot then switches to it automatically for such text."
        )

    def _adb_keyboard_broadcast(self, text: str) -> None:
        payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
        self.shell(f"am broadcast -a ADB_INPUT_B64 --es msg {payload}")

    def _input_text(self, text: str, chunk: int = 16, pause: float = 0.05) -> None:
        for kind, value in input_text_plan(text, chunk=chunk):
            if kind == "key":
                self.keyevent(value)
            else:
                self.shell(f"input text {shlex.quote(value)}")
            if pause:
                time.sleep(pause)

    def launch(self, package: str) -> str:
        _check_package(package)
        out = self.shell(
            f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {package} 2>&1"
        )
        component = next(
            (line.strip() for line in reversed(out.splitlines()) if "/" in line and " " not in line.strip()),
            None,
        )
        if component:
            result = self.shell(
                "am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER "
                f"-f 0x10200000 -n {shlex.quote(component)} 2>&1"
            )
            if "Error" not in result:
                return component
        result = self.shell(f"monkey -p {package} -c android.intent.category.LAUNCHER 1 2>&1")
        if "No activities found" in result or "aborted" in result.lower():
            raise PhoneError(f"{package} has no screen that can be launched.")
        return package

    def open_url(self, url: str) -> str:
        if not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", url):
            raise PhoneError("Give a full URL including the scheme, e.g. https://example.com or tel:123.")
        return self.shell(f"am start -a android.intent.action.VIEW -d {shlex.quote(url)} 2>&1").strip()

    def statusbar(self, action: str) -> None:
        commands = {
            "notifications": "cmd statusbar expand-notifications",
            "quick_settings": "cmd statusbar expand-settings",
            "collapse": "cmd statusbar collapse",
        }
        self.shell(commands[action])

    def dismiss_keyguard(self) -> None:
        self.shell("wm dismiss-keyguard")

    def raw_shell(self, command: str, timeout: float = 30) -> str:
        return self.shell(command, timeout=timeout)


# ---------------------------------------------------------------------------- helpers


def _check_package(package: str) -> None:
    if not _PACKAGE_RE.match(package):
        raise PhoneError(f"{package!r} isn't a valid Android package name.")


def _connected(output: str) -> bool:
    low = output.lower()
    return "connected to" in low and not any(w in low for w in ("cannot", "failed", "unable"))


def _is_connection_loss(message: str) -> bool:
    return message in (NO_DEVICE_HELP, OFFLINE_HELP) or "no longer connected" in message


def _check_address(address: str) -> None:
    if not _ADDRESS_RE.match(address.strip()):
        raise PhoneError("Give the address as IP:PORT, exactly as shown under Wireless debugging.")


def _input_text_can_type(text: str) -> bool:
    """`input text` only handles printable ASCII (we turn newlines and tabs into key presses)."""
    return all(32 <= ord(ch) < 127 or ch in "\n\t" for ch in text)


def input_text_plan(text: str, chunk: int = 120) -> list[tuple[str, str]]:
    """Split text into `input text` chunks and key presses.

    `input text` turns the two characters ``%s`` into a space and knows nothing about newlines or
    tabs, so spaces are encoded as ``%s``, a literal ``%s`` is sent as two separate pieces, and
    newlines/tabs become ENTER/TAB key presses.
    """
    plan: list[tuple[str, str]] = []
    lines = text.split("\n")
    for line_no, line in enumerate(lines):
        if line_no:
            plan.append(("key", "KEYCODE_ENTER"))
        segments = line.split("\t")
        for seg_no, segment in enumerate(segments):
            if seg_no:
                plan.append(("key", "KEYCODE_TAB"))
            literal_parts = segment.split("%s")
            for part_no, part in enumerate(literal_parts):
                if part_no:
                    plan.append(("text", "%"))
                    plan.append(("text", "s"))
                for start in range(0, len(part), chunk):
                    piece = part[start : start + chunk]
                    plan.append(("text", piece.replace(" ", "%s")))
    return [(kind, value) for kind, value in plan if value]

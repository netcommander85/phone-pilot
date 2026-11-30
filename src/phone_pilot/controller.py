"""High-level phone actions shared by the MCP server and the CLI.

Coordinates passed in and reported back are always in *screenshot* pixels (the downscaled image
Claude sees). They are converted to device pixels here, right before talking to the phone.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field

from phone_pilot import parsing
from phone_pilot.adb import ADB_KEYBOARD_PKG, NO_DEVICE_HELP, Phone, PhoneError
from phone_pilot.apps import APP_ALIASES, friendly_name
from phone_pilot.imaging import Frame, frame_for, png_size, render
from phone_pilot.ui import Element, find_elements, format_element, parse_ui, screen_size_from_xml

KEYS = {
    "home": "KEYCODE_HOME",
    "back": "KEYCODE_BACK",
    "recents": "KEYCODE_APP_SWITCH",
    "app_switch": "KEYCODE_APP_SWITCH",
    "enter": "KEYCODE_ENTER",
    "delete": "KEYCODE_DEL",
    "backspace": "KEYCODE_DEL",
    "forward_delete": "KEYCODE_FORWARD_DEL",
    "tab": "KEYCODE_TAB",
    "space": "KEYCODE_SPACE",
    "escape": "KEYCODE_ESCAPE",
    "up": "KEYCODE_DPAD_UP",
    "down": "KEYCODE_DPAD_DOWN",
    "left": "KEYCODE_DPAD_LEFT",
    "right": "KEYCODE_DPAD_RIGHT",
    "move_home": "KEYCODE_MOVE_HOME",
    "move_end": "KEYCODE_MOVE_END",
    "page_up": "KEYCODE_PAGE_UP",
    "page_down": "KEYCODE_PAGE_DOWN",
    "search": "KEYCODE_SEARCH",
    "menu": "KEYCODE_MENU",
    "power": "KEYCODE_POWER",
    "wake": "KEYCODE_WAKEUP",
    "sleep": "KEYCODE_SLEEP",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "mute": "KEYCODE_VOLUME_MUTE",
    "play_pause": "KEYCODE_MEDIA_PLAY_PAUSE",
    "next_track": "KEYCODE_MEDIA_NEXT",
    "previous_track": "KEYCODE_MEDIA_PREVIOUS",
    "camera": "KEYCODE_CAMERA",
    "screenshot": "KEYCODE_SYSRQ",
}
# Keys that only navigate away or change device state; allowed even inside a blocked app.
_ESCAPE_KEYS = {
    "KEYCODE_HOME", "KEYCODE_BACK", "KEYCODE_APP_SWITCH", "KEYCODE_POWER", "KEYCODE_WAKEUP",
    "KEYCODE_SLEEP", "KEYCODE_VOLUME_UP", "KEYCODE_VOLUME_DOWN", "KEYCODE_VOLUME_MUTE",
}

# Samsung marketing names for model codes, in case the phone doesn't report one.
_MODEL_NAMES = {
    "SM-S931": "Galaxy S25",
    "SM-S936": "Galaxy S25+",
    "SM-S937": "Galaxy S25 Edge",
    "SM-S938": "Galaxy S25 Ultra",
}


def _env_int(env, name: str, default: int) -> int:
    try:
        return int(env.get(name, default))
    except ValueError:
        return default


def _env_float(env, name: str, default: float) -> float:
    try:
        return float(env.get(name, default))
    except ValueError:
        return default


def _env_flag(env, name: str) -> bool:
    return env.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    max_edge: int = 1568
    max_pixels: int = 1_150_000
    image_format: str = "jpeg"
    jpeg_quality: int = 80
    settle: float = 0.8
    blocked_apps: frozenset[str] = field(default_factory=frozenset)
    allow_shell: bool = False
    auto_screenshot: bool = True
    max_image_bytes: int = 0  # 0 = no limit; connectors cap whole tool results (~150k characters)

    @classmethod
    def from_env(cls, env=None) -> Settings:
        env = os.environ if env is None else env
        fmt = env.get("PHONE_PILOT_IMAGE_FORMAT", "jpeg").strip().lower()
        blocked = {p.strip() for p in env.get("PHONE_PILOT_BLOCKED_APPS", "").split(",") if p.strip()}
        return cls(
            max_edge=_env_int(env, "PHONE_PILOT_MAX_EDGE", 1568),
            max_pixels=_env_int(env, "PHONE_PILOT_MAX_PIXELS", 1_150_000),
            image_format="png" if fmt == "png" else "jpeg",
            jpeg_quality=min(95, max(30, _env_int(env, "PHONE_PILOT_JPEG_QUALITY", 80))),
            settle=max(0.0, _env_float(env, "PHONE_PILOT_SETTLE", 0.8)),
            blocked_apps=frozenset(blocked),
            allow_shell=_env_flag(env, "PHONE_PILOT_ALLOW_SHELL"),
            auto_screenshot=not _env_flag(env, "PHONE_PILOT_NO_AUTO_SCREENSHOT"),
            max_image_bytes=max(0, _env_int(env, "PHONE_PILOT_MAX_IMAGE_BYTES", 0)),
        )


@dataclass
class Result:
    text: str
    image: bytes | None = None
    mime: str = "image/jpeg"


class Controller:
    def __init__(self, phone: Phone | None = None, settings: Settings | None = None):
        self.phone = phone or Phone()
        self.settings = settings or Settings.from_env()
        self.frame: Frame | None = None
        self.lock = threading.RLock()  # one phone, one action at a time
        self._epoch = 0  # bumped by every action that can change the screen
        self._elements: list[Element] = []
        self._elements_epoch = -1
        self._apps: tuple[float, list[str]] | None = None

    # ================================================================ helpers
    def _new_frame(self, width: int, height: int, max_edge: int | None = None) -> Frame:
        edge = max_edge or self.settings.max_edge
        self.frame = frame_for(width, height, edge, self.settings.max_pixels)
        return self.frame

    def _ensure_frame(self) -> Frame:
        if self.frame is None:
            self._new_frame(*png_size(self.phone.screencap()))
        return self.frame  # type: ignore[return-value]

    def _point(self, x: float, y: float) -> tuple[int, int]:
        frame = self._ensure_frame()
        if not frame.contains_shot(x, y):
            raise PhoneError(
                f"({x}, {y}) is outside the {frame.shot_w}x{frame.shot_h} screenshot. "
                "Coordinates are screenshot pixels; take a new screenshot if the screen rotated."
            )
        return frame.to_device(x, y)

    def _blocked(self, fg: parsing.Foreground | None = None) -> str | None:
        if not self.settings.blocked_apps:
            return None
        fg = fg or self.phone.foreground()
        return fg.package if fg.package in self.settings.blocked_apps else None

    def _guard(self) -> None:
        package = self._blocked()
        if package:
            raise PhoneError(
                f"{friendly_name(package)} ({package}) is on this computer's blocked-apps list "
                "(PHONE_PILOT_BLOCKED_APPS), so phone-pilot won't act inside it. Ask the user to do "
                "this step themselves, or press home/back to leave the app."
            )

    def _changed(self) -> None:
        self._epoch += 1

    def _after(self, message: str, screenshot: bool | None, settle: float | None = None) -> Result:
        self._changed()
        if screenshot is None:
            screenshot = self.settings.auto_screenshot
        if not screenshot:
            return Result(message)
        time.sleep(self.settings.settle if settle is None else settle)
        shot = self.screenshot()
        return Result(f"{message}\n{shot.text}", shot.image, shot.mime)

    def _load_elements(self) -> list[Element]:
        xml = self.phone.ui_xml()
        frame = self._ensure_frame()
        size = screen_size_from_xml(xml)
        if size and (size[0] > size[1]) != (frame.device_w > frame.device_h):
            # The phone rotated since the last screenshot: re-measure from a real capture.
            frame = self._new_frame(*png_size(self.phone.screencap()))
        elements = parse_ui(xml, screen=(frame.device_w, frame.device_h))
        self._elements, self._elements_epoch = elements, self._epoch
        return elements

    def _element_by_index(self, index: int) -> Element:
        if not self._elements or self._elements_epoch != self._epoch:
            raise PhoneError(
                f"Element numbers are only valid until the next action, and the screen may have "
                f"changed since [{index}] was listed. Call phone_ui_elements (or phone_screenshot "
                "with elements=true) again, or tap by text."
            )
        for element in self._elements:
            if element.index == index:
                return element
        raise PhoneError(f"There's no element [{index}]; the last list had 1-{len(self._elements)}.")

    def _format_elements(self, elements: list[Element], limit: int = 200, max_chars: int = 30000) -> str:
        frame = self._ensure_frame()
        lines, size = [], 0
        for e in elements[:limit]:
            line = format_element(e, frame.to_shot)
            if size + len(line) > max_chars:
                break
            lines.append(line)
            size += len(line) + 1
        if len(lines) < len(elements):
            lines.append(f"... {len(elements) - len(lines)} more not shown (use a query to filter)")
        return "\n".join(lines)

    def _describe(self, element: Element) -> str:
        frame = self._ensure_frame()
        label = element.label
        x, y = frame.to_shot(*element.center)
        return f"[{element.index}] {element.cls}{f' {label!r}' if label else ''} at ({x},{y})"

    # ============================================================ observation
    def screenshot(self, with_elements: bool = False) -> Result:
        fg = self.phone.foreground()
        blocked = self._blocked(fg)
        if blocked:
            return Result(
                f"{friendly_name(blocked)} ({blocked}) is open, and it's on the blocked-apps list, "
                "so the screenshot was withheld. Ask the user to take over, or press home/back."
            )
        png = self.phone.screencap()
        width, height = png_size(png)
        elements = self._load_elements() if with_elements else []
        budget = self.settings.max_image_bytes
        edge = self.settings.max_edge
        while True:
            frame = self._new_frame(width, height, edge)
            boxes = None
            if with_elements:
                boxes = []
                for e in elements:
                    if e.actionable:
                        left, top = frame.to_shot(e.bounds[0], e.bounds[1])
                        right, bottom = frame.to_shot(e.bounds[2], e.bounds[3])
                        boxes.append((e.index, (left, top, right, bottom)))
            rendered = render(png, frame, self.settings.image_format, self.settings.jpeg_quality, boxes, budget)
            # Over budget even at low quality (busy photo screens): shrink and try again.
            if not budget or len(rendered.data) <= budget or edge <= 640:
                break
            edge = int(edge * 0.8)
        listing = ""
        if with_elements:
            listing = "\nElements (numbered boxes on the image):\n" + self._format_elements(elements)
        text = (
            f"Screenshot is {frame.shot_w}x{frame.shot_h}; use these pixel coordinates for taps and "
            f"swipes. Foreground: {fg.describe()}."
        )
        if rendered.blank:
            text += (
                " The image is completely dark: the screen may be off (try phone_unlock), or the "
                "app blocks screenshots (banking and DRM video apps do). phone_ui_elements may still work."
            )
        return Result(text + listing, rendered.data, rendered.mime)

    def ui_elements(self, query: str | None = None) -> Result:
        self._guard()
        elements = self._load_elements()
        if query:
            matches = find_elements(elements, query)
            if not matches:
                return Result(f'Nothing on screen matches "{query}". {len(elements)} elements in total.')
            return Result(self._format_elements(matches))
        if not elements:
            return Result("No elements found; this screen may be drawn as a single canvas. Use a screenshot.")
        frame = self._ensure_frame()
        header = (
            f"{len(elements)} elements. Coordinates are in the {frame.shot_w}x{frame.shot_h} "
            "screenshot space. Numbers stay valid until the next action.\n"
        )
        return Result(header + self._format_elements(elements))

    def info(self) -> Result:
        props = self.phone.getprops()
        model = props.get("ro.product.model", "?")
        name = (
            props.get("ro.product.vendor.marketname")
            or props.get("ro.product.marketname")
            or _MODEL_NAMES.get(model[:7], "")
        )
        lines = [f"Device: {name + ' ' if name else ''}({model}), serial {self.phone.serial()}"]
        android = f"Android {props.get('ro.build.version.release', '?')} (SDK {props.get('ro.build.version.sdk', '?')})"
        oneui = props.get("ro.build.version.oneui")
        if oneui and oneui.isdigit():
            value = int(oneui)
            android += f", One UI {value // 10000}.{(value // 100) % 100}"
        lines.append(android)
        png = self.phone.screencap()
        frame = self._new_frame(*png_size(png))
        lines.append(
            f"Display: {frame.device_w}x{frame.device_h} px; screenshots are {frame.shot_w}x{frame.shot_h}"
        )
        battery = self.phone.battery()
        if battery:
            lines.append(f"Battery: {battery.get('level', '?')}% ({battery.get('status', '?')})")
        state = self.phone.screen_state()
        on = {True: "on", False: "off", None: "unknown"}[state.screen_on]
        locked = {True: "locked", False: "unlocked", None: "lock state unknown"}[state.locked]
        lines.append(f"Screen: {on}, {locked}")
        lines.append(f"Foreground: {self.phone.foreground().describe()}")
        ime = self.phone.current_ime()
        has_adbkb = ime.startswith(ADB_KEYBOARD_PKG) or self.phone.has_package(ADB_KEYBOARD_PKG)
        lines.append(
            f"Keyboard: {ime or '?'}; ADBKeyBoard (for emoji/accents) "
            f"{'installed' if has_adbkb else 'not installed'}"
        )
        if self.settings.blocked_apps:
            lines.append("Blocked apps: " + ", ".join(sorted(self.settings.blocked_apps)))
        return Result("\n".join(lines))

    def devices(self, select: str | None = None) -> Result:
        entries = self.phone.devices()
        if select:
            match = next((d for d in entries if d.serial == select), None)
            if not match:
                raise PhoneError(f"{select} isn't connected. Connected: {', '.join(d.serial for d in entries) or 'none'}")
            if match.state != "device":
                raise PhoneError(f"{select} is '{match.state}', not ready. " + (
                    "Accept the debugging prompt on the phone." if match.state == "unauthorized" else ""))
            self.phone.select(select)
            self.frame = None
            self._changed()
        if not entries:
            return Result("No devices connected.\n" + NO_DEVICE_HELP)
        try:
            current = self.phone.serial()
        except PhoneError:
            current = None
        lines = []
        for d in entries:
            mark = "*" if d.serial == current else " "
            how = "wifi" if d.wireless else "usb"
            lines.append(f"{mark} {d.serial}  {d.state}  {d.model or '?'}  ({how})")
        footer = "" if current else "\nNo device selected; pass select=SERIAL."
        return Result("\n".join(lines) + footer)

    def connect(
        self, address: str | None = None, pairing_code: str | None = None, pairing_address: str | None = None
    ) -> Result:
        notes = []
        if pairing_code:
            target = pairing_address or address
            if not target and self.phone.local:
                ports = self.phone.pairing_ports()
                target = f"127.0.0.1:{ports[0]}" if ports else None
            if not target:
                raise PhoneError("Pairing needs the IP:PORT shown next to the pairing code.")
            notes.append(self.phone.pair(target, pairing_code))
            if pairing_address is None:
                address = None  # the pairing port isn't the connection port
        if not address and self.phone.local:
            self.phone.select(None)
            notes.append(self.phone.connect_local())
            self.frame = None
            self._changed()
            return Result("\n".join(notes))
        if not address:
            services = [a for kind, a in self.phone.mdns_services() if kind.startswith("_adb-tls-connect")]
            if not services:
                notes.append(
                    "Couldn't discover the phone on the network. Pass the IP:PORT shown at the top of "
                    "Settings > Developer options > Wireless debugging."
                )
                return Result("\n".join(notes))
            address = services[0]
        notes.append(self.phone.connect(address))
        self.frame = None
        self._changed()
        return Result("\n".join(notes))

    def list_apps(self, query: str | None = None) -> Result:
        packages = self._launchables(refresh=True)
        rows = []
        for package in packages:
            name = friendly_name(package)
            line = f"{package}  ({name})" if name != package else package
            if query and query.casefold() not in line.casefold():
                continue
            rows.append(line)
        if not rows:
            return Result(f'No launchable apps match "{query}".' if query else "No launchable apps found.")
        return Result(f"{len(rows)} apps:\n" + "\n".join(rows))

    def notifications(self, action: str = "read") -> Result:
        if action == "read":
            items = parsing.parse_notifications(self.phone.notifications_dump())
            if not items:
                return Result("No notifications (or none this Android version lets adb read).")
            lines = []
            for item in items[:50]:
                app = friendly_name(item.package)
                if item.package in self.settings.blocked_apps:
                    lines.append(f"- {app}: [hidden: blocked app]")
                    continue
                when = f" ({item.when:%H:%M})" if item.when else ""
                body = " - ".join(p for p in (item.title, item.text) if p)
                extra = f" [{item.sub_text}]" if item.sub_text else ""
                ongoing = " (ongoing)" if item.ongoing else ""
                lines.append(f"- {app}{when}: {body}{extra}{ongoing}")
            return Result(f"{len(items)} notifications:\n" + "\n".join(lines))
        mapping = {"open": "notifications", "quick_settings": "quick_settings", "close": "collapse"}
        if action not in mapping:
            raise PhoneError("action must be one of: read, open, quick_settings, close")
        self.phone.statusbar(mapping[action])
        return self._after(f"Notification shade: {action}.", None, settle=0.7)

    # ================================================================ actions
    def tap(self, x: float, y: float, double: bool = False, screenshot: bool | None = None) -> Result:
        self._guard()
        dx, dy = self._point(x, y)
        self.phone.tap(dx, dy, double=double)
        return self._after(f"{'Double-tapped' if double else 'Tapped'} ({x}, {y}).", screenshot)

    def tap_element(
        self,
        index: int | None = None,
        text: str | None = None,
        occurrence: int = 1,
        long_press: bool = False,
        screenshot: bool | None = None,
    ) -> Result:
        self._guard()
        element = self._pick(index, text, occurrence)
        x, y = element.center
        if long_press:
            self.phone.swipe(x, y, x, y, 800)
        else:
            self.phone.tap(x, y)
        note = " (it's marked disabled, so it may not respond)" if not element.enabled else ""
        verb = "Long-pressed" if long_press else "Tapped"
        return self._after(f"{verb} {self._describe(element)}{note}.", screenshot)

    def _pick(self, index: int | None, text: str | None, occurrence: int) -> Element:
        if index is not None:
            return self._element_by_index(index)
        if not text:
            raise PhoneError("Give either an element number (index) or the text to find.")
        elements = self._load_elements()
        matches = find_elements(elements, text)
        if not matches:
            labels = [e.label for e in elements if e.label][:25]
            raise PhoneError(
                f'Nothing on screen matches "{text}". Visible labels: '
                + (", ".join(repr(label[:40]) for label in labels) or "(none)")
            )
        if occurrence < 1 or occurrence > len(matches):
            raise PhoneError(f'"{text}" matched {len(matches)} elements; occurrence must be 1-{len(matches)}.')
        return matches[occurrence - 1]

    def long_press(self, x: float, y: float, duration_ms: int = 800, screenshot: bool | None = None) -> Result:
        self._guard()
        dx, dy = self._point(x, y)
        duration_ms = min(max(int(duration_ms), 300), 5000)
        self.phone.swipe(dx, dy, dx, dy, duration_ms)
        return self._after(f"Long-pressed ({x}, {y}) for {duration_ms} ms.", screenshot)

    def swipe(
        self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 300, screenshot: bool | None = None
    ) -> Result:
        self._guard()
        a, b = self._point(x1, y1), self._point(x2, y2)
        duration_ms = min(max(int(duration_ms), 50), 5000)
        self.phone.swipe(*a, *b, duration_ms)
        return self._after(f"Swiped ({x1}, {y1}) -> ({x2}, {y2}) in {duration_ms} ms.", screenshot)

    def scroll(
        self,
        direction: str,
        amount: float = 0.5,
        x: float | None = None,
        y: float | None = None,
        screenshot: bool | None = None,
    ) -> Result:
        self._guard()
        direction = direction.lower().strip()
        if direction not in {"up", "down", "left", "right"}:
            raise PhoneError("direction must be up, down, left or right")
        frame = self._ensure_frame()
        w, h = frame.device_w, frame.device_h
        cx, cy = self._point(x, y) if x is not None and y is not None else (w // 2, h // 2)
        amount = min(max(float(amount), 0.1), 0.9)

        def clamp(value: float, low: float, high: float) -> int:
            return int(min(max(value, low), high))

        # Stay clear of the edges: the bottom edge is the home gesture, the top edge pulls down
        # the notification shade, and the side edges are the back gesture.
        if direction in {"up", "down"}:
            half = h * amount / 2
            sign = 1 if direction == "down" else -1  # "down" = reveal content below = finger moves up
            y1, y2 = clamp(cy + sign * half, 0.1 * h, 0.9 * h), clamp(cy - sign * half, 0.1 * h, 0.9 * h)
            x1 = x2 = clamp(cx, 0.1 * w, 0.9 * w)
        else:
            half = w * amount / 2
            sign = 1 if direction == "right" else -1
            x1, x2 = clamp(cx + sign * half, 0.1 * w, 0.9 * w), clamp(cx - sign * half, 0.1 * w, 0.9 * w)
            y1 = y2 = clamp(cy, 0.1 * h, 0.9 * h)
        self.phone.swipe(x1, y1, x2, y2, 450)
        return self._after(f"Scrolled {direction}.", screenshot, settle=max(self.settings.settle, 0.9))

    def type_text(
        self,
        text: str,
        element: int | None = None,
        clear: bool = False,
        submit: bool = False,
        screenshot: bool | None = None,
    ) -> Result:
        self._guard()
        notes = []
        target = None
        if element is not None:
            target = self._element_by_index(element)
            self.phone.tap(*target.center)
            notes.append(f"focused {self._describe(target)}")
            time.sleep(0.6)
        if clear:
            self._clear_field(target)
            notes.append("cleared the field")
        if text:
            how = self.phone.type_text(text)
            notes.append(f"typed {len(text)} characters" + (f" {how}" if how else ""))
            if not how and "\n" not in text and "\t" not in text:
                notes.append(self._check_typed(text))
        if submit:
            self.phone.keyevent("KEYCODE_ENTER")
            notes.append("pressed enter")
        message = ("; ".join(notes) or "nothing to do").rstrip(".")
        return self._after(message[0].upper() + message[1:] + ".", screenshot, settle=0.5)

    def _clear_field(self, target: Element | None) -> None:
        if not self.phone.keycombination("KEYCODE_CTRL_LEFT", "KEYCODE_A"):
            count = len(target.text) if target and target.text else 80
            self.phone.keyevent("KEYCODE_MOVE_END")
            self.phone.keyevent(*["KEYCODE_DEL"] * count)
        else:
            self.phone.keyevent("KEYCODE_DEL")

    def _focused_field(self) -> Element | None:
        fields = [e for e in self._load_elements() if e.editable]
        focused = [e for e in fields if e.focused]
        if focused:
            return focused[0]
        return fields[0] if len(fields) == 1 else None

    def _check_typed(self, text: str) -> str:
        """Read the field back. Apps can drop keys from a fast burst (seen on real Android with
        search-as-you-type boxes); if that happened, fix it or say so."""
        time.sleep(0.3)
        try:
            field = self._focused_field()
        except PhoneError:
            field = None
        if field is None or field.password:
            return "couldn't read the field back to check it"
        if text in field.text:
            return "checked: the field shows it correctly"
        if _is_subsequence(field.text, text):
            # Only our own text is in the field, minus some dropped keys: safe to redo it slowly.
            self._clear_field(field)
            self.phone.type_text(text, slow=True)
            time.sleep(0.3)
            field = self._focused_field()
            if field is not None and text in field.text:
                return "the app dropped some keys, so it was cleared and retyped slowly; checked: correct now"
            shown = field.text if field is not None else "?"
            return f"WARNING: even after retyping slowly the field shows {shown!r}; the app may reformat input"
        return (
            f"WARNING: the field shows {field.text!r}, which doesn't contain the typed text exactly "
            "(keys may have been dropped, or the text went elsewhere). Check it; phone_type_text with "
            "clear=true retypes the whole field."
        )

    def press_key(
        self, key: str, long_press: bool = False, times: int = 1, screenshot: bool | None = None
    ) -> Result:
        name = key.strip()
        code = KEYS.get(name.lower().replace(" ", "_"))
        if code is None:
            if re.fullmatch(r"KEYCODE_[A-Z0-9_]+|\d{1,3}", name.upper()):
                code = name.upper()
            else:
                raise PhoneError(f"Unknown key {key!r}. Use one of: {', '.join(KEYS)}, or a KEYCODE_* name.")
        if code not in _ESCAPE_KEYS:
            self._guard()
        times = min(max(int(times), 1), 50)
        self.phone.keyevent(*[code] * times, longpress=long_press)
        label = f"{name} x{times}" if times > 1 else name
        return self._after(f"Pressed {label}{' (long press)' if long_press else ''}.", screenshot)

    def open_app(self, name: str, screenshot: bool | None = None) -> Result:
        package = self.resolve_app(name)
        if package in self.settings.blocked_apps:
            raise PhoneError(f"{package} is on the blocked-apps list; ask the user to open it themselves.")
        self.phone.launch(package)
        return self._after(f"Opened {friendly_name(package)} ({package}).", screenshot, settle=1.8)

    def resolve_app(self, name: str) -> str:
        packages = self._launchables()
        wanted = name.strip()
        if wanted in packages:
            return wanted
        key = wanted.casefold()
        for candidate in APP_ALIASES.get(key, []):
            if candidate in packages:
                return candidate
        norm = re.sub(r"[^a-z0-9]", "", key)
        if not norm:
            raise PhoneError("Give an app name or package name.")
        hits: list[str] = []
        for alias, candidates in APP_ALIASES.items():
            if norm in re.sub(r"[^a-z0-9]", "", alias):
                hits += [c for c in candidates if c in packages]
        hits += [p for p in packages if norm in re.sub(r"[^a-z0-9]", "", p.casefold())]
        hits = list(dict.fromkeys(hits))
        if len(hits) == 1:
            return hits[0]
        exact = [p for p in hits if p.rsplit(".", 1)[-1].casefold() == norm]
        if len(exact) == 1:
            return exact[0]
        if hits:
            raise PhoneError(
                f'"{name}" matches several apps: ' + ", ".join(hits[:12])
                + ". Call phone_open_app again with the exact package name."
            )
        raise PhoneError(f'No installed app matches "{name}". phone_list_apps shows what is installed.')

    def _launchables(self, refresh: bool = False) -> list[str]:
        now = time.monotonic()
        if refresh or not self._apps or now - self._apps[0] > 120:
            self._apps = (now, self.phone.launchable_packages())
        return self._apps[1]

    def open_url(self, url: str, screenshot: bool | None = None) -> Result:
        out = self.phone.open_url(url)
        if "Error" in out:
            raise PhoneError(f"The phone couldn't open that link: {out}")
        return self._after(f"Opened {url}.", screenshot, settle=1.8)

    def unlock(self) -> Result:
        steps = []
        state = self.phone.screen_state()
        if state.screen_on is not True:
            self.phone.keyevent("KEYCODE_WAKEUP")
            steps.append("woke the screen")
            time.sleep(0.7)
            state = self.phone.screen_state()
        if state.locked:
            self.phone.dismiss_keyguard()
            time.sleep(1.0)
            state = self.phone.screen_state()
            if state.locked:
                steps.append(
                    "the phone has a secure lock (PIN, pattern, password or biometrics). Ask the user "
                    "to unlock it; never try to guess or enter their credentials"
                )
            else:
                steps.append("dismissed the lock screen")
        elif state.locked is None:
            steps.append("couldn't tell whether the phone is locked; check the screenshot")
        else:
            steps.append("the phone is unlocked")
        message = "; ".join(steps)
        return self._after(message[0].upper() + message[1:] + ".", None, settle=0.3)

    def wait(self, seconds: float = 1.0) -> Result:
        seconds = min(max(float(seconds), 0.0), 30.0)
        time.sleep(seconds)
        shot = self.screenshot()
        return Result(f"Waited {seconds:g}s.\n{shot.text}", shot.image, shot.mime)

    def shell(self, command: str) -> Result:
        if not self.settings.allow_shell:
            raise PhoneError("Raw shell access is off. Set PHONE_PILOT_ALLOW_SHELL=1 to enable it.")
        out = self.phone.raw_shell(command)
        self._changed()
        if len(out) > 20000:
            out = out[:20000] + f"\n... ({len(out) - 20000} more characters cut)"
        return Result(out or "(no output)")


def _is_subsequence(short: str, long: str) -> bool:
    chars = iter(long)
    return all(c in chars for c in short)

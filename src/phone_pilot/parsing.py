"""Pure parsers for adb / dumpsys output. No I/O here, so it's easy to test."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class DeviceEntry:
    serial: str
    state: str
    info: dict[str, str] = field(default_factory=dict)

    @property
    def model(self) -> str:
        return self.info.get("model", "").replace("_", " ")

    @property
    def wireless(self) -> bool:
        return ":" in self.serial or "._adb-tls-connect." in self.serial


def parse_devices(output: str) -> list[DeviceEntry]:
    devices = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith(("List of devices", "*")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        info = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
        devices.append(DeviceEntry(parts[0], parts[1], info))
    return devices


def parse_getprop(output: str) -> dict[str, str]:
    return dict(re.findall(r"^\[([^\]]+)\]: \[(.*)\]\s*$", output, re.MULTILINE))


def parse_mdns(output: str) -> list[tuple[str, str]]:
    """Return (service_type, ip:port) for adb services announced on the network."""
    found = []
    for line in output.splitlines():
        m = re.search(r"(_adb-tls-(?:connect|pairing)\._tcp)\.?\s+(\S+:\d+)", line)
        if m:
            found.append((m.group(1), m.group(2)))
    return found


@dataclass
class Foreground:
    package: str | None = None
    activity: str | None = None
    window: str | None = None  # e.g. "NotificationShade" when no app window has focus

    def describe(self) -> str:
        if self.package:
            return self.package
        return self.window or "unknown"


_FOCUS_COMPONENT = re.compile(
    r"(?:mCurrentFocus|mFocusedApp|topResumedActivity|mResumedActivity)[=:]\s*\S*[{ ]"
    r"[^}]*?\bu\d+\s+([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)"
)
_FOCUS_WINDOW = re.compile(r"mCurrentFocus=Window\{\S+\s+u\d+\s+([^}/\s]+)\}")


def parse_foreground(output: str) -> Foreground:
    fg = Foreground()
    for line in output.splitlines():
        m = _FOCUS_COMPONENT.search(line)
        if m and fg.package is None:
            fg.package, fg.activity = m.group(1), m.group(2)
            if fg.activity.startswith("."):
                fg.activity = fg.package + fg.activity
        w = _FOCUS_WINDOW.search(line)
        if w and fg.window is None:
            fg.window = w.group(1)
    return fg


def merge_foreground(first: Foreground, second: Foreground) -> Foreground:
    return Foreground(
        package=first.package or second.package,
        activity=first.activity or second.activity,
        window=first.window or second.window,
    )


@dataclass
class ScreenState:
    screen_on: bool | None = None
    locked: bool | None = None


def parse_screen_state(output: str) -> ScreenState:
    state = ScreenState()
    m = re.search(r"mWakefulness=(\w+)", output)
    if m:
        state.screen_on = m.group(1).lower() == "awake"
    else:
        m = re.search(r"Display Power: state=(\w+)", output)
        if m:
            state.screen_on = m.group(1).upper() == "ON"
    keyguard = re.findall(r"(?:mKeyguardShowing|isKeyguardShowing|mDreamingLockscreen)=(true|false)", output)
    locked = re.search(r"mScreenLocked=(true|false)", output)
    if keyguard:
        state.locked = "true" in keyguard
    elif locked:
        state.locked = locked.group(1) == "true"
    return state


def parse_battery(output: str) -> dict[str, str]:
    info = {}
    for key in ("level", "status", "AC powered", "USB powered", "Wireless powered", "temperature"):
        m = re.search(rf"^\s*{re.escape(key)}: (.+)$", output, re.MULTILINE)
        if m:
            info[key] = m.group(1).strip()
    status_names = {"1": "unknown", "2": "charging", "3": "discharging", "4": "not charging", "5": "full"}
    if "status" in info:
        info["status"] = status_names.get(info["status"], info["status"])
    return info


def parse_components(output: str) -> list[str]:
    """Package names from `cmd package query-activities --brief` output."""
    found = re.findall(r"^\s*([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)/\S+\s*$", output, re.MULTILINE)
    return sorted(set(found))


@dataclass
class NotificationItem:
    package: str
    title: str = ""
    text: str = ""
    sub_text: str = ""
    when: datetime | None = None
    ongoing: bool = False
    key: str = ""


_EXTRA = r"^\s*android\.{name}=(?:\w+(?:\[\])? \((.*)\)|null)\s*$"


def _extra(block: str, name: str) -> str:
    m = re.search(_EXTRA.format(name=re.escape(name)), block, re.MULTILINE)
    return (m.group(1) or "").strip() if m else ""


def parse_notifications(output: str) -> list[NotificationItem]:
    """Best-effort parse of `dumpsys notification --noredact`.

    Each posted notification is a ``NotificationRecord(...)`` block whose ``extras={...}`` hold
    the title and text. Group summaries without text are skipped; duplicates are collapsed by key.
    """
    # Only the live list: stop before snoozed/archived sections when they're present.
    for marker in ("\n  Snoozed notifications", "\n  mArchive", "\n  Archive ("):
        cut = output.find(marker)
        if cut > 0:
            output = output[:cut]
    blocks = re.split(r"\n\s*NotificationRecord\(", output)[1:]
    items: dict[str, NotificationItem] = {}
    for block in blocks:
        pkg = re.search(r"pkg=(\S+)", block)
        if not pkg:
            continue
        key_m = re.search(r"\bkey=(\S+?)[:\s]", block)
        flags_m = re.search(r"^\s*flags=0x([0-9a-fA-F]+)", block, re.MULTILINE)
        flags = int(flags_m.group(1), 16) if flags_m else 0
        item = NotificationItem(
            package=pkg.group(1),
            title=_extra(block, "title") or _extra(block, "conversationTitle"),
            text=_extra(block, "bigText") or _extra(block, "text"),
            sub_text=_extra(block, "subText") or _extra(block, "summaryText"),
            ongoing=bool(flags & 0x2),
            key=key_m.group(1) if key_m else f"{pkg.group(1)}#{len(items)}",
        )
        when = re.search(r"^\s*when=(\d{12,})", block, re.MULTILINE)
        if when:
            try:
                item.when = datetime.fromtimestamp(int(when.group(1)) / 1000)
            except (OverflowError, OSError, ValueError):
                pass
        if flags & 0x200 and not item.text:  # FLAG_GROUP_SUMMARY with nothing to say
            continue
        if not (item.title or item.text):
            continue
        items.setdefault(item.key, item)
    return list(items.values())

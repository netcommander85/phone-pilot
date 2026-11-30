import json
import os
import stat
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent

INSTALLED = [
    "com.sec.android.app.launcher",
    "com.android.settings",
    "com.samsung.android.messaging",
    "com.google.android.apps.messaging",
    "com.sec.android.app.camera",
    "com.android.chrome",
    "com.google.android.youtube",
    "com.google.android.gm",
    "com.whatsapp",
    "com.spotify.music",
]


class FakePhone:
    def __init__(self, tmp: Path):
        self.state_path = tmp / "state.json"
        self.log_path = tmp / "log.jsonl"
        self.adb = tmp / ("adb.bat" if os.name == "nt" else "adb")
        self.adb.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE / "fake_adb.py"}" "$@"\n')
        self.adb.chmod(self.adb.stat().st_mode | stat.S_IEXEC)
        self.write(
            {
                "devices": [{"serial": "R5CY12ABCDE", "state": "device", "extra": "usb:1-1 product:pa2qxxx model:SM_S936B device:pa2q"}],
                "foreground": "com.android.settings",
                "ime": "com.samsung.android.honeyboard/.service.HoneyBoardService",
                "screen_on": True,
                "locked": False,
                "installed": INSTALLED,
            }
        )
        self.log_path.write_text("")

    @property
    def env(self) -> dict[str, str]:
        return {
            "PHONE_PILOT_ADB": str(self.adb),
            "FAKE_ADB_STATE": str(self.state_path),
            "FAKE_ADB_LOG": str(self.log_path),
            "PHONE_PILOT_SETTLE": "0",
            "PHONE_PILOT_LOCAL": "0",
            "PHONE_PILOT_HOME": str(self.state_path.parent / "home"),
        }

    def read(self) -> dict:
        return json.loads(self.state_path.read_text())

    def write(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state))

    def update(self, **changes) -> None:
        state = self.read()
        state.update(changes)
        self.write(state)

    def commands(self) -> list[str]:
        """Device shell commands sent so far (`adb -s X shell CMD` -> CMD)."""
        cmds = []
        for line in self.log_path.read_text().splitlines():
            argv = json.loads(line)
            if argv[:1] == ["-s"]:
                argv = argv[2:]
            if argv[:1] in (["shell"], ["exec-out"]):
                cmds.append(" ".join(argv[1:]).removesuffix(" 2>&1"))
        return cmds

    def inputs(self) -> list[str]:
        return [c for c in self.commands() if c.startswith(("input ", "am ", "ime ", "wm ", "cmd statusbar"))]

    def clear_log(self) -> None:
        self.log_path.write_text("")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    phone = FakePhone(tmp_path)
    for key, value in phone.env.items():
        monkeypatch.setenv(key, value)
    for key in ("ANDROID_SERIAL", "PHONE_PILOT_BLOCKED_APPS", "PHONE_PILOT_ALLOW_SHELL",
                "PHONE_PILOT_MAX_IMAGE_BYTES", "PHONE_PILOT_NO_AUTO_SCREENSHOT"):
        monkeypatch.delenv(key, raising=False)
    return phone


@pytest.fixture
def ctl(fake):
    from phone_pilot.controller import Controller, Settings

    return Controller(settings=Settings.from_env())

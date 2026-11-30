"""Starting after a reboot: `phone-pilot boot install`, `start --wait`, one instance at a time."""

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from phone_pilot import cli

TILE = "com.android.settings/.development.qstile.DevelopmentTiles$WirelessDebugging"


def run(*argv):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(list(argv))
    return exit_info.value.code


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "termux-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def test_boot_install_writes_script_and_tunes_the_phone(fake, home, capsys):
    fake.update(hidden=["com.termux.boot"])
    assert run("boot", "install") == 0
    out = capsys.readouterr().out
    script = home / ".termux" / "boot" / "phone-pilot"
    text = script.read_text()
    assert text.startswith("#!/data/data/com.termux/files/usr/bin/sh\n")
    assert "termux-wake-lock" in text
    assert f"{sys.executable} -m phone_pilot start --wait --log" in text and "boot.log" in text
    assert stat.S_IMODE(script.stat().st_mode) == 0o700
    state = fake.read()
    assert state["settings"]["adb_allowed_connection_time"] == "0"
    assert state["enabled_components"] == [TILE] and state["tiles"] == [TILE]
    assert "Termux:Boot is installed" in out and "Quick Settings" in out


def test_boot_install_points_to_termux_boot_download(fake, home, capsys):
    assert run("boot", "install") == 1  # script written, but Termux:Boot still missing
    out = capsys.readouterr().out
    assert "releases/download/termux-boot/termux-boot.apk" in out
    assert (home / ".termux" / "boot" / "phone-pilot").exists()


def test_tile_fallback_instructions(fake, home, capsys):
    fake.update(hidden=["com.termux.boot"], tile_supported=False)
    run("boot", "install")
    assert "Quick settings developer tiles" in capsys.readouterr().out


def test_boot_remove(fake, home, capsys):
    fake.update(hidden=["com.termux.boot"])
    run("boot", "install")
    run("boot", "remove")
    assert not (home / ".termux" / "boot" / "phone-pilot").exists()


def test_only_one_start_at_a_time_and_stop(fake, tmp_path):
    """The boot copy and a hand-started copy must not fight over the relay."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "cloudflared"
    stub.write_text("#!/bin/sh\necho 'INF |  https://calm-lake-42.trycloudflare.com  |' >&2\nexec sleep 600\n")
    stub.chmod(0o755)
    env = {**os.environ, **fake.env, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PYTHONUNBUFFERED": "1",
           "PHONE_PILOT_VERIFY_TIMEOUT": "0", "PHONE_PILOT_VERIFY_DELAY": "0", "PHONE_PILOT_NO_DOH": "1",
           "PHONE_PILOT_REGISTER_TIMEOUT": "0"}
    first = subprocess.Popen([sys.executable, "-m", "phone_pilot", "start", "--port", "18766"], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not first.stdout.readline().startswith("Activity"):
            pass
        second = subprocess.run([sys.executable, "-m", "phone_pilot", "start", "--port", "18767"], env=env,
                                capture_output=True, text=True, timeout=30)
        assert second.returncode == 1 and "already running" in second.stdout
        stop = subprocess.run([sys.executable, "-m", "phone_pilot", "stop"], env=env,
                              capture_output=True, text=True, timeout=30)
        assert "stopped phone-pilot" in stop.stdout
        assert first.wait(10) == 0
    finally:
        if first.poll() is None:
            first.kill()
    again = subprocess.run([sys.executable, "-m", "phone_pilot", "stop"], env=env,
                           capture_output=True, text=True, timeout=30)
    assert "isn't running" in again.stdout


def test_log_to_file_with_rotation(fake, tmp_path):
    log = tmp_path / "boot.log"
    log.write_text("x" * 1_100_000)
    code = subprocess.run(
        [sys.executable, "-c",
         f"import sys; from phone_pilot.cli import _log_to; _log_to({str(log)!r}); print('hello'); sys.stderr.write('err\\n')"],
        env={**os.environ, **fake.env}, timeout=30,
    ).returncode
    assert code == 0
    assert Path(str(log) + ".1").stat().st_size == 1_100_000
    text = log.read_text()
    assert "phone-pilot start =====" in text and "hello" in text and "err" in text

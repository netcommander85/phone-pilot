"""Command line: run the MCP server, check the setup, pair over Wi-Fi, print client config."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import time
from pathlib import Path

from phone_pilot import __version__
from phone_pilot.adb import PhoneError, find_adb


def _ok(msg: str) -> None:
    print(f"  [ok] {msg}")


def _bad(msg: str) -> None:
    print(f"  [!!] {msg}")


def _server_command() -> tuple[str, list[str]]:
    """An absolute command that starts the server, for GUI clients that don't share your PATH."""
    script = Path(sys.argv[0])
    if script.stem == "phone-pilot" and script.exists():
        return str(script.resolve()), ["serve"]
    found = shutil.which("phone-pilot")
    if found:
        return str(Path(found).resolve()), ["serve"]
    return sys.executable, ["-m", "phone_pilot", "serve"]


def cmd_config(_args) -> int:
    command, args = _server_command()
    env = {}
    try:
        env["PHONE_PILOT_ADB"] = str(Path(find_adb()).resolve())
    except PhoneError:
        print("(adb wasn't found; install platform-tools, then run this again)\n", file=sys.stderr)
    entry = {"command": command, "args": args}
    if env:
        entry["env"] = env
    print("Claude Desktop: add this to claude_desktop_config.json")
    print("  macOS:   ~/Library/Application Support/Claude/claude_desktop_config.json")
    print("  Windows: %APPDATA%\\Claude\\claude_desktop_config.json")
    print("  (or Claude Desktop > Settings > Developer > Edit Config), then restart Claude.\n")
    print(json.dumps({"mcpServers": {"phone": entry}}, indent=2))
    env_flags = " ".join(f"-e {k}={shlex.quote(v)}" for k, v in env.items())
    print("\nClaude Code:")
    print(f"  claude mcp add --scope user {env_flags} phone -- {shlex.quote(command)} {' '.join(args)}")
    return 0


def cmd_doctor(_args) -> int:
    from phone_pilot.controller import Controller

    problems = 0
    print(f"phone-pilot {__version__}\n\n1. adb")
    try:
        adb_path = find_adb()
        ctl = Controller()
        version = ctl.phone.adb.text(["version"], timeout=15).splitlines()[0]
        _ok(f"{adb_path} ({version})")
    except PhoneError as exc:
        _bad(str(exc))
        return 1

    print("\n2. Phone connection")
    try:
        devices = ctl.phone.devices()
        for d in devices:
            print(f"       {d.serial}  {d.state}  {d.model}")
        serial = ctl.phone.serial()
        _ok(f"using {serial}")
    except PhoneError as exc:
        _bad(str(exc))
        return 1

    print("\n3. Device")
    info_text = ""
    try:
        info_text = ctl.info().text
        for line in info_text.splitlines():
            print(f"       {line}")
        _ok("device info readable")
    except PhoneError as exc:
        problems += 1
        _bad(str(exc))

    print("\n4. Screenshot")
    try:
        start = time.monotonic()
        shot = ctl.screenshot()
        took = time.monotonic() - start
        size = len(shot.image or b"") // 1024
        _ok(f"{ctl.frame.shot_w}x{ctl.frame.shot_h} {shot.mime}, {size} KB in {took:.1f}s")
        if "completely dark" in shot.text:
            _bad("the screenshot is black: wake the phone, or the current app blocks capture")
    except PhoneError as exc:
        problems += 1
        _bad(str(exc))

    print("\n5. On-screen elements (uiautomator)")
    try:
        start = time.monotonic()
        result = ctl.ui_elements()
        _ok(f"{result.text.splitlines()[0]} ({time.monotonic() - start:.1f}s)")
    except PhoneError as exc:
        problems += 1
        _bad(str(exc))

    if "ADBKeyBoard (for emoji/accents) not installed" in info_text:
        print("\n  Tip: install ADBKeyBoard to type emoji and non-Latin text (see README).")

    print()
    if problems:
        print(f"{problems} problem(s) found. See README > Troubleshooting.")
        return 1
    print("All good. Run `phone-pilot config` to print the Claude Desktop / Claude Code setup.")
    return 0


def cmd_pair(args) -> int:
    from phone_pilot.adb import Phone

    try:
        print(Phone().pair(args.address, args.code))
    except PhoneError as exc:
        print(exc, file=sys.stderr)
        return 1
    print("Now run: phone-pilot connect IP:PORT  (the address at the top of the Wireless debugging screen)")
    return 0


def cmd_connect(args) -> int:
    from phone_pilot.controller import Controller

    try:
        print(Controller().connect(args.address).text)
    except PhoneError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def cmd_screenshot(args) -> int:
    from phone_pilot.controller import Controller

    try:
        shot = Controller().screenshot(with_elements=args.elements)
    except PhoneError as exc:
        print(exc, file=sys.stderr)
        return 1
    if not shot.image:
        print(shot.text, file=sys.stderr)
        return 1
    out = Path(args.output)
    if out.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        out = out.with_suffix(".png" if shot.mime == "image/png" else ".jpg")
    out.write_bytes(shot.image)
    print(f"Saved {out}\n{shot.text}")
    return 0


def cmd_serve(args) -> int:
    if args.allow_shell:
        os.environ["PHONE_PILOT_ALLOW_SHELL"] = "1"
    if args.blocked_apps:
        os.environ["PHONE_PILOT_BLOCKED_APPS"] = args.blocked_apps
    import logging

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="phone-pilot: %(message)s")
    from phone_pilot.server import serve

    serve()
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="phone-pilot", description="Let Claude control an Android phone.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-s", "--serial", help="device serial to use (default: the only connected one)")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="run the MCP server on stdio (default)")
    serve.add_argument("--allow-shell", action="store_true", help="add a raw adb shell tool")
    serve.add_argument("--blocked-apps", help="comma-separated packages Claude may not see or touch")
    serve.set_defaults(func=cmd_serve)

    sub.add_parser("doctor", help="check adb, the phone connection, screenshots and UI access").set_defaults(
        func=cmd_doctor
    )
    sub.add_parser("config", help="print Claude Desktop / Claude Code config").set_defaults(func=cmd_config)

    pair = sub.add_parser("pair", help="pair over Wi-Fi with a pairing code (first time only)")
    pair.add_argument("address", help="IP:PORT shown in the 'Pair device with pairing code' dialog")
    pair.add_argument("code", help="the 6-digit pairing code")
    pair.set_defaults(func=cmd_pair)

    connect = sub.add_parser("connect", help="connect over Wi-Fi")
    connect.add_argument("address", nargs="?", help="IP:PORT from the Wireless debugging screen (omit to discover)")
    connect.set_defaults(func=cmd_connect)

    shot = sub.add_parser("screenshot", help="save what Claude would see to a file")
    shot.add_argument("output", nargs="?", default="phone.jpg")
    shot.add_argument("--elements", action="store_true", help="number the tappable elements")
    shot.set_defaults(func=cmd_screenshot)

    args = parser.parse_args(argv)
    if args.serial:
        os.environ["ANDROID_SERIAL"] = args.serial
    if not getattr(args, "func", None):
        args = parser.parse_args([*(argv or sys.argv[1:]), "serve"])
        if args.serial:
            os.environ["ANDROID_SERIAL"] = args.serial
    sys.exit(args.func(args))

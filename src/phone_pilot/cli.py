"""Command line: start the connector, pair Wireless debugging, check the setup, and more."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from phone_pilot import __version__
from phone_pilot.adb import PhoneError, find_adb, is_termux

# Connector tool results are capped at ~150k characters, and a base64 image grows by a third.
CONNECTOR_IMAGE_BUDGET = "80000"


def _ok(msg: str) -> None:
    print(f"  [ok] {msg}")


def _bad(msg: str) -> None:
    print(f"  [!!] {msg}")


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


# ------------------------------------------------------------------ start (phone + Claude app)


def _log_call(name: str, arguments: dict) -> None:
    shown = []
    for key, value in arguments.items():
        if key in ("text", "command"):
            value = f"<{len(str(value))} chars>"  # don't echo what's typed onto the screen log
        shown.append(f"{key}={value}")
    print(f"  {datetime.now():%H:%M:%S}  {name} {' '.join(shown)}".rstrip(), flush=True)


def _termux(*command: str, data: str | None = None) -> bool:
    """Run a Termux helper if it exists. Termux:API helpers hang without the app, hence the timeout."""
    if not shutil.which(command[0]):
        return False
    try:
        subprocess.run(command, input=data, text=True, timeout=5, capture_output=True)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _banner(url: str, permanent: bool = False) -> None:
    line = "=" * 60
    print(f"\n{line}\n  Connector URL (keep it private - it controls your phone):\n\n{url}\n\n{line}")
    if permanent:
        print(
            "This address is permanent (your own Cloudflare relay): set it in your Phone\n"
            "connector once and it keeps working across restarts. Leave Termux running.\n"
        )
        return
    print(
        "In the Claude app or claude.ai: Settings > Connectors > Add custom connector,\n"
        "name it 'Phone', paste the URL, and save. Then, in a chat, ask Claude to do\n"
        "something on your phone. Leave Termux running in the background.\n"
    )


def _stop_on_sigterm() -> None:
    """Treat `kill` / Termux closing like Ctrl+C, so links shut down cleanly."""
    import signal

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)


def cmd_start(args) -> int:
    from phone_pilot.controller import Controller

    _stop_on_sigterm()
    from phone_pilot.mcp_lite import make_http_server, run_http_in_background
    from phone_pilot.remote import Tunnel, explain, load_token, save_url, verify
    from phone_pilot.server import build_server

    os.environ.setdefault("PHONE_PILOT_MAX_IMAGE_BYTES", CONNECTOR_IMAGE_BUDGET)
    if args.blocked_apps:
        os.environ["PHONE_PILOT_BLOCKED_APPS"] = args.blocked_apps
    print(f"phone-pilot {__version__}\n")
    if _termux("termux-wake-lock"):
        _ok("holding a wake lock so Android doesn't pause Termux")

    ctl = Controller()
    ctl.phone.avoid_ports.add(args.port)
    try:
        serial = ctl.phone.serial()
        model = ctl.phone.getprops().get("ro.product.model", "?")
        _ok(f"connected to the phone ({model}, {serial})")
    except PhoneError as exc:
        _bad(str(exc))
        return 1
    if args.keep_alive and ctl.phone.local:
        # Android 12+ kills "phantom" child processes of background apps; Termux's server is one.
        ctl.phone.shell("settings put global settings_enable_monitor_phantom_procs false")
        _ok("turned off Android's background child-process limit (keeps this server alive)")

    from phone_pilot.relay import load_relay

    relay_cfg = None if args.quick_tunnel else load_relay()
    if relay_cfg:
        if args.new_token:
            _bad("with a relay, rotate secrets with: phone-pilot relay setup --new-token")
            return 1
        return _run_relay(relay_cfg, build_server(ctl, on_call=_log_call))

    token = load_token(rotate=args.new_token)
    path = f"/{token}/mcp"
    server = build_server(ctl, on_call=_log_call)
    try:
        httpd = make_http_server(server, "127.0.0.1", args.port, path)
    except OSError as exc:
        _bad(f"port {args.port} is busy ({exc}); is phone-pilot already running? Try --port 8766.")
        return 1
    run_http_in_background(httpd)
    local_url = f"http://127.0.0.1:{args.port}{path}"
    _ok(f"MCP server listening on 127.0.0.1:{args.port}")

    if args.no_tunnel:
        print(f"\nLocal URL (no tunnel): {local_url}\n")
        return _wait_forever(httpd)

    tunnel = Tunnel(args.port)
    try:
        while True:
            print("  ...  opening a Cloudflare tunnel (takes a few seconds)", flush=True)
            def waiting(seconds: float, reason: str) -> None:
                _bad(f"Cloudflare is busy ({reason.split('] ')[-1][:80]}); retrying in {seconds:g}s")

            try:
                public = tunnel.start(on_wait=waiting)
            except PhoneError as exc:
                _bad(str(exc))
                return 1
            url = public + path
            save_url(url, args.port)
            if tunnel.wait_registered(float(os.environ.get("PHONE_PILOT_REGISTER_TIMEOUT", 90))):
                _ok(f"tunnel connected to Cloudflare ({tunnel.protocol or 'ok'})")
            else:
                _bad("cloudflared hasn't connected to Cloudflare yet; checking anyway")
            # Give the brand-new name a moment to publish before this phone looks it up, so its DNS
            # cache doesn't remember "no such address".
            time.sleep(float(os.environ.get("PHONE_PILOT_VERIFY_DELAY", 5)))
            print("  ...  checking the public URL the way Claude will call it", flush=True)
            result = verify(url, timeout=float(os.environ.get("PHONE_PILOT_VERIFY_TIMEOUT", 90)))
            (_ok if result.ok else _bad)("self-check: " + explain(result))
            if _termux("termux-clipboard-set", data=url):
                _ok("copied the connector URL to the clipboard")
            _banner(url)
            print("Activity (Ctrl+C to stop):", flush=True)
            while tunnel.alive():
                time.sleep(1)
            print(
                "\n  [!!] The tunnel stopped. Reopening it; the URL will CHANGE, so update the "
                "connector in Claude with the new one.",
                flush=True,
            )
            time.sleep(3)
    except KeyboardInterrupt:
        print("\nStopping.")
        return 0
    finally:
        tunnel.stop()
        httpd.shutdown()
        _termux("termux-wake-unlock")


def _wait_forever(httpd) -> int:
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        httpd.shutdown()
        return 0


def _run_relay(cfg, server) -> int:
    import threading

    from phone_pilot.relay import RelayAgent

    def say(message: str) -> None:
        print(f"  {datetime.now():%H:%M:%S}  relay: {message}", flush=True)

    agent = RelayAgent(cfg, server, say=say)
    threading.Thread(target=agent.run, name="relay", daemon=True).start()
    if not agent.connected.wait(30):
        _bad("couldn't reach your relay yet; still trying in the background")
    _banner(cfg.connector_url(), permanent=True)
    print("Activity (Ctrl+C to stop):", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nStopping.")
        return 0
    finally:
        agent.close()
        _termux("termux-wake-unlock")


def cmd_relay_setup(args) -> int:
    import getpass

    from phone_pilot.relay import (
        CloudflareAPI, RelayConfig, deploy, ensure_workers_dev, load_relay, new_agent_token,
        pick_account, save_relay, wait_until_live,
    )
    from phone_pilot.remote import load_token

    print("Setting up your permanent phone-pilot address on Cloudflare.\n")
    token = args.api_token or os.environ.get("CLOUDFLARE_API_TOKEN") or ""
    if not token:
        print("Paste your Cloudflare API token (made from the 'Edit Cloudflare Workers' template).")
        try:
            token = getpass.getpass("Token (hidden as you paste): ")
        except (EOFError, KeyboardInterrupt):
            return 1
    if not token.strip():
        _bad("no token given")
        return 1
    api = CloudflareAPI(token)
    try:
        account, name = pick_account(api, args.account)
        _ok(f"Cloudflare account: {name or account}")
        existing = load_relay()
        agent_token = new_agent_token() if (args.new_token or not existing) else existing.agent_token
        connector_token = load_token(rotate=args.new_token)
        deploy(api, account, connector_token, agent_token, say=print)
        _ok("relay deployed (a Worker named 'phone-pilot' in your account)")
        subdomain = ensure_workers_dev(api, account)
        cfg = RelayConfig(base=f"https://phone-pilot.{subdomain}.workers.dev", agent_token=agent_token,
                          account_id=account)
        save_relay(cfg)
        _ok(f"address: {cfg.base}")
    except PhoneError as exc:
        _bad(str(exc))
        return 1
    if not args.no_wait:
        print("  ...  waiting for the address to come online (a few minutes the first time)", flush=True)
        problem = wait_until_live(cfg)
        if problem:
            _bad(f"not answering yet ({problem}); it can take a while. `phone-pilot check` tests it later.")
        else:
            _ok("the relay answers")
    _banner(cfg.connector_url(), permanent=True)
    print("Update your Phone connector to this URL (last time!), then run: phone-pilot start")
    return 0


def cmd_relay_off(args) -> int:
    from phone_pilot.relay import forget_relay

    if forget_relay():
        print("Relay turned off; `phone-pilot start` uses a temporary Cloudflare tunnel again.\n"
              "(The Worker stays in your Cloudflare account; `phone-pilot relay setup` reuses it.)")
    else:
        print("No relay was set up.")
    return 0


def _check_relay(cfg) -> int:
    from phone_pilot.relay import status_request
    from phone_pilot.remote import _classify

    url = cfg.connector_url()
    print(f"Connector URL (permanent):\n{url}\n")
    try:
        reply = _post_json(url, status_request())
    except Exception as exc:  # noqa: BLE001
        _bad(f"can't reach your relay: {_classify(exc).detail}")
        return 1
    if reply.get("result", {}).get("connected"):
        _ok("the relay is up and this phone is connected to it; Claude can reach the phone")
        return 0
    _bad("the relay is up, but the phone isn't connected to it. Run `phone-pilot start`.")
    return 1


def _post_json(url: str, payload: dict) -> dict:
    import urllib.request

    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())


def cmd_check(args) -> int:
    """Re-test a running `phone-pilot start`: the local server, then the public URL."""
    from phone_pilot.relay import load_relay
    from phone_pilot.remote import Check, _post, explain, saved_port, saved_url, verify

    relay_cfg = load_relay()
    if relay_cfg:
        return _check_relay(relay_cfg)
    url = saved_url()
    if not url:
        print("No connector URL yet. Run: phone-pilot start", file=sys.stderr)
        return 1
    path = "/" + url.split("/", 3)[3]
    port = saved_port()
    print(f"Connector URL:\n{url}\n")
    try:
        _post(f"http://127.0.0.1:{port}{path}", timeout=10)
        _ok(f"phone-pilot is running on this phone (port {port})")
    except Exception:  # noqa: BLE001
        _bad("phone-pilot isn't running. Start it with `phone-pilot start` (the URL will change).")
        return 1
    result: Check = verify(url, timeout=getattr(args, "timeout", 30))
    (_ok if result.ok else _bad)("public URL " + explain(result))
    if result.ok:
        print("\nIf Claude still can't connect, make sure the connector's URL is exactly the one above.")
    return 0 if result.ok else 1


def cmd_url(args) -> int:
    from phone_pilot.relay import load_relay
    from phone_pilot.remote import saved_url

    relay_cfg = load_relay()
    url = relay_cfg.connector_url() if relay_cfg else saved_url()
    if not url:
        print("No connector URL yet. Run: phone-pilot start", file=sys.stderr)
        return 1
    print(url)
    return 0


# ------------------------------------------------------------------ pairing & connecting


def cmd_pair(args) -> int:
    from phone_pilot.adb import Phone

    phone = Phone()
    address = args.address
    if not address and phone.local:
        ports = phone.pairing_ports()
        if ports:
            address = str(ports[0])
            print(f"Found the pairing dialog (port {address}).")
    if not address:
        hint = "the number after ':' in the dialog" if phone.local else "IP:PORT shown in the dialog"
        address = _ask(f"Pairing port ({hint}): ")
    if address.isdigit():
        address = f"127.0.0.1:{address}"
    code = args.code or _ask("6-digit pairing code: ")
    try:
        out = phone.pair(address, code)
        print(out)
        if "success" not in out.lower():
            return 1
        if phone.local:
            time.sleep(1)
            print(phone.connect_local())
            print("Paired. Now run: phone-pilot start")
        else:
            print("Now run: phone-pilot connect IP:PORT (the address at the top of Wireless debugging)")
    except PhoneError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def cmd_connect(args) -> int:
    from phone_pilot.controller import Controller

    try:
        print(Controller().connect(args.address).text)
    except PhoneError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


# ------------------------------------------------------------------ checks & utilities


def cmd_doctor(_args) -> int:
    from phone_pilot.controller import Controller

    problems = 0
    where = "Termux on the phone itself" if is_termux() else "a computer"
    print(f"phone-pilot {__version__}, running on {where}\n\n1. adb")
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
        serial = ctl.phone.serial()
        for d in ctl.phone.devices():
            print(f"       {d.serial}  {d.state}  {d.model}")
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

    if is_termux():
        print("\n6. Connector")
        if shutil.which("cloudflared"):
            _ok("cloudflared installed")
        else:
            problems += 1
            _bad("cloudflared missing: pkg install cloudflared")

    if "ADBKeyBoard (for emoji/accents) not installed" in info_text:
        print("\n  Tip: install ADBKeyBoard to type emoji and non-Latin text (see README).")
    print()
    if problems:
        print(f"{problems} problem(s) found. See README > Troubleshooting.")
        return 1
    print("All good. Run `phone-pilot start`." if is_termux() else "All good. Run `phone-pilot config`.")
    return 0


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
    if is_termux():
        print("On the phone, run `phone-pilot start`: it prints a connector URL for the Claude app.")
        return 0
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
    from phone_pilot.mcp_lite import make_http_server, serve_stdio
    from phone_pilot.server import build_server

    if not args.http:
        serve_stdio(build_server())
        return 0
    from phone_pilot.remote import load_token

    os.environ.setdefault("PHONE_PILOT_MAX_IMAGE_BYTES", CONNECTOR_IMAGE_BUDGET)
    path = f"/{load_token()}/mcp"
    httpd = make_http_server(build_server(on_call=_log_call), args.host, args.port, path)
    print(f"Serving MCP at http://{args.host}:{args.port}{path}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def _load_settings_file() -> None:
    """KEY=VALUE lines from ~/.config/phone-pilot/settings.env (easier than env vars on a phone)."""
    from phone_pilot.remote import config_dir

    path = config_dir() / "settings.env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="phone-pilot", description="Let Claude control an Android phone.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-s", "--serial", help="device serial to use (default: the only connected one)")
    sub = parser.add_subparsers(dest="command")

    start = sub.add_parser("start", help="on the phone: run the server + tunnel and print the connector URL")
    start.add_argument("--port", type=int, default=8765)
    start.add_argument("--new-token", action="store_true", help="make a new secret URL (old URLs stop working)")
    start.add_argument("--no-tunnel", action="store_true", help="serve on localhost only")
    start.add_argument("--no-keep-alive", dest="keep_alive", action="store_false",
                       help="don't change Android's child-process limit")
    start.add_argument("--blocked-apps", help="comma-separated packages Claude may not see or touch")
    start.add_argument("--quick-tunnel", action="store_true",
                       help="use a temporary Cloudflare tunnel even if a relay is set up")
    start.set_defaults(func=cmd_start)

    sub.add_parser("url", help="print the connector URL").set_defaults(func=cmd_url)

    relay = sub.add_parser("relay", help="a permanent address via your own free Cloudflare account")
    relay_sub = relay.add_subparsers(dest="relay_command", required=True)
    setup = relay_sub.add_parser("setup", help="deploy (or update) the relay with a Cloudflare API token")
    setup.add_argument("--api-token", help="Cloudflare API token (asked for if omitted)")
    setup.add_argument("--account", help="Cloudflare account ID, if the token sees several")
    setup.add_argument("--new-token", action="store_true", help="make new secrets (old connector URL stops working)")
    setup.add_argument("--no-wait", action="store_true", help="don't wait for the new address to come online")
    setup.set_defaults(func=cmd_relay_setup)
    relay_sub.add_parser("off", help="go back to temporary tunnels").set_defaults(func=cmd_relay_off)
    relay_sub.add_parser("status", help="is the relay up and the phone connected?").set_defaults(func=cmd_check)

    check = sub.add_parser("check", help="test the running server and its public URL (run in a 2nd Termux session)")
    check.add_argument("--timeout", type=float, default=30, help="seconds to keep retrying the public URL")
    check.set_defaults(func=cmd_check)

    pair = sub.add_parser("pair", help="pair with Wireless debugging (one time)")
    pair.add_argument("address", nargs="?", help="pairing PORT (on the phone) or IP:PORT; found automatically if omitted")
    pair.add_argument("code", nargs="?", help="the 6-digit pairing code (asked for if omitted)")
    pair.set_defaults(func=cmd_pair)

    connect = sub.add_parser("connect", help="(re)connect over Wireless debugging")
    connect.add_argument("address", nargs="?", help="IP:PORT (omit to find it automatically)")
    connect.set_defaults(func=cmd_connect)

    sub.add_parser("doctor", help="check adb, the phone connection, screenshots and UI access").set_defaults(
        func=cmd_doctor
    )

    serve = sub.add_parser("serve", help="run the MCP server on stdio (desktop apps) or --http")
    serve.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--allow-shell", action="store_true", help="add a raw adb shell tool")
    serve.add_argument("--blocked-apps", help="comma-separated packages Claude may not see or touch")
    serve.set_defaults(func=cmd_serve)

    sub.add_parser("config", help="print Claude Desktop / Claude Code config (computers)").set_defaults(
        func=cmd_config
    )

    shot = sub.add_parser("screenshot", help="save what Claude would see to a file")
    shot.add_argument("output", nargs="?", default="phone.jpg")
    shot.add_argument("--elements", action="store_true", help="number the tappable elements")
    shot.set_defaults(func=cmd_screenshot)

    _load_settings_file()
    args = parser.parse_args(argv)
    if args.serial:
        os.environ["ANDROID_SERIAL"] = args.serial
    if not getattr(args, "func", None):
        default = "start" if is_termux() else "serve"
        args = parser.parse_args([*(argv if argv is not None else sys.argv[1:]), default])
    sys.exit(args.func(args))

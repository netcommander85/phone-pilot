# phone-pilot

Let Claude see and control your Android phone, the way computer use controls a desktop.
Claude takes screenshots, reads what's on screen, taps, swipes, types, opens apps and reads
your notifications. Built for the **Samsung Galaxy S25+** (One UI 7/8); it works on any
Android 11+ phone.

**No computer needed.** phone-pilot runs on the phone itself, inside Termux. It controls the
phone through Android's built-in Wireless debugging and reaches Claude as a custom connector:

```
Claude app / claude.ai ──HTTPS──▶ your Cloudflare relay (or a temporary tunnel) ◀──WebSocket── phone-pilot (Termux) ──adb, Wireless debugging──▶ the same phone
```

[![tests](https://github.com/netcommander85/phone-pilot/actions/workflows/tests.yml/badge.svg)](https://github.com/netcommander85/phone-pilot/actions/workflows/tests.yml)
Every push is tested on a real Android 15 emulator in GitHub Actions. Open a run and download
**emulator-screenshots** to see exactly what Claude sees.

## What Claude can do

| Tool | What it does |
|---|---|
| `phone_screenshot` | See the screen. With `elements=true`, the tappable elements are numbered on the image |
| `phone_ui_elements` | List buttons, fields, switches and rows, with their coordinates (from Android's accessibility tree) |
| `phone_tap` / `phone_tap_element` | Tap a point, or tap an element by its number or its visible text |
| `phone_long_press`, `phone_swipe`, `phone_scroll` | Touch gestures. Scrolling stays clear of One UI's edge gestures |
| `phone_type_text` | Type into a field, optionally clearing it first and pressing Enter afterwards |
| `phone_press_key` | Back, home, recents, enter, volume, media keys… |
| `phone_open_app`, `phone_list_apps` | Open apps by name ("Messages", "Camera", "Spotify") or package |
| `phone_open_url` | Open links and deep links |
| `phone_notifications` | Read notifications as text, or open and close the shade and quick settings |
| `phone_unlock`, `phone_wait`, `phone_info`, `phone_connect` | Wake the phone, wait for loading, get status, and reconnect |

## Setup on the phone (about 15 minutes, once)

### 1. Install Termux

Termux is a free Linux terminal app. Install the **GitHub build**; the Play Store version is
limited.

1. On the phone, open <https://github.com/termux/termux-app/releases/latest> and download the
   file ending in **`arm64-v8a.apk`**.
2. Open it and allow your browser to install apps when asked.
   - If Samsung blocks the install, turn off **Settings › Security and privacy › Auto Blocker**.
     It blocks sideloaded apps and debugging commands.

### 2. Turn on Wireless debugging

1. **Developer options:** Settings › About phone › Software information › tap **Build number**
   7 times.
2. Connect to **Wi-Fi**. Wireless debugging only works on Wi-Fi, not mobile data.
3. Settings › Developer options › **Wireless debugging** › on. Tick *Always allow on this
   network* if asked.

### 3. Keep Termux alive in the background

One UI aggressively stops background apps, so:

- Settings › Apps › Termux › Battery › **Unrestricted**.
- Settings › Battery › Background usage limits › **Never auto sleeping apps** › add Termux.

### 4. Install phone-pilot

Open Termux and paste:

```bash
curl -fsSL https://raw.githubusercontent.com/netcommander85/phone-pilot/main/termux/install.sh | bash
```

This installs Python, adb and cloudflared from Termux's own packages, then phone-pilot from
this repo.

### 5. Pair Termux with Wireless debugging (once)

Android closes the pairing code when you switch apps, so use **split screen**:

1. Open Settings › Developer options › Wireless debugging. Open Recents, tap the Settings icon
   at the top of its card › **Open in split screen view**, and pick Termux for the other half.
2. In Settings, tap **Pair device with pairing code**.
3. In Termux, run `phone-pilot pair` and type the 6-digit code. It finds the pairing port by
   itself.

### 6. Start it and connect Claude

In Termux:

```bash
phone-pilot start
```

It connects to the phone, starts the server, opens a free Cloudflare tunnel, checks it end to
end, and prints a **connector URL** like
`https://some-words.trycloudflare.com/<secret>/mcp`.

1. In Termux, long-press the URL and copy it. You can also run `phone-pilot url` to print it
   again.
2. Open **claude.ai** in your browser (or the Claude app) › Settings › **Connectors** › **Add
   custom connector**. Name it "Phone", paste the URL, and add it. Custom connectors work on
   every plan; the Free plan allows one.
3. In a chat, make sure the Phone connector is on (the tools/connectors menu in the chat box),
   then ask:

> Open Spotify and play my Discover Weekly.
>
> What notifications did I get this morning?
>
> Turn on Wi-Fi calling in Settings.

Termux shows each action Claude takes as it happens. Leave it running in the background.

### 7. A permanent address (recommended)

Without this, `phone-pilot start` uses a free temporary Cloudflare tunnel. Its address changes
on every start, and Cloudflare sometimes refuses new ones (HTTP 429). A free Cloudflare account
gives you a permanent address instead: a small relay (a Cloudflare Worker) runs in your account,
and the phone keeps a connection open to it.

1. Create a free account at <https://dash.cloudflare.com/sign-up> and verify your email.
2. Open <https://dash.cloudflare.com/profile/api-tokens>, tap **Create Token**, then **Use
   template** next to **Edit Cloudflare Workers**. Under *Account Resources* pick your account
   and leave the rest. Tap **Continue to summary**, then **Create Token**, and copy it.
3. In Termux (stop `phone-pilot start` first with Ctrl+C):
   ```bash
   phone-pilot relay setup
   ```
   Paste the token when asked; the input stays hidden. phone-pilot deploys the relay and prints
   your permanent connector URL, like `https://phone-pilot.phone-1a2b3c4d.workers.dev/<secret>/mcp`.
   - The token goes only to Cloudflare and isn't saved. You only need it again to update the relay.
   - The first time, the new address can take a few minutes to come online.
4. Update your Phone connector in Claude to that URL. It's the last time you'll need to.
5. Run `phone-pilot start`. It now connects to your relay and reconnects by itself if Wi-Fi blips.

While the phone is off or Termux isn't running, Claude still sees the Phone tools, and a tool call
answers "your phone isn't connected" with how to fix it. Everything fits Cloudflare's free plan.
`phone-pilot relay status` checks the relay and the link; `phone-pilot relay off` goes back to
temporary tunnels.

### 8. Start automatically after a reboot

1. Install **Termux:Boot**, the add-on that runs things at startup. Download
   <https://github.com/netcommander85/phone-pilot/releases/download/termux-boot/termux-boot.apk>,
   install it, and **open it once**, which lets Android start it after a reboot. This repo builds
   it from Termux's source with the same public signing key as Termux's GitHub releases, and checks
   the key before publishing. The F-Droid copy won't install next to Termux from GitHub.
2. With Wireless debugging on, run this in Termux:
   ```bash
   phone-pilot boot install
   ```
   It sets up the startup script, adds a **Wireless debugging tile** to Quick Settings, and turns
   off Android's 7-day expiry of the pairing.

After a restart, phone-pilot starts by itself and connects to your relay. Android usually turns
Wireless debugging off when the phone restarts, and only you can turn it back on: swipe down, tap
the **Wireless debugging** tile, and phone-pilot connects within seconds. Until then, Claude is
told to ask you to do exactly that.

- `phone-pilot log` shows what the startup copy did.
- `phone-pilot stop` stops it, for example before running `phone-pilot start` by hand. Only one
  copy runs at a time.
- `phone-pilot boot remove` turns autostart off.

### Day to day

- After a restart, or if Wireless debugging switched off, turn it back on. With autostart
  (step 8), that's all; otherwise open Termux and run `phone-pilot start`.
- With the relay (step 7), the connector URL never changes. Without it, **the tunnel URL changes
  every time** `phone-pilot start` runs, so you need to update the connector each time.
- If Claude says the phone isn't connected, Wireless debugging is probably off. Turn it on;
  phone-pilot reconnects by itself.

## Safety and privacy

Your phone holds your messages, money and accounts, so phone-pilot has these guardrails:

- **The connector URL is the key.** Anyone with it can control your phone while
  `phone-pilot start` is running. It contains a 256-bit secret; every request without it gets
  a 404. Don't share it. To revoke old URLs, run `phone-pilot start --new-token` (temporary
  tunnel) or `phone-pilot relay setup --new-token` (relay).
- **The relay runs in your own Cloudflare account.** It only forwards requests that carry the
  secret, and the phone connects to it with a second secret of its own. Both are stored as
  Worker secrets and in Termux's private storage.
- **Screenshots go to Claude.** Anything on screen while Claude works is sent to the model.
- **Blocked apps.** List packages Claude must not see or touch (banking, password managers).
  phone-pilot won't screenshot, read, tap or type in them, and hides their notifications:
  ```bash
  mkdir -p ~/.config/phone-pilot
  echo 'PHONE_PILOT_BLOCKED_APPS=com.chase.sig.android,com.samsung.android.spay' >> ~/.config/phone-pilot/settings.env
  ```
  `phone-pilot start --blocked-apps …` works too. Ask Claude to "list apps" to find package names.
- **No PINs or passwords.** Claude is told never to type passwords, PINs or 2FA codes, to
  leave secure lock screens to you, and to ask before sending, posting, buying, deleting or
  changing security settings.
- **No raw shell.** The `phone_shell` tool only exists with `PHONE_PILOT_ALLOW_SHELL=1`.
- `phone-pilot start` turns off Android's "phantom process" limit
  (`settings_enable_monitor_phantom_procs`), which otherwise kills Termux's background server.
  Use `--no-keep-alive` to skip that.
- Banking and DRM video apps block screen capture, so Claude sees black there.

## Settings

Put these in `~/.config/phone-pilot/settings.env` (one `KEY=value` per line) or the environment.

| Variable | Default | |
|---|---|---|
| `PHONE_PILOT_BLOCKED_APPS` | none | Packages Claude may not see or touch |
| `PHONE_PILOT_MAX_IMAGE_BYTES` | `80000` for the connector | Screenshot size budget (claude.ai caps tool results at ~150k characters) |
| `PHONE_PILOT_MAX_EDGE` | `1568` | Longest side of screenshots, in pixels |
| `PHONE_PILOT_SETTLE` | `0.8` | Seconds to wait after an action before the follow-up screenshot |
| `PHONE_PILOT_NO_AUTO_SCREENSHOT` | off | Don't return a screenshot after each action by default |
| `PHONE_PILOT_ALLOW_SHELL` | off | Add the raw `phone_shell` tool |

## Typing emoji and other languages

Android's built-in typing command only handles plain ASCII. For emoji, accents and non-Latin
scripts, install [ADBKeyBoard](https://github.com/senzhk/ADBKeyBoard/releases) from its GitHub
releases on the phone, then run this in Termux:

```bash
adb shell ime enable com.android.adbkeyboard/.AdbIME
```

phone-pilot switches to it only while typing such text, then switches back to Samsung Keyboard.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Can't reach this phone's Wireless debugging" | Wi-Fi on, Wireless debugging on, then `phone-pilot connect` |
| `phone-pilot pair` can't find the dialog | Keep "Pair device with pairing code" open in split screen; type the port when asked |
| "hasn't authorized Termux yet" | Run `phone-pilot pair` |
| Termux shows `[Process completed (signal 9)]` | Termux was killed: redo step 3, or turn on Developer options › Disable child process restrictions |
| `relay setup`: "can't see any Cloudflare account" | Make the token from the **Edit Cloudflare Workers** template, with your account selected |
| `relay setup`: an error about email or workers.dev | Verify your Cloudflare email, open Workers & Pages in the dashboard once, then run `phone-pilot relay setup` again |
| Claude can't reach the connector | Open a second Termux session (swipe in from the left edge › New session) and run `phone-pilot check`. It tests the server and the public URL and says what's wrong. Also compare `phone-pilot url` with the connector's URL |
| "self-check: failed … HTTP 530" at start | The tunnel was still connecting to Cloudflare (common on mobile data); run `phone-pilot check` a minute later |
| Black screenshots | The screen is off (ask Claude to unlock it) or the app blocks capture |
| Installed from a private repo | `pkg install gh && gh auth login && gh repo clone netcommander85/phone-pilot && pip install --no-deps ./phone-pilot` |

## Using a computer instead

phone-pilot also runs on a Mac, Windows or Linux computer with the phone on USB. Install
[platform-tools](https://developer.android.com/tools/releases/platform-tools) and
[uv](https://docs.astral.sh/uv/), run `uv tool install git+https://github.com/netcommander85/phone-pilot`,
check with `phone-pilot doctor`, then `phone-pilot config` prints the Claude Desktop / Claude
Code setup (a local stdio server, no tunnel).

## How it works

- **Seeing:** `adb exec-out screencap -p` captures the screen. The image is downscaled
  (724×1568 on an S25+) and compressed to fit the connector's limit. Claude works in
  screenshot pixels and phone-pilot converts them to device pixels.
- **Reading:** `uiautomator dump` exports the accessibility tree, condensed into a numbered
  list of controls. Text inside a list row is folded into the row, and unlabeled switches
  borrow their row's label.
- **Acting:** `input tap/swipe/keyevent/text` sends input, with text escaped for the shell and
  for `input`'s `%s` encoding.
- **Connecting:** Termux's adb talks to the phone's own Wireless debugging on 127.0.0.1. The
  port comes from mDNS or a quick localhost scan, and phone-pilot reconnects by itself when
  the port changes.
- **Relay:** `relay_worker.js` is a Cloudflare Worker with a Durable Object. The phone holds a
  WebSocket to it (hibernation API with auto-answered pings, so it costs nothing while idle).
  Claude's requests go down the WebSocket, and answers come back up it. `phone-pilot relay setup`
  deploys it with Cloudflare's REST API, so the phone needs no Node or wrangler.
- **Serving:** a small dependency-free MCP server (JSON-RPC over Streamable HTTP or stdio),
  checked in the tests against the official MCP SDK client. It installs in seconds on a phone.

Code: `adb.py` (device I/O and local connection), `parsing.py` and `ui.py` (pure parsers),
`imaging.py`, `controller.py` (actions and guardrails), `server.py` (tool definitions),
`mcp_lite.py` (protocol), `remote.py` (token and tunnel), `cli.py`.

## Development

```bash
pip install -e ".[dev]" && pytest
```

`tests/fake_adb.py` stands in for a Galaxy S25+, so the whole stack is tested without a phone.
The relay tests run `relay_worker.js` in Cloudflare's real runtime with `wrangler dev`; set
`PHONE_PILOT_WRANGLER` to a wrangler binary to run them.
`tests/test_device.py` runs against a real device or emulator when
`PHONE_PILOT_DEVICE_TESTS=1`.

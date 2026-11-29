# phone-pilot

Let Claude see and control your Android phone the way computer use controls a desktop.
Claude takes screenshots, reads what's on screen, taps, swipes, types, opens apps and reads
your notifications. Built and tuned for the **Samsung Galaxy S25+** (One UI 7/8); it works
with any Android 11+ phone.

phone-pilot is an [MCP](https://modelcontextprotocol.io) server that runs on your computer and
talks to the phone over **ADB** (USB or Wi-Fi). Nothing gets installed on the phone.

```
Claude (Desktop / Code)  ──MCP──▶  phone-pilot (your computer)  ──adb, USB or Wi-Fi──▶  Galaxy S25+
```

## What Claude can do

| Tool | What it does |
|---|---|
| `phone_screenshot` | See the screen. With `elements=true`, the tappable elements are numbered on the image |
| `phone_ui_elements` | List the buttons, fields, switches and rows on screen, with their coordinates (from the accessibility tree) |
| `phone_tap` / `phone_tap_element` | Tap a point, or tap an element by its number or its visible text |
| `phone_long_press`, `phone_swipe`, `phone_scroll` | Touch gestures. Scrolling stays clear of One UI's edge gestures |
| `phone_type_text` | Type into a field, optionally clearing it first and pressing Enter afterwards |
| `phone_press_key` | Back, home, recents, enter, volume, media keys, power… |
| `phone_open_app`, `phone_list_apps` | Open apps by name ("Messages", "Camera", "Spotify") or package |
| `phone_open_url` | Open links and deep links (`https:`, `geo:`, `tel:` opens the dialer without calling) |
| `phone_notifications` | Read notifications as text, or open and close the shade and quick settings |
| `phone_unlock`, `phone_wait`, `phone_info` | Wake the phone, wait for loading, and get device status |
| `phone_devices`, `phone_connect` | Choose between devices, and connect over Wi-Fi |

Each action returns a new screenshot once the screen settles, so Claude can see the result
of every step without an extra round trip.

## Setup

### 1. Prepare the phone (once)

1. **Turn on Developer options:** Settings › About phone › Software information › tap
   **Build number** 7 times.
2. **Turn on USB debugging:** Settings › Developer options › **USB debugging**.
3. **Turn off Auto Blocker** (Samsung). It silently blocks USB debugging commands:
   Settings › Security and privacy › **Auto Blocker** › off.
4. Optional: in Developer options, turn on **Disable adb authorization timeout** so you
   don't have to re-approve the computer every 7 days.

### 2. Prepare the computer (once)

Install Android platform-tools (which provides `adb`) and [uv](https://docs.astral.sh/uv/):

| | |
|---|---|
| macOS | `brew install android-platform-tools uv` |
| Windows | `winget install Google.PlatformTools astral-sh.uv` |
| Linux | `sudo apt install adb` and `curl -LsSf https://astral.sh/uv/install.sh \| sh` |

Then install phone-pilot from this folder:

```bash
uv tool install /path/to/phone-pilot      # or: pipx install /path/to/phone-pilot
```

### 3. Connect and check

Plug the phone in, unlock it, and tap **Allow** on the "Allow USB debugging?" prompt (tick
*Always allow from this computer*). Then run:

```bash
phone-pilot doctor
```

It checks adb, the connection, screenshots and access to on-screen elements, and tells you
what to fix if a step fails.

### 4. Add it to Claude

```bash
phone-pilot config
```

This prints a ready-to-paste block with absolute paths. GUI apps like Claude Desktop don't
see your shell's `PATH`, so the block spells out where phone-pilot and adb are.

- **Claude Desktop:** Settings › Developer › Edit Config, merge the printed `"phone"` entry
  into `mcpServers`, then quit and reopen Claude. The tools appear under the tools menu in
  the chat box.
- **Claude Code:** run the printed `claude mcp add …` command.

Then ask, for example:

> Open Spotify on my phone and play my Discover Weekly.
>
> What notifications did I get in the last hour?
>
> Turn on Wi-Fi calling in my phone's settings.
>
> Find the photo of the receipt I took this morning and tell me the total.

### Wireless (no cable)

The phone and computer must be on the same Wi-Fi network.

1. Settings › Developer options › **Wireless debugging** › on, then tap **Pair device with
   pairing code**.
2. `phone-pilot pair 192.168.1.42:41235 123456` (the IP:port and code shown in that dialog).
3. `phone-pilot connect 192.168.1.42:37199` (the IP:port at the top of the Wireless
   debugging screen; it's a **different port** from the pairing one).

Pairing is a one-time step. After a reboot or a Wi-Fi change, run `phone-pilot connect` with
no address to rediscover the phone, or ask Claude to call `phone_connect`.

## Safety and privacy

Your phone holds your messages, money and accounts, so phone-pilot has these guardrails:

- **Screenshots go to Claude.** Anything on screen while Claude works is sent to the model,
  just as with computer use. Close what you don't want shared.
- **Blocked apps.** Set `PHONE_PILOT_BLOCKED_APPS` to a comma-separated list of packages
  (e.g. your banking apps). phone-pilot won't screenshot, read, tap or type inside them, and
  hides their notifications. Home, back and recents still work, so Claude can leave them.
- **No PINs or passwords.** `phone_unlock` only dismisses a swipe lock. Claude is told never
  to type passwords, PINs or 2FA codes, and to ask you before sending, posting, buying,
  deleting or changing security settings.
- **No raw shell by default.** The `phone_shell` tool only exists if you start the server
  with `--allow-shell` or `PHONE_PILOT_ALLOW_SHELL=1`.
- Apps that block screen capture (most banking and DRM video apps) produce black
  screenshots. That is Android protecting you, not a bug.

To use blocked apps, add an `env` block to the Claude Desktop entry:

```json
"env": {
  "PHONE_PILOT_ADB": "/opt/homebrew/bin/adb",
  "PHONE_PILOT_BLOCKED_APPS": "com.chase.sig.android,com.venmo,com.samsung.android.spay"
}
```

`phone_list_apps` (or `adb shell pm list packages`) shows package names.

## Settings

All settings are environment variables in the MCP config's `env` block.

| Variable | Default | |
|---|---|---|
| `PHONE_PILOT_ADB` | auto-detected | Full path to `adb` |
| `ANDROID_SERIAL` | the only connected device | Which device to control |
| `PHONE_PILOT_BLOCKED_APPS` | none | Packages Claude may not see or touch |
| `PHONE_PILOT_ALLOW_SHELL` | off | Add the raw `phone_shell` tool |
| `PHONE_PILOT_MAX_EDGE` | `1568` | Longest side of screenshots in pixels (smaller uses fewer tokens) |
| `PHONE_PILOT_IMAGE_FORMAT` | `jpeg` | `jpeg` or `png` |
| `PHONE_PILOT_JPEG_QUALITY` | `80` | 30–95 |
| `PHONE_PILOT_SETTLE` | `0.8` | Seconds to wait after an action before the follow-up screenshot |
| `PHONE_PILOT_NO_AUTO_SCREENSHOT` | off | Don't return a screenshot after each action by default |

## Typing emoji and other languages

Android's built-in `input text` command only handles plain ASCII. For emoji, accents,
non-Latin scripts and similar text, install the free
[ADBKeyBoard](https://github.com/senzhk/ADBKeyBoard) once:

```bash
adb install ADBKeyboard.apk        # from the project's GitHub releases
adb shell ime enable com.android.adbkeyboard/.AdbIME
```

You don't need to make it your keyboard. phone-pilot switches to it only while typing such
text, then switches back to Samsung Keyboard.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `unauthorized` | Unlock the phone and accept the USB debugging prompt. If no prompt appears: Developer options › Revoke USB debugging authorizations, then replug |
| No device found over USB | Turn Auto Blocker off; try another cable or port (charge-only cables don't carry data); set USB mode to File transfer in the notification shade |
| Black screenshots | The screen is off (ask Claude to unlock it) or the app blocks capture |
| "Couldn't read the on-screen elements" | The screen was animating; Claude retries, and screenshots plus coordinates still work |
| Tools missing in Claude Desktop | Run `phone-pilot config` again and use the absolute paths it prints; check Settings › Developer for server errors |
| Wireless connection dropped | Wireless debugging turns off when Wi-Fi changes; turn it on again and run `phone-pilot connect` |

## How it works

- **Seeing:** `adb exec-out screencap -p` captures the screen. The image is downscaled to fit
  Claude's vision sweet spot (≤1568 px and about 1.15 MP; 724×1568 on an S25+). Claude works
  in those screenshot pixels and phone-pilot converts them to device pixels.
- **Reading:** `uiautomator dump` exports the accessibility tree, which is condensed into a
  numbered list of controls. Text inside a list row is folded into the row, and unlabeled
  switches borrow their row's label. Tapping by element hits the exact centre of the control.
- **Acting:** `input tap/swipe/keyevent/text` sends input. Text is escaped for the device
  shell and for `input`'s own `%s` encoding, and newlines become Enter presses.
- **Apps:** launcher activities come from the package manager, and an alias table maps One UI
  names ("Messages", "My Files", "Samsung Notes"…) to their packages.

Code layout: `adb.py` (device I/O), `parsing.py` and `ui.py` (pure parsers), `imaging.py`
(scaling and annotation), `controller.py` (actions and guardrails), `server.py` (MCP tools),
`cli.py`.

## Development

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/pytest
```

The tests use `tests/fake_adb.py`, a stand-in `adb` that behaves like a Galaxy S25+ (screenshots,
UI dumps, dumpsys, input, IME switching, the lock screen). The full stack, MCP stdio
included, is tested without a phone.

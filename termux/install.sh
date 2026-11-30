#!/data/data/com.termux/files/usr/bin/bash
# phone-pilot installer for Termux. In Termux, run:
#   curl -fsSL https://raw.githubusercontent.com/netcommander85/phone-pilot/main/termux/install.sh | bash
set -euo pipefail

REPO="${PHONE_PILOT_REPO:-netcommander85/phone-pilot}"
REF="${PHONE_PILOT_REF:-main}"

if [[ "${PREFIX:-}" != *com.termux* ]]; then
  echo "This installer is for Termux on Android. On a computer, see the README." >&2
  exit 1
fi

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

# Old Google Play builds of Termux point at package servers that shut down in 2021
# (bintray, "termux-packages-24"), so nothing current can be installed with them.
if grep -rqs -e 'bintray' -e 'termux-packages-24' "$PREFIX/etc/apt/sources.list" "$PREFIX/etc/apt/sources.list.d"; then
  cat >&2 <<'OLD'

This Termux is an old, discontinued build (its package servers shut down in 2021), so it
can't install anything current. Replace it:

  1. Uninstall Termux (and any Termux:API / Termux:Boot add-ons) from Settings > Apps.
  2. Install the current build from GitHub: open
       https://github.com/termux/termux-app/releases/latest
     and download the file ending in  arm64-v8a.apk  (scroll to "Assets"), then open it.
  3. Open the new Termux, wait for "Installing bootstrap packages" to finish, and run
     this installer again.
OLD
  exit 1
fi

say "Updating Termux packages (the first time can take a few minutes)"
export DEBIAN_FRONTEND=noninteractive
pkg update -y
pkg upgrade -y -o Dpkg::Options::=--force-confnew

say "Installing Python, Pillow, adb and cloudflared"
pkg install -y python python-pillow android-tools cloudflared

say "Installing phone-pilot from github.com/$REPO ($REF)"
SRC="https://github.com/$REPO/archive/refs/heads/$REF.zip"
# --no-deps: Pillow comes from Termux's package above (building it with pip fails on phones).
pip install --no-deps --upgrade --force-reinstall "$SRC" \
  || pip install --no-deps --upgrade --force-reinstall --break-system-packages "$SRC"

python -c "import PIL, phone_pilot; print('phone-pilot', phone_pilot.__version__, '/ Pillow', PIL.__version__)"

cat <<'NEXT'

Installed. Next steps (details in the README):

 1. Settings > Developer options > Wireless debugging: turn it ON (Wi-Fi must be connected).
 2. One time only: open "Pair device with pairing code" in split screen with Termux, then run
        phone-pilot pair
 3. Start it and copy the URL it prints:
        phone-pilot start
 4. In Claude (claude.ai > Settings > Connectors > Add custom connector), paste the URL.
NEXT

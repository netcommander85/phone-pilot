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

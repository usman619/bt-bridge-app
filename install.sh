#!/usr/bin/env bash
# BT Bridge installer for Ubuntu / Debian (per-user, no system changes except apt packages)
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
APP="$HOME/.local/share/bt-bridge"

echo "==> System packages"
sudo apt-get install -y python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 libnotify-bin

echo "==> Background service (copies bridge.py, installs + starts the systemd user service)"
[ -f "$HOME/.config/bt-bridge/config.json" ] || { echo "No config yet. Run first:  python3 $ROOT/bridge.py setup"; exit 1; }
/usr/bin/python3 "$ROOT/bridge.py" install

echo "==> App"
install -Dm644 "$ROOT/bridge_app.py" "$APP/bridge_app.py"
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications"
install -m755 "$ROOT/bt-bridge-launcher.sh" "$HOME/.local/bin/bt-bridge"
install -m644 "$ROOT/io.github.btbridge.desktop" "$HOME/.local/share/applications/io.github.btbridge.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

echo "Done. Run:  bt-bridge   (or open 'BT Bridge' from the app menu). Tick 'Start at login' in the app if you want the tray icon at boot."

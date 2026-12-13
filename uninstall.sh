#!/usr/bin/env bash
set -euo pipefail
systemctl --user disable --now bt-bridge.service bt-bridge-mpris.service 2>/dev/null || true
pkill -f bridge_app.py 2>/dev/null || true
rm -rf "$HOME/.local/share/bt-bridge" "$HOME/.config/pipewire/pipewire.conf.d/51-bt-bridge.conf" "$HOME/.config/pipewire/pipewire-pulse.conf.d/51-bt-bridge.conf" "$HOME/.local/bin/bt-bridge" \
  "$HOME/.config/systemd/user/bt-bridge.service" "$HOME/.config/systemd/user/bt-bridge-mpris.service" \
  "$HOME/.local/share/applications/io.github.btbridge.desktop" \
  "$HOME/.config/autostart/io.github.btbridge.desktop"
systemctl --user daemon-reload
echo "Removed. Your pairing choices are kept in ~/.config/bt-bridge (delete it to wipe them)."

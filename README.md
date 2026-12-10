# BT Bridge

Listen to your **phone and laptop together on one pair of Bluetooth headphones** (Linux, PipeWire).

Phone → laptop (laptop acts as a Bluetooth speaker) → headphones, mixed with the laptop's own sound.
A background service keeps the links alive; a small tray app shows the state.

![app_look](images/app_look.png)

## Install

```bash
python3 bridge.py setup        # once: pick headphones, pair phone
./scripts/install.sh           # service + tray app + app-menu entry
bt-bridge
```

Tray icon: bright = phone + laptop reach the headphones, orange dot = needs attention
(e.g. phone linked but not streaming), dim = headphones not connected.

## Commands

| | |
|---|---|
| `python3 bridge.py status` | what is connected / routed |
| `python3 bridge.py pair-phone` | re-pair only the phone |
| `bt-bridge --background` | start in the tray without a window |
| `journalctl --user -u bt-bridge -f` | service log |

## Notes

- The phone starts the audio connection; if it reconnects without sound, start playback or tap the laptop in the phone's Bluetooth list.
- Phone audio takes two Bluetooth hops: fine for music, slightly late for video.
- If audio drops out, disable USB autosuspend: `options btusb enable_autosuspend=N` in `/etc/modprobe.d/`.
- Remove everything: `./scripts/uninstall.sh`

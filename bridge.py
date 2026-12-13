#!/usr/bin/env python3
"""
bt-bridge: laptop = hub.  Phone --(A2DP)--> Laptop --(A2DP)--> Headphones.

Laptop audio and phone audio are mixed by PipeWire/PulseAudio and both come
out of the headphones. A watchdog keeps every link and the audio route alive.

Commands:
  python3 bridge.py setup     pick/pair headphones + phone (run once)
  python3 bridge.py pair-phone  re-pair only the phone (keeps the headphones)
  python3 bridge.py install   install as a background service that starts at login
  python3 bridge.py run       run the bridge in the foreground
  python3 bridge.py status    show what is connected / routed
"""
import json, re, shutil, subprocess, sys, threading, time
from pathlib import Path

CFG = Path.home() / ".config/bt-bridge/config.json"
LATENCY_MS = 100      # higher = smoother, lower = less lag. 80-200 is sane.
POLL_SECONDS = 4
PHONE_RECONNECT = True  # laptop also asks the phone to (re)attach audio, with backoff
TAG = "btbridge"


# ---------- helpers ----------
def sh(*cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""

def btctl(*a, timeout=15): return sh("bluetoothctl", *a, timeout=timeout)
def pactl(*a): return sh("pactl", *a)

def log(msg): print(time.strftime("%H:%M:%S"), msg, flush=True)

def parse_devices(out):
    return [(m.group(1), m.group(2).strip())
            for m in re.finditer(r"^Device ([0-9A-F:]{17}) (.*)$", out, re.M)]

def paired():
    return parse_devices(btctl("devices", "Paired")) or parse_devices(btctl("paired-devices"))

def connected(mac): return "Connected: yes" in btctl("info", mac)

def find_node(kind, mac):
    """kind = 'sinks' | 'sources'. Returns the PipeWire/Pulse node name for a BT device."""
    keys = (mac.replace(":", "_").upper(), mac.upper())
    for line in pactl("list", "short", kind).splitlines():
        f = line.split("\t")
        if len(f) > 1 and not f[1].endswith(".monitor") and any(k in f[1].upper() for k in keys):
            return f[1]
    return None

def load_cfg():
    if not CFG.exists():
        sys.exit("No config yet. Run:  python3 bridge.py setup")
    return json.loads(CFG.read_text())


# ---------- setup ----------
def pick(devs, label, allow_new=False):
    for i, (m, n) in enumerate(devs, 1):
        print(f"  {i}. {n}  [{m}]")
    if allow_new:
        print("  0. Pair a NEW phone")
    while True:
        try:
            i = int(input(f"{label}: "))
            if allow_new and i == 0:
                return None
            return devs[i - 1][0]
        except (ValueError, IndexError):
            print("  not a valid choice")

def pair_new_phone(exclude):
    before = {m for m, _ in paired()}
    p = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, text=True)
    for c in ("power on", "agent NoInputNoOutput", "default-agent", "pairable on",
              "discoverable-timeout 0", "discoverable on"):
        p.stdin.write(c + "\n")
    p.stdin.flush()
    print("\nOn your phone: Settings > Bluetooth > tap this laptop's name to pair (waiting up to 2 min)...")
    deadline = time.time() + 120
    try:
        while time.time() < deadline:
            new = [(m, n) for m, n in paired() if m not in before and m != exclude]
            if new:
                return new[0][0]
            time.sleep(2)
    finally:
        p.stdin.write("quit\n"); p.stdin.flush()
    sys.exit("Timed out waiting for the phone to pair.")

def setup():
    input("Put your HEADPHONES in pairing mode, then press Enter...")
    print("Scanning 12 s...")
    sh("bluetoothctl", "--timeout", "12", "scan", "on", timeout=25)
    devs = parse_devices(btctl("devices"))
    if not devs:
        sys.exit("No devices found. Is Bluetooth on?")
    hp = pick(devs, "Which one are your headphones? (number)")
    for c in ("pair", "trust", "connect"):
        btctl(c, hp, timeout=40)

    print("\nNow the PHONE.")
    others = [(m, n) for m, n in paired() if m != hp]
    ph = pick(others, "Choose your phone (number)", allow_new=True) if others else None
    if ph is None:
        ph = pair_new_phone(hp)
    btctl("trust", ph)

    CFG.parent.mkdir(parents=True, exist_ok=True)
    CFG.write_text(json.dumps({"headphones": hp, "phone": ph}, indent=2))
    print(f"\nSaved {CFG}\nNext: python3 bridge.py install")


def pair_phone():
    cfg = load_cfg()
    old = cfg["phone"]
    btctl("remove", old)                      # drop the stale pairing on the laptop side
    ph = pair_new_phone(cfg["headphones"])
    btctl("trust", ph)
    cfg["phone"] = ph
    CFG.write_text(json.dumps(cfg, indent=2))
    print(f"Phone paired and saved: {ph}")


# ---------- runtime ----------
def ensure_loopback(src, sink):
    mods = [l.split("\t") for l in pactl("list", "short", "modules").splitlines()]
    mine = [m for m in mods if len(m) > 2 and m[1] == "module-loopback" and TAG in m[2]]
    for m in mine:
        if src in m[2] and sink in m[2]:
            return False
    for m in mine:
        pactl("unload-module", m[0])
    pactl("load-module", "module-loopback", f"source={src}", f"sink={sink}",
          f"latency_msec={LATENCY_MS}", "source_dont_move=true", "sink_dont_move=true",
          f"sink_input_properties=media.name={TAG}")
    return True

_warned = set()

def card_info(mac, role):
    """-> (card name or None, active profile, usable A2DP-ish profiles for `role`)"""
    card = "bluez_card." + mac.replace(":", "_")
    extra = "|audio-gateway" if role == "source" else ""
    for blk in pactl("list", "cards").split("Card #"):
        if "Name: " + card in blk:
            active = re.search(r"Active Profile: (\S+)", blk)
            avail = re.findall(rf"^\s+(a2dp[-_]{role}\S*?{extra}):", blk, re.M)
            return card, (active.group(1) if active else None), avail
    return None, None, []

def force_a2dp(mac, role="sink"):
    """Make sure the card is in a high-quality audio profile. role: 'sink' (headphones) / 'source' (phone)."""
    card, active, avail = card_info(mac, role)
    if not card:
        return False
    if (active or "").startswith("a2dp") or (role == "source" and active == "audio-gateway"):
        return False
    if not avail:
        if (card, active) not in _warned:
            _warned.add((card, active))
            log(f"{card}: no A2DP {role} profile available (active: {active})")
        return False
    pactl("set-card-profile", card, avail[0])
    log(f"{card}: {active} -> {avail[0]}")
    return True

def run():
    cfg = load_cfg()
    hp, ph = cfg["headphones"], cfg["phone"]
    btctl("power", "on")
    state = {}
    fails = {hp: 0, ph: 0}
    next_try = {hp: 0, ph: 0}
    up_since = {hp: 0, ph: 0}
    # the phone gets a grace period to reconnect on its own before we interfere
    grace = {hp: 0, ph: 15}
    no_card_since, audio_fails, audio_next = 0, 0, 0

    while True:
        # 1) keep both Bluetooth links alive (backoff only resets after a STABLE 30 s link)
        for mac, name in ((hp, "headphones"), (ph, "phone")):
            up = connected(mac)
            if up != state.get(name):
                log(f"{name}: {'connected' if up else 'DISCONNECTED'}")
                state[name] = up
                if not up:
                    next_try[mac] = time.time() + grace[mac]
            if up:
                up_since[mac] = up_since[mac] or time.time()
                if time.time() - up_since[mac] > 30:
                    fails[mac] = 0
            else:
                up_since[mac] = 0
                if time.time() >= next_try[mac] and (mac == hp or PHONE_RECONNECT):
                    btctl("connect", mac, timeout=25)
                    fails[mac] += 1
                    next_try[mac] = time.time() + min(60, 5 * 2 ** fails[mac])

        # 1b) phone linked but audio profile missing -> ask the phone to attach audio (backoff, max 2 min)
        if PHONE_RECONNECT and state.get("phone"):
            if card_info(ph, "source")[0]:
                no_card_since, audio_fails = 0, 0
            else:
                no_card_since = no_card_since or time.time()
                if time.time() - no_card_since > 20 and time.time() >= audio_next:
                    log("phone linked but no audio profile -> asking phone to connect audio")
                    btctl("connect", ph, timeout=25)
                    audio_fails += 1
                    audio_next = time.time() + min(120, 15 * 2 ** audio_fails)

        # 2) keep headphones in A2DP, then keep the route: phone source -> headphone sink
        if state.get("phone") and force_a2dp(ph, "source"):
            time.sleep(1.5)
        if state.get("headphones"):
            if force_a2dp(hp, "sink"):
                time.sleep(1.5)
            sink = find_node("sinks", hp)
            if sink:
                pactl("set-default-sink", sink)      # laptop sound -> headphones too
                src = find_node("sources", ph)
                if src and ensure_loopback(src, sink):
                    log(f"route: {src} -> {sink}")
        time.sleep(POLL_SECONDS)


def status():
    cfg = load_cfg()
    hp, ph = cfg["headphones"], cfg["phone"]
    sink, src = find_node("sinks", hp), find_node("sources", ph)
    card, prof, _ = card_info(ph, "source")
    default = pactl("get-default-sink").strip()
    loop = any(TAG in l for l in pactl("list", "short", "modules").splitlines())
    print(f"headphones  link={connected(hp)}  sink: {sink or 'NONE'}")
    print(f"phone       link={connected(ph)}  card: {card or 'NONE'}  profile={prof}")
    print(f"default output is headphones: {bool(sink) and default == sink}")
    if src and loop:
        print("OK: phone audio -> loopback -> headphones")
    elif card and prof not in (None, "off") and sink and default == sink:
        print("OK: PipeWire plays the phone's audio on the default output (the headphones)")
    elif not card:
        print("-> phone link is up but its audio is not attached: on the phone, tap the laptop in the Bluetooth list (Media audio).")
    elif not sink:
        print("-> headphones are not in A2DP mode.")
    else:
        print("-> phone audio profile is off or the default output is not the headphones.")


# ---------- phone media controls (MPRIS) ----------
# The phone never reports play/pause changes over AVRCP, so BlueZ's own status (and
# mpris-proxy, which relies on it) is stale and the desktop's play/pause button gets
# stuck. This derives the state from the audio stream and tracks button presses.
MPRIS_XML = """<node>
 <interface name="org.mpris.MediaPlayer2">
  <method name="Raise"/><method name="Quit"/>
  <property name="CanQuit" type="b" access="read"/>
  <property name="CanRaise" type="b" access="read"/>
  <property name="HasTrackList" type="b" access="read"/>
  <property name="Identity" type="s" access="read"/>
  <property name="SupportedUriSchemes" type="as" access="read"/>
  <property name="SupportedMimeTypes" type="as" access="read"/>
 </interface>
 <interface name="org.mpris.MediaPlayer2.Player">
  <method name="Next"/><method name="Previous"/><method name="Pause"/>
  <method name="PlayPause"/><method name="Stop"/><method name="Play"/>
  <method name="Seek"><arg type="x" direction="in"/></method>
  <method name="SetPosition"><arg type="o" direction="in"/><arg type="x" direction="in"/></method>
  <method name="OpenUri"><arg type="s" direction="in"/></method>
  <property name="PlaybackStatus" type="s" access="read"/>
  <property name="Metadata" type="a{sv}" access="read"/>
  <property name="Position" type="x" access="read"/>
  <property name="Rate" type="d" access="read"/>
  <property name="MinimumRate" type="d" access="read"/>
  <property name="MaximumRate" type="d" access="read"/>
  <property name="Volume" type="d" access="read"/>
  <property name="CanGoNext" type="b" access="read"/>
  <property name="CanGoPrevious" type="b" access="read"/>
  <property name="CanPlay" type="b" access="read"/>
  <property name="CanPause" type="b" access="read"/>
  <property name="CanSeek" type="b" access="read"/>
  <property name="CanControl" type="b" access="read"/>
 </interface>
</node>"""

def mpris():
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    V = GLib.Variant
    sysbus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
    sess = Gio.bus_get_sync(Gio.BusType.SESSION)
    ifaces = Gio.DBusNodeInfo.new_for_xml(MPRIS_XML).interfaces
    PLAYER = "org.mpris.MediaPlayer2.Player"
    st = {"player": None, "state": "Stopped", "meta": {}, "own": None, "force": None, "last": None, "stale": None, "pos": 0, "refreshing": 0, "last_refresh": 0}

    def bluez(path, iface, method, args=None, rtype=None):
        return sysbus.call_sync("org.bluez", path, iface, method, args, rtype,
                                Gio.DBusCallFlags.NONE, 3000, None)

    def scan():
        objs = bluez("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects",
                     None, GLib.VariantType("(a{oa{sa{sv}}})")).unpack()[0]
        player = next((p for p, i in objs.items() if "org.bluez.MediaPlayer1" in i), None)
        if not player:
            return None, "Stopped", {}, 0
        dev = player.rsplit("/player", 1)[0]
        tstate = "idle"
        for p, i in objs.items():
            t = i.get("org.bluez.MediaTransport1")
            if t and p.startswith(dev + "/") and t.get("State") in ("active", "pending"):
                tstate = "active"
        mp = objs[player]["org.bluez.MediaPlayer1"]
        return player, ("Playing" if tstate == "active" else "Paused"), mp.get("Track", {}), int(mp.get("Position", 0))

    def metadata(track):
        if st["stale"] is not None and track == st["stale"]:   # phone changed track but BlueZ was not told
            return {"mpris:trackid": V("o", "/org/bluez/track"), "xesam:title": V("s", "Phone audio"),
                    "xesam:artist": V("as", ["Track info unavailable after skip"])}
        m = {"mpris:trackid": V.new_object_path("/org/bluez/track") if hasattr(V, "new_object_path")
             else V("o", "/org/bluez/track")}
        for k, mk, ty in (("Title", "xesam:title", "s"), ("Album", "xesam:album", "s")):
            if track.get(k): m[mk] = V(ty, track[k])
        if track.get("Artist"): m["xesam:artist"] = V("as", [track["Artist"]])
        if track.get("Duration"): m["mpris:length"] = V("x", int(track["Duration"]) * 1000)
        return m

    def props(iface):
        if iface == "org.mpris.MediaPlayer2":
            return {"CanQuit": V("b", False), "CanRaise": V("b", False), "HasTrackList": V("b", False),
                    "Identity": V("s", "Phone (Bluetooth)"), "SupportedUriSchemes": V("as", []),
                    "SupportedMimeTypes": V("as", [])}
        return {"PlaybackStatus": V("s", st["state"]), "Metadata": V("a{sv}", metadata(st["meta"])),
                "Position": V("x", 0), "Rate": V("d", 1.0), "MinimumRate": V("d", 1.0),
                "MaximumRate": V("d", 1.0), "Volume": V("d", 1.0), "CanGoNext": V("b", True),
                "CanGoPrevious": V("b", True), "CanPlay": V("b", True), "CanPause": V("b", True),
                "CanSeek": V("b", False), "CanControl": V("b", True)}

    AVRCP = "0000110e-0000-1000-8000-00805f9b34fb"

    def refresh_track():
        # the phone never announces track changes; re-establishing AVRCP makes BlueZ re-read them
        if not st["player"] or time.time() - st["last_refresh"] < 4: return
        st["last_refresh"] = time.time(); st["refreshing"] = time.time() + 8
        dev = st["player"].rsplit("/player", 1)[0]
        def reconnect():
            try:
                bluez(dev, "org.bluez.Device1", "DisconnectProfile", V("(s)", (AVRCP,)))
                time.sleep(1)
                bluez(dev, "org.bluez.Device1", "ConnectProfile", V("(s)", (AVRCP,)))
            except GLib.Error as e:
                log(f"avrcp refresh: {e.message}")
            return False
        threading.Thread(target=reconnect, daemon=True).start()

    def command(name):
        if not st["player"]: return
        if name == "PlayPause": name = "Pause" if st["state"] == "Playing" else "Play"
        try:
            bluez(st["player"], "org.bluez.MediaPlayer1", name)
        except GLib.Error as e:
            log(f"mpris {name}: {e.message}")
            return
        if name in ("Next", "Previous"):
            st["stale"] = dict(st["meta"])
            publish()
            GLib.timeout_add(1500, lambda: (refresh_track(), False)[1])
        if name in ("Play", "Pause"):   # the phone confirms late; show the change right away
            st["force"] = ("Playing" if name == "Play" else "Paused", time.time() + 8)
            st["state"] = st["force"][0]
            publish()

    def on_call(conn, sender, path, iface, method, params, inv):
        if iface == PLAYER and method in ("Next", "Previous", "Pause", "PlayPause", "Stop", "Play"):
            command("Pause" if method == "Stop" else method)
        inv.return_value(None)

    def on_get(conn, sender, path, iface, prop):
        return props(iface).get(prop)

    for ii in ifaces:
        sess.register_object("/org/mpris/MediaPlayer2", ii, on_call, on_get, None)

    def publish():
        cur = (st["state"], st["stale"] is not None, tuple(sorted(st["meta"].items())) if st["meta"] else ())
        if cur == st["last"]: return
        st["last"] = cur
        ch = {k: v for k, v in props(PLAYER).items() if k in ("PlaybackStatus", "Metadata")}
        sess.emit_signal(None, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties",
                         "PropertiesChanged", V("(sa{sv}as)", (PLAYER, ch, [])))

    def tick():
        try:
            player, state, track, pos = scan()
        except GLib.Error:
            player, state, track, pos = None, "Stopped", {}, 0
        if player and pos + 3000 < st["pos"] and st["stale"] is None:   # position jumped back: new track
            st["stale"] = dict(track)
            refresh_track()
        st["pos"] = pos
        if st["stale"] is not None and track != st["stale"]:
            st["stale"] = None
        if not player and time.time() < st["refreshing"]:
            return True
        f = st["force"]
        if f and time.time() < f[1] and player:
            state = f[0]
        elif f:
            st["force"] = None
        st.update(player=player, state=state, meta=track)
        if player and not st["own"]:
            st["own"] = Gio.bus_own_name_on_connection(
                sess, "org.mpris.MediaPlayer2.btbridge_phone", Gio.BusNameOwnerFlags.NONE, None, None)
            log("phone media player available")
        elif not player and st["own"]:
            Gio.bus_unown_name(st["own"]); st["own"] = None
            log("phone media player gone")
        publish()
        return True

    tick()
    GLib.timeout_add(1000, tick)
    GLib.MainLoop().run()


# ---------- install as service ----------
UNIT = """[Unit]
Description=Bluetooth audio bridge
After=bluetooth.target pipewire-pulse.service pulseaudio.service

[Service]
ExecStart=/usr/bin/python3 %h/.local/share/bt-bridge/bridge.py run
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""

MPRIS_UNIT = """[Unit]
Description=Phone media controls (play/pause/next) for the desktop
After=bluetooth.target

[Service]
ExecStart=/usr/bin/python3 %h/.local/share/bt-bridge/bridge.py mpris
Restart=on-failure

[Install]
WantedBy=default.target
"""

WP_CONF = """# Keep headphones in high-quality A2DP; never auto-switch to call/mic mode.
wireplumber.settings = {
  bluetooth.autoswitch-to-headset-profile = false
}
monitor.bluez.properties = {
  bluez5.enable-sbc-xq = true
}
"""

PW_CONF = """# Bigger audio buffers: phone -> laptop -> headphones runs on two unsynchronised Bluetooth
# clocks, and tiny buffers make it crackle.
context.properties = {
  default.clock.min-quantum = 1024
  default.clock.quantum = 2048
  default.clock.max-quantum = 4096
}
"""

PULSE_CONF = """# TTS / audiobook apps ask for tiny buffers (a few ms), which drags the whole graph, and
# the Bluetooth link with it, down to that size and makes it crackle. Clamp them.
pulse.properties = {
  pulse.min.req = 1024/48000
  pulse.default.req = 2048/48000
  pulse.min.frag = 1024/48000
  pulse.default.frag = 2048/48000
  pulse.min.quantum = 1024/48000
}
stream.properties = {
  node.latency = 2048/48000
}
"""

def wp_supports_conf():
    m = re.search(r"libwireplumber (\d+)\.(\d+)", sh("wireplumber", "--version"))
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (0, 5)

def install():
    home = Path.home()
    dst = home / ".local/share/bt-bridge/bridge.py"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(__file__, dst)
    wp = home / ".config/wireplumber/wireplumber.conf.d/51-bt-bridge.conf"
    if wp_supports_conf():
        wp.parent.mkdir(parents=True, exist_ok=True)
        wp.write_text(WP_CONF)
        sh("systemctl", "--user", "restart", "wireplumber")
    else:
        wp.unlink(missing_ok=True)
        print("WirePlumber < 0.5: skipping its config (the bridge switches headphones to A2DP itself).")
    pw = home / ".config/pipewire/pipewire.conf.d/51-bt-bridge.conf"
    pw.parent.mkdir(parents=True, exist_ok=True)
    pp = home / ".config/pipewire/pipewire-pulse.conf.d/51-bt-bridge.conf"
    pp.parent.mkdir(parents=True, exist_ok=True)
    changed = not pw.exists() or pw.read_text() != PW_CONF or not pp.exists() or pp.read_text() != PULSE_CONF
    pw.write_text(PW_CONF)
    pp.write_text(PULSE_CONF)
    if changed:
        sh("systemctl", "--user", "restart", "pipewire", "pipewire-pulse", "wireplumber")
    unit = home / ".config/systemd/user/bt-bridge.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(UNIT)
    (unit.parent / "bt-bridge-mpris.service").write_text(MPRIS_UNIT)
    sh("systemctl", "--user", "daemon-reload")
    sh("systemctl", "--user", "enable", "bt-bridge-mpris.service")
    sh("systemctl", "--user", "restart", "bt-bridge-mpris.service")
    sh("systemctl", "--user", "enable", "--now", "bt-bridge.service")
    print("Installed. Logs:  journalctl --user -u bt-bridge -f")


if __name__ == "__main__":
    cmds = {"setup": setup, "pair-phone": pair_phone, "run": run, "install": install, "mpris": mpris, "status": status}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]]()

#!/usr/bin/python3
"""BT Bridge: tray icon + small status window for the bridge service.

Run:  bt-bridge [--background]      (installed by scripts/install.sh)
Needs the system Python with python3-gi (apt), same as NumpadBind.
"""
import importlib, subprocess, sys, threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

AppIndicator = None   # tray support is optional
for _ns in ("AyatanaAppIndicator3", "AppIndicator3"):
    try:
        gi.require_version(_ns, "0.1")
        AppIndicator = importlib.import_module("gi.repository." + _ns)
        break
    except (ValueError, ImportError):
        pass

import bridge as b  # noqa: E402  (the daemon / CLI module sitting next to this file)

APP_ID = "io.github.btbridge"
DATA_DIR = Path.home() / ".local/share/bt-bridge"
LAUNCHER = Path.home() / ".local/bin/bt-bridge"
AUTOSTART = Path.home() / ".config/autostart/io.github.btbridge.desktop"
POLL_SECONDS = 3
GREEN, AMBER, RED, GREY = "#2e9d4f", "#d19a1a", "#d13b3b", "#888888"

AUTOSTART_ENTRY = """[Desktop Entry]
Type=Application
Name=BT Bridge
Comment=Headphones + laptop + phone bridge
Exec={exec} --background
Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
X-GNOME-Autostart-Delay=5
"""


# ---------- system helpers ----------
def systemctl(*args):
    try:
        return subprocess.run(["systemctl", "--user", *args, "bt-bridge.service"],
                              capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception:
        return ""


def autostart_enabled():
    return AUTOSTART.is_file()


def set_autostart(on):
    if on:
        AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
        cmd = str(LAUNCHER) if LAUNCHER.is_file() else f"{sys.executable} {Path(__file__).resolve()}"
        AUTOSTART.write_text(AUTOSTART_ENTRY.format(exec=cmd), encoding="utf-8")
    else:
        AUTOSTART.unlink(missing_ok=True)


def write_icons():
    """Tray icons: bright = all good, orange dot = needs attention, dim = off."""
    d = DATA_DIR / "icons"
    d.mkdir(parents=True, exist_ok=True)

    def svg(opacity=1, dot=None):
        extra = f'<circle cx="17.5" cy="4.5" r="3" fill="{dot}"/>' if dot else ""
        return ('<svg xmlns="http://www.w3.org/2000/svg" width="22" height="22" viewBox="0 0 22 22" '
                f'opacity="{opacity}"><path d="M4 14v-3a7 7 0 0 1 14 0v3" fill="none" stroke="#fff" stroke-width="2"/>'
                '<rect x="2.5" y="12" width="4.5" height="7.5" rx="1.6" fill="#fff"/>'
                '<rect x="15" y="12" width="4.5" height="7.5" rx="1.6" fill="#fff"/>' + extra + '</svg>')
    for name, s in (("ok", svg()), ("warn", svg(1, "#ff9f43")), ("off", svg(0.4))):
        (d / f"btbridge-{name}.svg").write_text(s)
    return str(d)


def device(mac):
    import re
    info = b.btctl("info", mac)
    name = re.search(r"Name: (.*)", info)
    return ("Connected: yes" in info), (name.group(1) if name else mac)


def snapshot():
    try:
        cfg = b.load_cfg()
    except SystemExit:
        return {"error": "No config yet. Run:  python3 bridge.py setup"}
    hp, ph = cfg["headphones"], cfg["phone"]
    hp_up, hp_name = device(hp)
    ph_up, ph_name = device(ph)
    sink = b.find_node("sinks", hp)
    card, prof, _ = b.card_info(ph, "source")
    default = b.pactl("get-default-sink").strip()
    return {
        "hp_up": hp_up, "hp_name": hp_name, "hp_sink": bool(sink),
        "ph_up": ph_up, "ph_name": ph_name, "ph_audio": bool(card) and prof not in (None, "off"),
        "routed": bool(sink) and default == sink,
        "service": systemctl("is-active") == "active",
    }


# ---------- the app ----------
class App(Gtk.Application):
    def __init__(self, background):
        super().__init__(application_id=APP_ID)
        self.background, self.first_activate = background, True
        self.busy, self._sync, self.ind, self.win = False, False, None, None

    # lifecycle
    def do_startup(self):
        Gtk.Application.do_startup(self)
        Gtk.Window.set_default_icon_name("audio-headphones")
        self.build_window()
        self.build_tray()
        self.hold()                      # keep running in the tray when the window is closed
        GLib.timeout_add_seconds(POLL_SECONDS, self.poll)
        self.poll()

    def do_activate(self):
        if self.background and self.first_activate:     # started at login: tray only
            self.first_activate = False
            return
        self.first_activate = False
        self.show_window()

    def show_window(self):
        self.win.show_all()
        self.win.present()

    def on_delete(self, *_):
        if self.ind:                     # hide to tray
            self.win.hide()
            return True
        self.quit()                      # no tray -> closing the window quits
        return False

    # window
    def build_window(self):
        w = self.win = Gtk.ApplicationWindow(application=self, title="BT Bridge")
        w.set_resizable(False)
        w.set_border_width(16)
        w.connect("delete-event", self.on_delete)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        title = Gtk.Label(xalign=0)
        title.set_markup("<b><big>Bluetooth Bridge</big></b>")
        box.pack_start(title, False, False, 0)

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        self.rows = {}
        for i, key in enumerate(("Headphones", "Phone", "Audio", "Service")):
            dot, txt = Gtk.Label(), Gtk.Label(xalign=0)
            txt.set_line_wrap(True)
            txt.set_width_chars(44)
            txt.set_max_width_chars(44)
            grid.attach(dot, 0, i, 1, 1)
            grid.attach(txt, 1, i, 1, 1)
            self.rows[key] = (dot, txt)
            self.set_row(key, GREY, "…")
        box.pack_start(grid, False, False, 0)

        bar = Gtk.Box(spacing=8)
        self.btn_service = Gtk.Button(label="Start service")
        self.btn_service.connect("clicked", lambda *_: self.toggle_service())
        self.btn_pair = Gtk.Button(label="Re-pair phone")
        self.btn_pair.connect("clicked", lambda *_: self.repair())
        bar.pack_start(self.btn_service, False, False, 0)
        bar.pack_start(self.btn_pair, False, False, 0)
        box.pack_start(bar, False, False, 0)

        self.chk_auto = Gtk.CheckButton(label="Start at login")
        self.chk_auto.set_active(autostart_enabled())
        self.chk_auto.connect("toggled", lambda c: self.on_autostart(c.get_active()))
        box.pack_start(self.chk_auto, False, False, 0)

        w.add(box)

    def set_row(self, key, color, text):
        dot, txt = self.rows[key]
        dot.set_markup(f'<span foreground="{color}" size="x-large">●</span>')
        txt.set_text(text)

    # tray
    def build_tray(self):
        if not AppIndicator:
            print("AppIndicator missing - install gir1.2-ayatanaappindicator3-0.1")
            return
        menu = Gtk.Menu()
        self.mi_status = Gtk.MenuItem(label="Starting…", sensitive=False)
        menu.append(self.mi_status)
        menu.append(Gtk.SeparatorMenuItem())
        self.mi_service = Gtk.CheckMenuItem(label="Bridge service running")
        self.mi_service.connect("toggled", lambda m: not self._sync and self.set_service(m.get_active()))
        menu.append(self.mi_service)
        mi = Gtk.MenuItem(label="Re-pair phone…")
        mi.connect("activate", lambda *_: self.repair())
        menu.append(mi)
        self.mi_auto = Gtk.CheckMenuItem(label="Start at login")
        self.mi_auto.set_active(autostart_enabled())
        self.mi_auto.connect("toggled", lambda m: not self._sync and self.on_autostart(m.get_active()))
        menu.append(self.mi_auto)
        mi = Gtk.MenuItem(label="Open BT Bridge")
        mi.connect("activate", lambda *_: self.show_window())
        menu.append(mi)
        menu.append(Gtk.SeparatorMenuItem())
        mi = Gtk.MenuItem(label="Quit")
        mi.connect("activate", lambda *_: self.quit())
        menu.append(mi)
        menu.show_all()
        self.ind = AppIndicator.Indicator.new("btbridge", "btbridge-off",
                                              AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self.ind.set_icon_theme_path(write_icons())
        self.ind.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.ind.set_menu(menu)

    def update_tray(self, icon, text):
        if self.ind:
            self.ind.set_icon_full(icon, text)
            self.mi_status.set_label(text)

    # polling (bluetoothctl/pactl calls stay off the UI thread)
    def poll(self):
        if not self.busy:
            threading.Thread(target=lambda: GLib.idle_add(self.render, snapshot()), daemon=True).start()
        return True

    def render(self, s):
        if "error" in s:
            self.set_row("Headphones", RED, s["error"])
            for k in ("Phone", "Audio", "Service"):
                self.set_row(k, GREY, "")
            self.update_tray("btbridge-off", s["error"])
            return False

        if not s["hp_up"]:
            self.set_row("Headphones", RED, f"{s['hp_name']}: disconnected")
        elif not s["hp_sink"]:
            self.set_row("Headphones", AMBER, f"{s['hp_name']}: connected, switching to high quality…")
        else:
            self.set_row("Headphones", GREEN, f"{s['hp_name']}: connected")

        if not s["ph_up"]:
            self.set_row("Phone", RED, f"{s['ph_name']}: disconnected (connect from the phone)")
        elif not s["ph_audio"]:
            self.set_row("Phone", AMBER, f"{s['ph_name']}: linked, no audio yet (start playback / tap laptop)")
        else:
            self.set_row("Phone", GREEN, f"{s['ph_name']}: connected, audio attached")

        ok = s["hp_sink"] and s["ph_audio"] and s["routed"]
        if ok:
            self.set_row("Audio", GREEN, "Phone + laptop → headphones")
            self.update_tray("btbridge-ok", "Phone + laptop → headphones")
        elif s["hp_sink"] and s["routed"]:
            self.set_row("Audio", AMBER, "Laptop → headphones (phone not streaming)")
            self.update_tray("btbridge-warn", "Laptop → headphones (phone not streaming)")
        else:
            self.set_row("Audio", GREY, "Waiting for headphones")
            self.update_tray("btbridge-off", "Waiting for headphones")

        self.set_row("Service", GREEN if s["service"] else RED,
                     "Background service running" if s["service"] else "Background service stopped")
        self.btn_service.set_label("Stop service" if s["service"] else "Start service")
        if self.ind:
            self._sync = True
            self.mi_service.set_active(s["service"])
            self._sync = False
        return False

    # actions
    def set_service(self, on):
        def work():
            systemctl("start" if on else "stop")
            GLib.idle_add(lambda: self.poll() and False)
        threading.Thread(target=work, daemon=True).start()

    def toggle_service(self):
        self.set_service(systemctl("is-active") != "active")

    def on_autostart(self, on):
        set_autostart(on)
        self._sync = True
        self.chk_auto.set_active(on)
        if self.ind:
            self.mi_auto.set_active(on)
        self._sync = False

    def repair(self):
        self.show_window()
        d = Gtk.MessageDialog(transient_for=self.win, modal=True, message_type=Gtk.MessageType.INFO,
                              buttons=Gtk.ButtonsType.OK_CANCEL, text="Re-pair phone")
        d.format_secondary_text(
            "1. On the phone, open Bluetooth settings and Forget this laptop.\n"
            "2. Press OK, then on the phone pair with this laptop (waits up to 2 min).\n"
            "3. Keep Media audio enabled and start some music.")
        answer = d.run()
        d.destroy()
        if answer != Gtk.ResponseType.OK:
            return
        was_running = systemctl("is-active") == "active"
        systemctl("stop")
        self.busy = True
        self.btn_pair.set_sensitive(False)
        self.set_row("Phone", AMBER, "Waiting for the phone to pair…")

        def work():
            try:
                b.pair_phone()
                msg = "Phone paired."
            except BaseException as e:                  # pair_phone exits on timeout
                msg = f"Pairing failed: {e}"
            if was_running:
                systemctl("start")
            GLib.idle_add(self.pair_done, msg)
        threading.Thread(target=work, daemon=True).start()

    def pair_done(self, msg):
        self.busy = False
        self.btn_pair.set_sensitive(True)
        d = Gtk.MessageDialog(transient_for=self.win, modal=True, message_type=Gtk.MessageType.INFO,
                              buttons=Gtk.ButtonsType.OK, text=msg)
        d.run()
        d.destroy()
        self.poll()
        return False


def main():
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("BT Bridge")
    return App("--background" in sys.argv).run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())

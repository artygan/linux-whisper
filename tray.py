#!/usr/bin/env python3
"""
KDE Plasma System Tray (StatusNotifierItem + DBusMenu) for Linux Whisper Dictation.

Uses native D-Bus (org.kde.StatusNotifierItem & com.canonical.dbusmenu) via
PyGObject (Gio/GLib) and Cairo — zero extra dependencies on Linux desktops.

Protocol:
  stdin  (parent -> tray): newline-delimited JSON state updates, e.g.:
      {"state": "idle", "enabled": true, "hotkey": "ctrl+space",
       "model": "large-v3-turbo", "overlay": true, "sound": true}
  stdout (tray -> parent): newline-delimited JSON user actions, e.g.:
      {"action": "toggle_enabled"}
      {"action": "toggle_recording"}
      {"action": "toggle_overlay"}
      {"action": "toggle_sound"}
      {"action": "open_config"}
      {"action": "quit"}
"""

import json
import math
import os
import signal
import sys
import threading

import cairo
import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib


# ============ D-Bus Introspection XML ============

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""

DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{sv})"/>
      <arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/>
      <arg name="parent" type="i"/>
    </signal>
    <signal name="ItemActivationRequested">
      <arg name="id" type="i"/>
      <arg name="timestamp" type="u"/>
    </signal>
  </interface>
</node>
"""


# ============ Vector Icon Renderer (Cairo -> ARGB32 big-endian) ============

def _cairo_to_sni_argb(surface):
    """Convert Cairo ARGB32 surface (native endian) to SNI big-endian ARGB bytes."""
    surface.flush()
    w = surface.get_width()
    h = surface.get_height()
    raw = bytes(surface.get_data())
    if sys.byteorder == "little":
        # Memory layout is [B, G, R, A] -> convert to [A, R, G, B]
        out = bytearray(len(raw))
        out[0::4] = raw[3::4]
        out[1::4] = raw[2::4]
        out[2::4] = raw[1::4]
        out[3::4] = raw[0::4]
        return (w, h, bytes(out))
    return (w, h, raw)


def render_icon(state, size=48):
    """Draw a crisp microphone tray icon for the given state."""
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    cr = cairo.Context(surface)
    cr.set_antialias(cairo.ANTIALIAS_BEST)

    # Scale to normalized 0..32 coordinate space
    s = size / 32.0
    cr.scale(s, s)

    # Colors per state
    if state == "recording":
        # Solid red circle background + white mic
        cr.arc(16, 16, 14.5, 0, 2 * math.pi)
        cr.set_source_rgba(0.92, 0.22, 0.22, 1.0)
        cr.fill()
        mic_color = (1.0, 1.0, 1.0, 1.0)
        badge_color = None
    elif state == "processing":
        # Amber circle background + white mic
        cr.arc(16, 16, 14.5, 0, 2 * math.pi)
        cr.set_source_rgba(0.92, 0.58, 0.12, 1.0)
        cr.fill()
        mic_color = (1.0, 1.0, 1.0, 1.0)
        badge_color = None
    elif state == "paused":
        mic_color = (0.55, 0.57, 0.62, 0.85)
        badge_color = None
    elif state == "loading":
        mic_color = (0.55, 0.72, 0.95, 0.95)
        badge_color = (0.35, 0.65, 1.0, 1.0)
    elif state == "error":
        mic_color = (0.95, 0.35, 0.35, 1.0)
        badge_color = (0.95, 0.20, 0.20, 1.0)
    else:  # idle / active
        mic_color = (0.93, 0.94, 0.96, 1.0)
        badge_color = (0.24, 0.82, 0.45, 1.0)  # green active dot

    # Draw microphone body (rounded capsule)
    cr.set_source_rgba(*mic_color)
    cx, top, w_cap, h_cap = 16.0, 5.5, 7.6, 12.0
    r = w_cap / 2.0
    cr.new_sub_path()
    cr.arc(cx, top + r, r, math.pi, 2 * math.pi)
    cr.arc(cx, top + h_cap - r, r, 0, math.pi)
    cr.close_path()
    cr.fill()

    # Draw U-shaped mic holder arc
    cr.set_line_width(2.2)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.new_sub_path()
    cr.arc(cx, 13.8, 6.8, 0.08 * math.pi, 0.92 * math.pi)
    cr.stroke()

    # Stand vertical stem + base
    cr.move_to(cx, 20.6)
    cr.line_to(cx, 25.2)
    cr.move_to(cx - 4.2, 25.2)
    cr.line_to(cx + 4.2, 25.2)
    cr.stroke()

    # Slash for paused state
    if state == "paused":
        cr.set_line_width(2.8)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_source_rgba(0.90, 0.32, 0.32, 0.95)
        cr.move_to(6.0, 26.0)
        cr.line_to(26.0, 6.0)
        cr.stroke()

    # Small status dot badge at bottom-right
    if badge_color is not None:
        # Dark outline for contrast on any panel theme
        cr.arc(25.0, 25.0, 5.2, 0, 2 * math.pi)
        cr.set_source_rgba(0.10, 0.11, 0.13, 0.9)
        cr.fill()
        cr.arc(25.0, 25.0, 3.8, 0, 2 * math.pi)
        cr.set_source_rgba(*badge_color)
        cr.fill()

    return _cairo_to_sni_argb(surface)


# ============ Tray Service ============

MENU_STATUS = 1
MENU_SEP_1 = 2
MENU_TOGGLE_ENABLED = 3
MENU_TOGGLE_RECORD = 4
MENU_SEP_2 = 5
MENU_OVERLAY = 6
MENU_SOUND = 7
MENU_CONFIG = 8
MENU_SEP_3 = 9
MENU_QUIT = 10


class WhisperTray:
    def __init__(self):
        self.state = "loading"
        self.enabled = True
        self.hotkey = "ctrl+space"
        self.model = ""
        self.overlay = True
        self.sound = True
        self.revision = 1

        self._icon_cache = {}
        self._bus = None
        self._bus_name = None
        self._sni_reg_id = None
        self._menu_reg_id = None
        self._watcher_sub_id = None
        self._loop = GLib.MainLoop()

    def _get_pixmaps(self, state):
        if state not in self._icon_cache:
            self._icon_cache[state] = [
                render_icon(state, 24),
                render_icon(state, 48),
            ]
        return self._icon_cache[state]

    def _emit_action(self, action):
        try:
            sys.stdout.write(json.dumps({"action": action}) + "\n")
            sys.stdout.flush()
        except Exception:
            pass

    def _status_text(self):
        labels = {
            "loading": "Loading model…",
            "idle": "Active",
            "paused": "Paused",
            "recording": "Recording…",
            "processing": "Transcribing…",
            "error": "Error / No Mic",
        }
        base = labels.get(self.state, self.state)
        if self.model:
            return f"{base}  •  {self.model}"
        return base

    def _tooltip(self):
        title = "Whisper Dictation"
        status = self._status_text()
        hint = (
            f"{status}\nHotkey: {self.hotkey}\n"
            f"Left-click: {'Pause' if self.enabled else 'Activate'}"
        )
        return ("", [], title, hint)

    # ---- Menu building (com.canonical.dbusmenu) ----

    def _menu_items(self):
        toggle_label = "Pause Dictation" if self.enabled else "Activate Dictation"
        rec_label = "Stop Recording" if self.state == "recording" else "Start Recording"
        rec_enabled = self.enabled and self.state not in ("loading", "processing")

        return [
            (MENU_STATUS, {
                "label": GLib.Variant("s", self._status_text()),
                "enabled": GLib.Variant("b", False),
            }),
            (MENU_SEP_1, {"type": GLib.Variant("s", "separator")}),
            (MENU_TOGGLE_ENABLED, {
                "label": GLib.Variant("s", toggle_label),
                "enabled": GLib.Variant("b", self.state != "loading"),
            }),
            (MENU_TOGGLE_RECORD, {
                "label": GLib.Variant("s", rec_label),
                "enabled": GLib.Variant("b", rec_enabled),
            }),
            (MENU_SEP_2, {"type": GLib.Variant("s", "separator")}),
            (MENU_OVERLAY, {
                "label": GLib.Variant("s", "Show Overlay"),
                "toggle-type": GLib.Variant("s", "checkmark"),
                "toggle-state": GLib.Variant("i", 1 if self.overlay else 0),
                "enabled": GLib.Variant("b", True),
            }),
            (MENU_SOUND, {
                "label": GLib.Variant("s", "Sound Feedback"),
                "toggle-type": GLib.Variant("s", "checkmark"),
                "toggle-state": GLib.Variant("i", 1 if self.sound else 0),
                "enabled": GLib.Variant("b", True),
            }),
            (MENU_CONFIG, {
                "label": GLib.Variant("s", "Open Config…"),
                "enabled": GLib.Variant("b", True),
            }),
            (MENU_SEP_3, {"type": GLib.Variant("s", "separator")}),
            (MENU_QUIT, {
                "label": GLib.Variant("s", "Quit"),
                "enabled": GLib.Variant("b", True),
            }),
        ]

    def _build_layout(self):
        children = []
        for item_id, props in self._menu_items():
            children.append(GLib.Variant("(ia{sv}av)", (item_id, props, [])))
        return (0, {"children-display": GLib.Variant("s", "submenu")}, children)

    # ---- D-Bus method/property handlers ----

    def _on_sni_method(self, conn, sender, path, iface, method, params, invocation):
        if method == "Activate":
            self._emit_action("toggle_enabled")
        elif method == "SecondaryActivate":
            self._emit_action("toggle_recording")
        invocation.return_value(None)

    def _on_sni_get_prop(self, conn, sender, path, iface, prop):
        if prop == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if prop == "Id":
            return GLib.Variant("s", "linux-whisper")
        if prop == "Title":
            return GLib.Variant("s", "Whisper Dictation")
        if prop == "Status":
            return GLib.Variant("s", "Active")
        if prop == "WindowId":
            return GLib.Variant("i", 0)
        if prop in ("IconName", "OverlayIconName", "AttentionIconName"):
            return GLib.Variant("s", "")
        if prop == "IconPixmap":
            return GLib.Variant("a(iiay)", self._get_pixmaps(self.state))
        if prop in ("OverlayIconPixmap", "AttentionIconPixmap"):
            return GLib.Variant("a(iiay)", [])
        if prop == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)", self._tooltip())
        if prop == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop == "Menu":
            return GLib.Variant("o", "/MenuBar")
        return None

    def _on_menu_method(self, conn, sender, path, iface, method, params, invocation):
        if method == "GetLayout":
            layout = self._build_layout()
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, layout)))
        elif method == "GetGroupProperties":
            ids = set(params.unpack()[0])
            items = []
            for item_id, props in self._menu_items():
                if not ids or item_id in ids:
                    items.append((item_id, props))
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (items,)))
        elif method == "GetProperty":
            target_id, prop_name = params.unpack()
            val = GLib.Variant("s", "")
            for item_id, props in self._menu_items():
                if item_id == target_id and prop_name in props:
                    val = props[prop_name]
                    break
            invocation.return_value(GLib.Variant("(v)", (val,)))
        elif method == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            if event_id == "clicked":
                self._handle_menu_click(item_id)
            invocation.return_value(None)
        elif method == "EventGroup":
            events = params.unpack()[0]
            for item_id, event_id, _data, _ts in events:
                if event_id == "clicked":
                    self._handle_menu_click(item_id)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_value(None)

    def _on_menu_get_prop(self, conn, sender, path, iface, prop):
        if prop == "Version":
            return GLib.Variant("u", 3)
        if prop == "TextDirection":
            return GLib.Variant("s", "ltr")
        if prop == "Status":
            return GLib.Variant("s", "normal")
        if prop == "IconThemePath":
            return GLib.Variant("as", [])
        return None

    def _handle_menu_click(self, item_id):
        if item_id == MENU_TOGGLE_ENABLED:
            self._emit_action("toggle_enabled")
        elif item_id == MENU_TOGGLE_RECORD:
            self._emit_action("toggle_recording")
        elif item_id == MENU_OVERLAY:
            self._emit_action("toggle_overlay")
        elif item_id == MENU_SOUND:
            self._emit_action("toggle_sound")
        elif item_id == MENU_CONFIG:
            self._emit_action("open_config")
        elif item_id == MENU_QUIT:
            self._emit_action("quit")
            GLib.idle_add(self._loop.quit)

    # ---- State updates from parent ----

    def apply_update(self, msg):
        changed = False
        for key in ("state", "enabled", "hotkey", "model", "overlay", "sound"):
            if key in msg and getattr(self, key) != msg[key]:
                setattr(self, key, msg[key])
                changed = True
        if changed and self._bus is not None:
            self.revision += 1
            self._emit_signals()
        return False

    def _emit_signals(self):
        try:
            self._bus.emit_signal(
                None, "/StatusNotifierItem",
                "org.kde.StatusNotifierItem", "NewIcon", None,
            )
            self._bus.emit_signal(
                None, "/StatusNotifierItem",
                "org.kde.StatusNotifierItem", "NewToolTip", None,
            )
            self._bus.emit_signal(
                None, "/MenuBar",
                "com.canonical.dbusmenu", "LayoutUpdated",
                GLib.Variant("(ui)", (self.revision, 0)),
            )
        except Exception:
            pass

    # ---- D-Bus registration ----

    def _register_with_watcher(self):
        if not self._bus or not self._bus_name:
            return
        try:
            self._bus.call_sync(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._bus_name,)),
                None,
                Gio.DBusCallFlags.NONE,
                3000,
                None,
            )
        except Exception as e:
            sys.stderr.write(f"[TRAY] Could not register with StatusNotifierWatcher: {e}\n")
            sys.stderr.flush()

    def _on_name_owner_changed(self, conn, sender, path, iface, signal_name, params):
        name, _old_owner, new_owner = params.unpack()
        if name == "org.kde.StatusNotifierWatcher" and new_owner:
            # plasmashell restarted — re-register tray icon
            GLib.timeout_add(500, self._re_register)

    def _re_register(self):
        self._register_with_watcher()
        return False

    def _stdin_reader(self):
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    GLib.idle_add(self.apply_update, msg)
                except json.JSONDecodeError:
                    continue
        finally:
            GLib.idle_add(self._loop.quit)

    def run(self):
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

        Gio.bus_own_name_on_connection(
            self._bus,
            self._bus_name,
            Gio.BusNameOwnerFlags.NONE,
            None,
            None,
        )

        sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML)
        self._sni_reg_id = self._bus.register_object(
            "/StatusNotifierItem",
            sni_info.interfaces[0],
            self._on_sni_method,
            self._on_sni_get_prop,
            None,
        )

        menu_info = Gio.DBusNodeInfo.new_for_xml(DBUSMENU_XML)
        self._menu_reg_id = self._bus.register_object(
            "/MenuBar",
            menu_info.interfaces[0],
            self._on_menu_method,
            self._on_menu_get_prop,
            None,
        )

        self._watcher_sub_id = self._bus.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            "org.kde.StatusNotifierWatcher",
            Gio.DBusSignalFlags.NONE,
            self._on_name_owner_changed,
        )

        self._register_with_watcher()

        reader = threading.Thread(target=self._stdin_reader, daemon=True)
        reader.start()

        signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(self._loop.quit))
        signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(self._loop.quit))

        self._loop.run()


if __name__ == "__main__":
    WhisperTray().run()

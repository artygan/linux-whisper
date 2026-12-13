#!/usr/bin/env python3
"""
Floating macOS-style pill overlay for Linux Whisper Dictation.

Reads newline-delimited JSON commands from stdin:
    {"state": "recording"}
    {"state": "level", "value": 0.65}
    {"state": "processing"}
    {"state": "done", "text": "Hello world"}
    {"state": "error", "text": "Recording failed"}
    {"state": "hidden"}

Run standalone demo:
    GDK_BACKEND=x11 python3 overlay.py --demo
"""

import argparse
import json
import math
import os
import sys
import threading
import time

# Prefer X11/XWayland backend so POPUP windows can position freely at
# bottom-center/top-center without stealing focus on KDE/GNOME Wayland.
os.environ.setdefault("GDK_BACKEND", "x11")

import cairo
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk


# Visual constants
SCALE = 1.5
PILL_HEIGHT = int(44 * SCALE)
MIN_PILL_WIDTH = int(176 * SCALE)
MAX_PILL_WIDTH = int(360 * SCALE)
SHADOW_PAD = int(14 * SCALE)  # extra transparent margin around pill for soft shadow
EDGE_MARGIN = 64              # distance from top/bottom screen edge
FPS_MS = 16                   # ~60 FPS animation tick


class PillOverlay(Gtk.Window):
    def __init__(self, position="bottom"):
        super().__init__(type=Gtk.WindowType.POPUP)
        self.position = position

        # Window flags: frameless, non-focusable, transparent
        self.set_decorated(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_keep_above(True)
        self.set_accept_focus(False)
        self.set_app_paintable(True)

        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)

        # State
        self.state = "hidden"      # hidden | recording | processing | done | error
        self.text = ""
        self.alpha = 0.0           # current fade opacity 0..1
        self.target_alpha = 0.0
        self.width_cur = float(MIN_PILL_WIDTH)
        self.width_target = float(MIN_PILL_WIDTH)

        # Audio / animation state
        self.audio_level = 0.0     # external RMS 0..1
        self.smooth_level = 0.0
        self.last_level_time = 0.0
        self.rec_start_time = 0.0
        self.phase = 0.0
        self._auto_hide_id = None
        self._bar_heights = [0.2] * 7

        # Drawing area
        self.area = Gtk.DrawingArea()
        self.area.connect("draw", self._on_draw)
        self.add(self.area)

        win_w = MAX_PILL_WIDTH + SHADOW_PAD * 2
        win_h = PILL_HEIGHT + SHADOW_PAD * 2
        self.set_default_size(win_w, win_h)
        self.resize(win_w, win_h)

        self._position_window()
        GLib.timeout_add(FPS_MS, self._on_tick)

    def _position_window(self):
        display = Gdk.Display.get_default()
        if display is None:
            return
        mon = display.get_primary_monitor() or display.get_monitor(0)
        if mon is None:
            return
        geo = mon.get_geometry()
        win_w = MAX_PILL_WIDTH + SHADOW_PAD * 2
        win_h = PILL_HEIGHT + SHADOW_PAD * 2
        x = geo.x + (geo.width - win_w) // 2
        if self.position == "top":
            y = geo.y + EDGE_MARGIN - SHADOW_PAD
        else:
            y = geo.y + geo.height - win_h - EDGE_MARGIN + SHADOW_PAD
        self.move(x, y)

    def _cancel_auto_hide(self):
        if self._auto_hide_id is not None:
            GLib.source_remove(self._auto_hide_id)
            self._auto_hide_id = None

    def _schedule_auto_hide(self, delay_ms):
        self._cancel_auto_hide()

        def _hide():
            self._auto_hide_id = None
            self.target_alpha = 0.0
            return False

        self._auto_hide_id = GLib.timeout_add(delay_ms, _hide)

    def apply_command(self, cmd):
        state = cmd.get("state")
        if state == "level":
            val = float(cmd.get("value", 0.0))
            self.audio_level = max(0.0, min(1.0, val))
            self.last_level_time = time.monotonic()
            return False

        self._cancel_auto_hide()

        if state == "hidden":
            self.target_alpha = 0.0
            return False

        if state == "recording":
            self.state = "recording"
            self.text = ""
            self.rec_start_time = time.monotonic()
            self.width_target = 188.0 * SCALE
            self.target_alpha = 1.0
            self._position_window()
            self.show_all()

        elif state == "processing":
            self.state = "processing"
            self.text = "Transcribing..."
            self.width_target = 184.0 * SCALE
            self.target_alpha = 1.0
            self._position_window()
            self.show_all()

        elif state == "done":
            self.state = "done"
            raw = (cmd.get("text") or "").strip()
            if len(raw) > 34:
                raw = raw[:33].rstrip() + "…"
            self.text = raw or "Done"
            # Estimate width based on text length
            est = (62 + len(self.text) * 7.4) * SCALE
            self.width_target = float(max(MIN_PILL_WIDTH, min(MAX_PILL_WIDTH, est)))
            self.target_alpha = 1.0
            self._position_window()
            self.show_all()
            self._schedule_auto_hide(1500)

        elif state == "error":
            self.state = "error"
            raw = (cmd.get("text") or "Error").strip()
            if len(raw) > 34:
                raw = raw[:33].rstrip() + "…"
            self.text = raw
            est = (62 + len(self.text) * 7.4) * SCALE
            self.width_target = float(max(MIN_PILL_WIDTH, min(MAX_PILL_WIDTH, est)))
            self.target_alpha = 1.0
            self._position_window()
            self.show_all()
            self._schedule_auto_hide(2600)

        return False

    def _on_tick(self):
        # Smooth fade
        if abs(self.alpha - self.target_alpha) > 0.01:
            speed = 0.22 if self.target_alpha > self.alpha else 0.16
            self.alpha += (self.target_alpha - self.alpha) * speed
        else:
            self.alpha = self.target_alpha

        if self.alpha <= 0.01 and self.target_alpha == 0.0:
            if self.get_visible():
                self.hide()
            self.state = "hidden"
            return True

        # Smooth pill width morphing
        self.width_cur += (self.width_target - self.width_cur) * 0.22

        # Animation phase
        self.phase += 0.14

        # Smooth audio level (use synthetic organic wave if no live RMS feed)
        now = time.monotonic()
        if now - self.last_level_time < 0.35:
            target_lvl = self.audio_level
        else:
            target_lvl = 0.38 + 0.22 * math.sin(self.phase * 0.9) + 0.12 * math.sin(self.phase * 2.1)
        self.smooth_level += (target_lvl - self.smooth_level) * 0.28

        # Update 7 equalizer bars
        weights = [0.45, 0.72, 0.92, 1.0, 0.92, 0.72, 0.45]
        for i, w in enumerate(weights):
            wave = 0.5 + 0.5 * math.sin(self.phase * (1.2 + i * 0.17) + i * 0.85)
            target_h = 0.18 + (0.82 * w * (0.35 + 0.65 * self.smooth_level) * (0.45 + 0.55 * wave))
            self._bar_heights[i] += (target_h - self._bar_heights[i]) * 0.32

        self.area.queue_draw()
        return True

    def _draw_rounded_rect(self, cr, x, y, w, h, r):
        r = min(r, h / 2.0, w / 2.0)
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def _on_draw(self, widget, cr):
        alloc = widget.get_allocation()
        win_w = alloc.width
        win_h = alloc.height

        # Clear to full transparency
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        a = self.alpha
        if a <= 0.01:
            return False

        pill_w = self.width_cur
        pill_h = float(PILL_HEIGHT)
        px = (win_w - pill_w) / 2.0
        py = (win_h - pill_h) / 2.0
        radius = pill_h / 2.0

        # Soft layered drop shadow
        for i in range(4, 0, -1):
            spread = i * 2.2 * SCALE
            self._draw_rounded_rect(
                cr,
                px - spread * 0.5,
                py + i * 1.4 * SCALE - spread * 0.3,
                pill_w + spread,
                pill_h + spread * 0.8,
                radius + spread * 0.5,
            )
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.08 * a)
            cr.fill()

        # Pill background (macOS dark frosted look)
        self._draw_rounded_rect(cr, px, py, pill_w, pill_h, radius)
        grad = cairo.LinearGradient(px, py, px, py + pill_h)
        grad.add_color_stop_rgba(0.0, 0.12, 0.12, 0.15, 0.93 * a)
        grad.add_color_stop_rgba(1.0, 0.07, 0.07, 0.09, 0.95 * a)
        cr.set_source(grad)
        cr.fill_preserve()

        # Subtle inner highlight border
        cr.set_line_width(1.1 * SCALE)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.16 * a)
        cr.stroke()

        cy = py + pill_h / 2.0

        if self.state == "recording":
            self._draw_recording(cr, px, py, pill_w, pill_h, cy, a)
        elif self.state == "processing":
            self._draw_processing(cr, px, py, pill_w, pill_h, cy, a)
        elif self.state == "done":
            self._draw_status(cr, px, py, pill_w, pill_h, cy, a, ok=True)
        elif self.state == "error":
            self._draw_status(cr, px, py, pill_w, pill_h, cy, a, ok=False)

        return False

    def _draw_recording(self, cr, px, py, pill_w, pill_h, cy, a):
        s = SCALE
        # Pulsing red dot on the left
        dot_x = px + 22.0 * s
        pulse = 0.5 + 0.5 * math.sin(self.phase * 1.1)
        # Outer glow
        cr.arc(dot_x, cy, (7.5 + pulse * 2.5) * s, 0, 2 * math.pi)
        cr.set_source_rgba(1.0, 0.27, 0.27, (0.18 + 0.14 * pulse) * a)
        cr.fill()
        # Core dot
        cr.arc(dot_x, cy, 4.6 * s, 0, 2 * math.pi)
        cr.set_source_rgba(1.0, 0.30, 0.30, 0.98 * a)
        cr.fill()

        # Animated 7-bar waveform
        bar_w = 3.2 * s
        bar_gap = 4.2 * s
        max_h = 20.0 * s
        start_x = px + 44.0 * s
        for i, h_norm in enumerate(self._bar_heights):
            bh = max(4.0 * s, h_norm * max_h)
            bx = start_x + i * (bar_w + bar_gap)
            by = cy - bh / 2.0
            self._draw_rounded_rect(cr, bx, by, bar_w, bh, bar_w / 2.0)
            cr.set_source_rgba(0.95, 0.96, 1.0, (0.65 + 0.35 * h_norm) * a)
            cr.fill()

        # Elapsed timer on the right (0:03)
        elapsed = max(0, int(time.monotonic() - self.rec_start_time))
        timer_str = f"{elapsed // 60}:{elapsed % 60:02d}"
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(12.5 * s)
        ext = cr.text_extents(timer_str)
        tx = px + pill_w - 20.0 * s - ext.width
        ty = cy + ext.height / 2.0
        cr.set_source_rgba(0.82, 0.85, 0.92, 0.88 * a)
        cr.move_to(tx, ty)
        cr.show_text(timer_str)

    def _draw_processing(self, cr, px, py, pill_w, pill_h, cy, a):
        s = SCALE
        # Smooth spinning arc on the left
        cx = px + 24.0 * s
        r = 7.0 * s
        angle = self.phase * 1.4
        cr.set_line_width(2.2 * s)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        # Track
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.16 * a)
        cr.stroke()
        # Active arc
        cr.arc(cx, cy, r, angle, angle + math.pi * 1.15)
        cr.set_source_rgba(0.45, 0.72, 1.0, 0.95 * a)
        cr.stroke()

        # Label
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13.0 * s)
        ext = cr.text_extents(self.text)
        cr.set_source_rgba(0.92, 0.94, 0.98, 0.92 * a)
        cr.move_to(px + 44.0 * s, cy + ext.height / 2.0 - 1.0 * s)
        cr.show_text(self.text)

    def _draw_status(self, cr, px, py, pill_w, pill_h, cy, a, ok=True):
        s = SCALE
        cx = px + 24.0 * s
        cr.arc(cx, cy, 8.5 * s, 0, 2 * math.pi)
        if ok:
            cr.set_source_rgba(0.20, 0.82, 0.48, 0.22 * a)
        else:
            cr.set_source_rgba(1.0, 0.30, 0.30, 0.22 * a)
        cr.fill()

        cr.set_line_width(2.0 * s)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if ok:
            cr.set_source_rgba(0.26, 0.88, 0.52, 0.98 * a)
            cr.move_to(cx - 3.6 * s, cy + 0.2 * s)
            cr.line_to(cx - 1.0 * s, cy + 3.0 * s)
            cr.line_to(cx + 4.2 * s, cy - 3.0 * s)
            cr.stroke()
        else:
            cr.set_source_rgba(1.0, 0.38, 0.38, 0.98 * a)
            cr.move_to(cx - 3.2 * s, cy - 3.2 * s)
            cr.line_to(cx + 3.2 * s, cy + 3.2 * s)
            cr.move_to(cx + 3.2 * s, cy - 3.2 * s)
            cr.line_to(cx - 3.2 * s, cy + 3.2 * s)
            cr.stroke()

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13.0 * s)
        ext = cr.text_extents(self.text)
        cr.set_source_rgba(0.95, 0.96, 0.98, 0.94 * a)
        cr.move_to(px + 42.0 * s, cy + ext.height / 2.0 - 1.0 * s)
        cr.show_text(self.text)


def _stdin_reader(overlay):
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            cmd = json.loads(line)
        except json.JSONDecodeError:
            continue
        GLib.idle_add(overlay.apply_command, cmd)
    GLib.idle_add(Gtk.main_quit)


def _run_demo(overlay):
    def seq():
        GLib.idle_add(overlay.apply_command, {"state": "recording"})
        time.sleep(2.4)
        GLib.idle_add(overlay.apply_command, {"state": "processing"})
        time.sleep(1.4)
        GLib.idle_add(overlay.apply_command, {"state": "done", "text": "Hello from Linux Whisper!"})
        time.sleep(2.1)
        GLib.idle_add(Gtk.main_quit)

    threading.Thread(target=seq, daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description="Linux Whisper floating overlay")
    parser.add_argument("--position", choices=["bottom", "top"], default="bottom")
    parser.add_argument("--demo", action="store_true", help="Run a short visual demo")
    args = parser.parse_args()

    overlay = PillOverlay(position=args.position)

    if args.demo:
        _run_demo(overlay)
    else:
        threading.Thread(target=_stdin_reader, args=(overlay,), daemon=True).start()

    Gtk.main()


if __name__ == "__main__":
    main()

"""Global Swipe-to-Edge Screenshot & Quick-Grab Overlay for Hyprland/Wayland."""

from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    ctypes.CDLL("libgtk4-layer-shell.so", mode=ctypes.RTLD_GLOBAL)
except OSError:
    pass

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Gtk4LayerShell

from stash_store import StashStore
from stash_web import DEFAULT_PORT, build_auth_headers

EDGE_RATIO = 0.14
CORNER_RATIO = 0.18


@dataclass
class Rect:
    x: int
    y: int
    w: int
    h: int


@dataclass
class GestureDecision:
    mode: str  # "cancel" | "fullscreen" | "window" | "region"
    edge: str  # "left" | "right" | "swipe"
    rect: Optional[Rect]
    label: str


def classify_swipe_gesture(
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    screen_w: int,
    screen_h: int,
    active_win: Optional[Rect] = None,
) -> GestureDecision:
    """Classify a drag/swipe from any screen coordinate into a capture action."""
    dx = end_x - start_x
    dy = end_y - start_y
    dist = math.hypot(dx, dy)

    in_left_edge = end_x <= screen_w * EDGE_RATIO
    in_right_edge = end_x >= screen_w * (1.0 - EDGE_RATIO)
    edge = "left" if in_left_edge else ("right" if in_right_edge else ("left" if dx < 0 else "right"))

    if dist < 16:
        if in_left_edge or in_right_edge:
            return GestureDecision(
                mode="fullscreen",
                edge=edge,
                rect=Rect(0, 0, screen_w, screen_h),
                label=f"Full Screen -> {edge.title()} Edge",
            )
        return GestureDecision(mode="cancel", edge="swipe", rect=None, label="Cancelled")

    # Straight / fast horizontal swipe into left or right edge
    is_edge_swipe = (in_left_edge or in_right_edge) and (
        abs(dy) < 90 or abs(dx) > abs(dy) * 2.0
    )
    if is_edge_swipe:
        in_corner = end_y <= screen_h * CORNER_RATIO or end_y >= screen_h * (1.0 - CORNER_RATIO)
        if not in_corner and active_win and active_win.w > 20 and active_win.h > 20:
            clamped = clamp_rect(active_win, screen_w, screen_h)
            return GestureDecision(
                mode="window",
                edge=edge,
                rect=clamped,
                label=f"Active Window -> {edge.title()} Edge",
            )
        return GestureDecision(
            mode="fullscreen",
            edge=edge,
            rect=Rect(0, 0, screen_w, screen_h),
            label=f"Full Screen -> {edge.title()} Corner",
        )

    # Region selection rectangle
    rx = int(min(start_x, end_x))
    ry = int(min(start_y, end_y))
    rw = int(abs(dx))
    rh = int(abs(dy))
    if rw < 12 or rh < 12:
        return GestureDecision(mode="cancel", edge="swipe", rect=None, label="Too small")
    rect = clamp_rect(Rect(rx, ry, rw, rh), screen_w, screen_h)
    return GestureDecision(
        mode="region",
        edge=edge,
        rect=rect,
        label=f"Region {rect.w}x{rect.h}",
    )


def clamp_rect(rect: Rect, max_w: int, max_h: int) -> Rect:
    x = max(0, min(rect.x, max_w - 1))
    y = max(0, min(rect.y, max_h - 1))
    w = max(1, min(rect.w, max_w - x))
    h = max(1, min(rect.h, max_h - y))
    return Rect(x, y, w, h)


def query_active_window_rect(mon_x: int = 0, mon_y: int = 0) -> Optional[Rect]:
    """Read active Hyprland window geometry relative to monitor origin."""
    try:
        out = subprocess.check_output(
            ["hyprctl", "activewindow", "-j"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
        data = json.loads(out.decode("utf-8"))
        at = data.get("at")
        size = data.get("size")
        if at and size and len(at) == 2 and len(size) == 2:
            return Rect(int(at[0]) - mon_x, int(at[1]) - mon_y, int(size[0]), int(size[1]))
    except Exception:
        pass
    return None


def query_focused_monitor_name() -> tuple[Optional[str], int, int]:
    try:
        out = subprocess.check_output(
            ["hyprctl", "monitors", "-j"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
        monitors = json.loads(out.decode("utf-8"))
        for m in monitors:
            if m.get("focused"):
                return m.get("name"), int(m.get("x", 0)), int(m.get("y", 0))
        if monitors:
            m = monitors[0]
            return m.get("name"), int(m.get("x", 0)), int(m.get("y", 0))
    except Exception:
        pass
    return None, 0, 0


def capture_screen_freeze(output_name: Optional[str]) -> Optional[Path]:
    fd, tmp_path = tempfile.mkstemp(prefix="stash-freeze-", suffix=".png")
    os.close(fd)
    cmd = ["grim"]
    if output_name:
        cmd.extend(["-o", output_name])
    cmd.append(tmp_path)
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        return Path(tmp_path)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        return None


def publish_or_save_screenshot(
    png_bytes: bytes, corner: str, title: Optional[str] = None, y: Optional[float] = None
) -> str:
    """Send screenshot to running daemon API for live SSE sync + edge eat animation, or save directly."""
    port = int(os.environ.get("STASH_PORT", str(DEFAULT_PORT)))
    auth_headers = build_auth_headers()
    if not auth_headers:
        store = StashStore()
        item = store.save_screenshot_bytes(
            png_bytes, corner=corner, title=title, tags=["screenshot", f"{corner}-edge"]
        )
        return item.title
    payload = json.dumps(
        {
            "kind": "screenshot",
            "corner": corner,
            "title": title,
            "image_base64": base64.b64encode(png_bytes).decode("ascii"),
            "tags": ["screenshot", f"{corner}-edge"],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/items",
        data=payload,
        headers={"Content-Type": "application/json", **auth_headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            saved_title = data.get("item", {}).get("title", "Screenshot")
        try:
            eat_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/eat",
                data=json.dumps(
                    {
                        "side": "right" if corner == "right" else "left",
                        "kind": "screenshot",
                        "title": saved_title,
                        "y": y,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", **auth_headers},
                method="POST",
            )
            urllib.request.urlopen(eat_req, timeout=1.0).close()
        except Exception:
            pass
        return saved_title
    except Exception:
        store = StashStore()
        item = store.save_screenshot_bytes(
            png_bytes, corner=corner, title=title, tags=["screenshot", f"{corner}-edge"]
        )
        return item.title


def save_clipboard_to_stash() -> Optional[str]:
    """Read Wayland clipboard via wl-paste and save image or link/note."""
    try:
        types_out = subprocess.check_output(
            ["wl-paste", "--list-types"], stderr=subprocess.DEVNULL, timeout=1.5
        ).decode("utf-8", errors="ignore")
        types = {ln.strip() for ln in types_out.splitlines()}
        port = int(os.environ.get("STASH_PORT", str(DEFAULT_PORT)))
        if "image/png" in types:
            raw = subprocess.check_output(["wl-paste", "--type", "image/png"], timeout=2)
            return publish_or_save_screenshot(raw, corner="clipboard", title="Clipboard Image")
        text = subprocess.check_output(["wl-paste", "--no-newline"], timeout=1.5).decode("utf-8", errors="replace").strip()
        if not text:
            return None
        auth_headers = build_auth_headers()
        if not auth_headers:
            saved = StashStore().ingest_dropped_payload(text=text, corner="clipboard")
            return saved[0].title if saved else None
        payload = json.dumps({"text": text, "corner": "clipboard"}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/items",
            data=payload,
            headers={"Content-Type": "application/json", **auth_headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("item", {}).get("title", "Clipboard Item")
        except Exception:
            saved = StashStore().ingest_dropped_payload(text=text, corner="clipboard")
            return saved[0].title if saved else None
    except Exception:
        return None


def copy_png_to_clipboard(png_bytes: bytes) -> None:
    try:
        proc = subprocess.Popen(
            ["wl-copy", "--type", "image/png"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.stdin:
            proc.stdin.write(png_bytes)
            proc.stdin.close()
    except Exception:
        pass


def notify(title: str, body: str) -> None:
    try:
        subprocess.Popen(
            ["notify-send", "-a", "Stash", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


class SwipeOverlayWindow(Gtk.Window):
    def __init__(
        self,
        app: Gtk.Application,
        freeze_path: Optional[Path],
        active_win: Optional[Rect],
    ) -> None:
        super().__init__(application=app)
        self.freeze_path = freeze_path
        self.active_win = active_win
        self.pixbuf: Optional[GdkPixbuf.Pixbuf] = None
        if freeze_path and freeze_path.exists():
            self.pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(freeze_path))

        self.dragging = False
        self.start_x = 0.0
        self.start_y = 0.0
        self.cur_x = 0.0
        self.cur_y = 0.0

        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_exclusive_zone(self, -1)
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.EXCLUSIVE)
        for edge in (
            Gtk4LayerShell.Edge.TOP,
            Gtk4LayerShell.Edge.BOTTOM,
            Gtk4LayerShell.Edge.LEFT,
            Gtk4LayerShell.Edge.RIGHT,
        ):
            Gtk4LayerShell.set_anchor(self, edge, True)

        overlay = Gtk.Overlay()
        self.area = Gtk.DrawingArea()
        self.area.set_hexpand(True)
        self.area.set_vexpand(True)
        self.area.set_draw_func(self._on_draw)
        overlay.set_child(self.area)

        # Top quick-action bar
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_halign(Gtk.Align.CENTER)
        bar.set_valign(Gtk.Align.START)
        bar.set_margin_top(18)

        hint_lbl = Gtk.Label(
            label="Drag anywhere & swipe to Left/Right edge to Stash  |  Esc to cancel"
        )
        bar.append(hint_lbl)

        clip_btn = Gtk.Button(label="Stash Clipboard")
        clip_btn.connect("clicked", self._on_clipboard_btn)
        bar.append(clip_btn)

        full_btn = Gtk.Button(label="Full Screen")
        full_btn.connect("clicked", self._on_fullscreen_btn)
        bar.append(full_btn)

        board_btn = Gtk.Button(label="Open Board")
        board_btn.connect("clicked", self._on_board_btn)
        bar.append(board_btn)

        overlay.add_overlay(bar)
        self.set_child(overlay)

        # Mouse drag controller
        drag = Gtk.GestureDrag.new()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.area.add_controller(drag)

        # Right-click cancels
        rclick = Gtk.GestureClick.new()
        rclick.set_button(3)
        rclick.connect("pressed", lambda *_: self._finish())
        self.area.add_controller(rclick)

        # Esc cancels
        key_ctrl = Gtk.EventControllerKey.new()
        key_ctrl.connect("key-pressed", self._on_key)
        self.add_controller(key_ctrl)

    def _on_key(self, _ctrl, keyval: int, _keycode: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            self._finish()
            return True
        return False

    def _on_clipboard_btn(self, _btn) -> None:
        title = save_clipboard_to_stash()
        if title:
            notify("Stashed from Clipboard", title)
        self._finish()

    def _on_fullscreen_btn(self, _btn) -> None:
        w = max(1, self.area.get_width())
        h = max(1, self.area.get_height())
        self._capture_and_save(GestureDecision("fullscreen", "swipe", Rect(0, 0, w, h), "Full Screen"))
        self._finish()

    def _on_board_btn(self, _btn) -> None:
        app_script = Path(__file__).resolve().parent / "stash_app.py"
        subprocess.Popen(
            [sys.executable, str(app_script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._finish()

    def _on_drag_begin(self, _gesture, x: float, y: float) -> None:
        self.dragging = True
        self.start_x = x
        self.start_y = y
        self.cur_x = x
        self.cur_y = y
        self.area.queue_draw()

    def _on_drag_update(self, _gesture, dx: float, dy: float) -> None:
        self.cur_x = self.start_x + dx
        self.cur_y = self.start_y + dy
        self.area.queue_draw()

    def _on_drag_end(self, _gesture, dx: float, dy: float) -> None:
        self.dragging = False
        self.cur_x = self.start_x + dx
        self.cur_y = self.start_y + dy
        w = max(1, self.area.get_width())
        h = max(1, self.area.get_height())
        decision = classify_swipe_gesture(
            self.start_x, self.start_y, self.cur_x, self.cur_y, w, h, self.active_win
        )
        if decision.mode != "cancel":
            self._capture_and_save(decision)
        self._finish()

    def _capture_and_save(self, decision: GestureDecision) -> None:
        if not self.pixbuf or not decision.rect:
            return
        pb_w = self.pixbuf.get_width()
        pb_h = self.pixbuf.get_height()
        area_w = max(1, self.area.get_width())
        area_h = max(1, self.area.get_height())
        sx = pb_w / area_w
        sy = pb_h / area_h
        r = clamp_rect(
            Rect(
                int(decision.rect.x * sx),
                int(decision.rect.y * sy),
                int(decision.rect.w * sx),
                int(decision.rect.h * sy),
            ),
            pb_w,
            pb_h,
        )
        sub = self.pixbuf.new_subpixbuf(r.x, r.y, r.w, r.h)
        ok, buf = sub.save_to_bufferv("png", [], [])
        if not ok:
            return
        png_bytes = bytes(buf)
        copy_png_to_clipboard(png_bytes)
        saved_title = publish_or_save_screenshot(png_bytes, corner=decision.edge, y=self.cur_y)
        notify("Stashed Screenshot", f"{saved_title} ({decision.label})")

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        if self.pixbuf:
            cr.save()
            sx = width / max(1, self.pixbuf.get_width())
            sy = height / max(1, self.pixbuf.get_height())
            cr.scale(sx, sy)
            Gdk.cairo_set_source_pixbuf(cr, self.pixbuf, 0, 0)
            cr.paint()
            cr.restore()

        # Subtle dark scrim
        cr.set_source_rgba(0.05, 0.05, 0.07, 0.28)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        # Glowing left & right target edges
        edge_w = width * EDGE_RATIO
        in_left = self.dragging and self.cur_x <= edge_w
        in_right = self.dragging and self.cur_x >= width - edge_w

        cr.set_source_rgba(0.23, 0.51, 0.96, 0.28 if in_left else 0.10)
        cr.rectangle(0, 0, edge_w, height)
        cr.fill()

        cr.set_source_rgba(0.23, 0.51, 0.96, 0.28 if in_right else 0.10)
        cr.rectangle(width - edge_w, 0, edge_w, height)
        cr.fill()

        if not self.dragging:
            return

        decision = classify_swipe_gesture(
            self.start_x, self.start_y, self.cur_x, self.cur_y, width, height, self.active_win
        )

        # Draw target highlight
        if decision.rect and decision.mode in ("region", "window", "fullscreen"):
            r = decision.rect
            cr.set_source_rgba(0.23, 0.51, 0.96, 0.18)
            cr.rectangle(r.x, r.y, r.w, r.h)
            cr.fill()
            cr.set_source_rgba(0.38, 0.65, 0.98, 0.95)
            cr.set_line_width(2.5)
            cr.rectangle(r.x, r.y, r.w, r.h)
            cr.stroke()

        # Draw swipe trail line
        cr.set_source_rgba(0.55, 0.78, 1.0, 0.9)
        cr.set_line_width(3.0)
        cr.move_to(self.start_x, self.start_y)
        cr.line_to(self.cur_x, self.cur_y)
        cr.stroke()

        # Live label badge near cursor
        cr.select_font_face("Sans", 0, 1)
        cr.set_font_size(14)
        ext = cr.text_extents(decision.label)
        bx = min(max(12, self.cur_x + 16), width - ext.width - 36)
        by = min(max(36, self.cur_y - 16), height - 24)
        cr.set_source_rgba(0.09, 0.09, 0.11, 0.92)
        cr.rectangle(bx - 10, by - ext.height - 8, ext.width + 20, ext.height + 16)
        cr.fill()
        cr.set_source_rgba(0.95, 0.95, 0.97, 1.0)
        cr.move_to(bx, by)
        cr.show_text(decision.label)

    def _finish(self) -> None:
        if self.freeze_path:
            self.freeze_path.unlink(missing_ok=True)
        app = self.get_application()
        self.close()
        if app:
            app.quit()


class SwipeApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="dev.stash.Swipe", flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.win: Optional[SwipeOverlayWindow] = None

    def do_activate(self) -> None:
        if self.win:
            return
        mon_name, mx, my = query_focused_monitor_name()
        freeze = capture_screen_freeze(mon_name)
        active_win = query_active_window_rect(mx, my)
        self.win = SwipeOverlayWindow(self, freeze, active_win)
        self.win.present()


def main() -> int:
    app = SwipeApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())

"""Wayland Edge Drop Pockets + Animated Eating Character + Local Workspace Daemon for Stash."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

# Must preload libgtk4-layer-shell before libwayland-client is loaded by GTK4.
try:
    ctypes.CDLL("libgtk4-layer-shell.so", mode=ctypes.RTLD_GLOBAL)
except OSError:
    pass

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Gtk4LayerShell

from stash_critter import CritterAnimator
from stash_store import IMAGE_EXTS, StashItem, StashStore
from stash_tray import StashTrayIcon
from stash_web import DEFAULT_PORT, EventBus, start_web_server

CSS = """
window.stash-edge-window,
window.stash-edge-window:drop(active),
window.stash-edge-window *,
window.stash-edge-window *:drop(active),
.edge-canvas,
.edge-canvas:drop(active),
.edge-canvas:focus,
.edge-canvas:focus-visible {
  background: transparent;
  background-color: transparent;
  border: none;
  border-width: 0;
  border-color: transparent;
  outline: none;
  outline-style: none;
  outline-width: 0;
  outline-color: transparent;
  box-shadow: none;
}

window.stash-toast-win {
  background: transparent;
}

.stash-toast {
  background: rgba(24, 24, 27, 0.95);
  color: #f4f4f5;
  border: 1px solid rgba(96, 165, 250, 0.5);
  border-radius: 12px;
  padding: 10px 16px;
  font-size: 13px;
  font-weight: 600;
  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.5);
}

.stash-toast-sub {
  color: #a1a1aa;
  font-size: 11.5px;
  font-weight: 400;
}
"""

IDLE_WIDTH = 6
ACTIVE_WIDTH = 220
CORNER_IDLE_W = 140
CORNER_IDLE_H = 6
CORNER_ACTIVE_W = 240
CORNER_ACTIVE_H = 170

DROP_MIMES = [
    "text/x-moz-url",
    "text/uri-list",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "text/plain;charset=utf-8",
    "text/plain",
    "UTF8_STRING",
    "text/html",
]


def _pick_drag_action(drop: Gdk.Drop) -> Gdk.DragAction:
    actions = drop.get_actions()
    for candidate in (
        Gdk.DragAction.COPY,
        Gdk.DragAction.MOVE,
        Gdk.DragAction.LINK,
    ):
        if actions & candidate:
            return candidate
    return Gdk.DragAction.MOVE


def open_workspace_ui(_port: int = DEFAULT_PORT) -> None:
    app_script = Path(__file__).resolve().parent / "stash_app.py"
    try:
        subprocess.Popen(
            [sys.executable, str(app_script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


class ToastOverlay(Gtk.Window):
    """Floating notification pill shown when an item is stashed."""

    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app)
        self.add_css_class("stash-toast-win")
        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_exclusive_zone(self, -1)
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.NONE)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.BOTTOM, True)
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.BOTTOM, 28)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("stash-toast")
        self.title_lbl = Gtk.Label(label="Saved to Stash")
        self.title_lbl.set_xalign(0)
        self.sub_lbl = Gtk.Label(label="")
        self.sub_lbl.set_xalign(0)
        self.sub_lbl.add_css_class("stash-toast-sub")
        box.append(self.title_lbl)
        box.append(self.sub_lbl)
        self.set_child(box)

        click = Gtk.GestureClick.new()
        click.connect("pressed", lambda *_: open_workspace_ui())
        box.add_controller(click)

        self._hide_source: Optional[int] = None

    def show_message(self, title: str, subtitle: str = "") -> None:
        self.title_lbl.set_text(title)
        self.sub_lbl.set_text(subtitle[:64] + ("..." if len(subtitle) > 64 else ""))
        self.sub_lbl.set_visible(bool(subtitle))
        self.present()
        if self._hide_source:
            GLib.source_remove(self._hide_source)
        self._hide_source = GLib.timeout_add(2400, self._hide_cb)

    def _hide_cb(self) -> bool:
        self._hide_source = None
        self.set_visible(False)
        return False


class EdgePocketWindow(Gtk.Window):
    """Screen edge or top-corner drop target with animated eating anime character."""

    def __init__(
        self,
        app: Gtk.Application,
        side: str,
        monitor: Optional[Gdk.Monitor],
        store: StashStore,
        bus: EventBus,
        toast: ToastOverlay,
        is_top_corner: bool = False,
    ) -> None:
        super().__init__(application=app)
        self.side = side
        self.is_top_corner = is_top_corner
        self.corner_label = f"top-{side}" if is_top_corner else side
        self.store = store
        self.bus = bus
        self.toast = toast
        self.critter = CritterAnimator(side)
        self._anim_source: Optional[int] = None
        self._drag_watchdog: Optional[int] = None
        self._drag_active = False

        self.add_css_class("stash-edge-window")
        Gtk4LayerShell.init_for_window(self)
        if monitor is not None:
            Gtk4LayerShell.set_monitor(self, monitor)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_exclusive_zone(self, -1)
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.NONE)

        edge = (
            Gtk4LayerShell.Edge.LEFT
            if side == "left"
            else Gtk4LayerShell.Edge.RIGHT
        )
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(self, edge, True)
        if is_top_corner:
            Gtk4LayerShell.set_margin(self, edge, IDLE_WIDTH)
            self.set_default_size(CORNER_IDLE_W, CORNER_IDLE_H)
        else:
            Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.BOTTOM, True)
            self.set_default_size(IDLE_WIDTH, -1)

        self.canvas = Gtk.DrawingArea()
        self.canvas.add_css_class("edge-canvas")
        self.canvas.set_vexpand(True)
        self.canvas.set_hexpand(True)
        self.canvas.set_draw_func(self._on_draw)
        self.set_child(self.canvas)

        # Async DropTarget accepts ALL browser/OS drag actions (COPY | MOVE | LINK) and raw MIMEs
        formats = Gdk.ContentFormats.new(DROP_MIMES)
        drop_target = Gtk.DropTargetAsync.new(
            formats,
            Gdk.DragAction.COPY | Gdk.DragAction.MOVE | Gdk.DragAction.LINK,
        )
        drop_target.connect("accept", self._on_drag_accept)
        drop_target.connect("drag-enter", self._on_drag_enter)
        drop_target.connect("drag-motion", self._on_drag_motion)
        drop_target.connect("drag-leave", self._on_drag_leave)
        drop_target.connect("drop", self._on_drop)
        self.canvas.add_controller(drop_target)

        # Click full-edge strip directly to open workspace (left) or swipe-capture (right)
        if not is_top_corner:
            click = Gtk.GestureClick.new()
            click.set_button(0)
            click.connect("pressed", self._on_click)
            self.canvas.add_controller(click)

    def _set_expanded(self, expanded: bool) -> None:
        if self.is_top_corner:
            if expanded:
                self.set_default_size(CORNER_ACTIVE_W, CORNER_ACTIVE_H)
            else:
                self.set_default_size(CORNER_IDLE_W, CORNER_IDLE_H)
        else:
            self.set_default_size(ACTIVE_WIDTH if expanded else IDLE_WIDTH, -1)

    def _reset_drag_watchdog(self) -> None:
        if self._drag_watchdog is not None:
            GLib.source_remove(self._drag_watchdog)
        self._drag_watchdog = GLib.timeout_add(4000, self._on_drag_watchdog)

    def _clear_drag_watchdog(self) -> None:
        if self._drag_watchdog is not None:
            GLib.source_remove(self._drag_watchdog)
            self._drag_watchdog = None

    def _on_drag_watchdog(self) -> bool:
        self._drag_watchdog = None
        if self._drag_active and self.critter.state != "eating":
            self._drag_active = False
            self.critter.set_idle()
            self._set_expanded(False)
            self._ensure_animating()
        return False

    def _ensure_animating(self) -> None:
        if self._anim_source is None:
            self._anim_source = GLib.timeout_add(16, self._tick_anim)

    def _tick_anim(self) -> bool:
        still_going = self.critter.step()
        self.canvas.queue_draw()
        if not still_going and self.critter.state == "idle":
            self._anim_source = None
            if not self._drag_active:
                self._set_expanded(False)
            return False
        return True

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        self.critter.draw(cr, width, height)

    def _on_drag_accept(self, _dt, drop: Gdk.Drop) -> bool:
        mimes = drop.get_formats().get_mime_types()
        print(f"[stash:{self.corner_label}] drag accept formats={mimes} actions={drop.get_actions()}", flush=True)
        return True

    def _on_drag_enter(self, _dt, drop: Gdk.Drop, _x: float, y: float) -> Gdk.DragAction:
        self._drag_active = True
        self._reset_drag_watchdog()
        self._set_expanded(True)
        self.critter.set_hungry(68.0 if self.is_top_corner else y)
        self._ensure_animating()
        return _pick_drag_action(drop)

    def _on_drag_motion(self, _dt, drop: Gdk.Drop, _x: float, y: float) -> Gdk.DragAction:
        self._drag_active = True
        self._reset_drag_watchdog()
        self.critter.set_hungry(68.0 if self.is_top_corner else y)
        self._ensure_animating()
        return _pick_drag_action(drop)

    def _on_drag_leave(self, _dt, _drop: Gdk.Drop) -> None:
        self._drag_active = False
        self._clear_drag_watchdog()
        if self.critter.state != "eating":
            self.critter.set_idle()
            self._set_expanded(False)
            self._ensure_animating()

    def _on_click(self, gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float) -> None:
        if self._drag_active or self.critter.state == "eating":
            return
        btn = gesture.get_current_button()
        if btn == 1:
            open_workspace_ui()
        elif btn == 3:
            swipe_script = Path(__file__).resolve().parent / "stash_swipe.py"
            subprocess.Popen(
                [sys.executable, str(swipe_script)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def play_eat_animation(self, kind: str, title: str, y: Optional[float] = None) -> None:
        """Play the edge eating animation (used both on drop and on swipe-to-edge)."""
        if self.is_top_corner:
            drop_y = 68.0
        else:
            h = max(240, self.get_height() or 900)
            drop_y = float(y) if y is not None else (h * 0.5)
        self._set_expanded(True)

        def after_eat() -> None:
            if not self._drag_active:
                self._set_expanded(False)

        self.critter.trigger_eat(drop_y, kind=kind, label=title, on_done=after_eat)
        self._ensure_animating()

    def _on_drop(self, _dt, drop: Gdk.Drop, _x: float, y: float) -> bool:
        self._drag_active = False
        self._clear_drag_watchdog()
        offered = drop.get_formats().get_mime_types()
        ordered = [m for m in DROP_MIMES if m in offered] + [
            m for m in offered if m not in DROP_MIMES
        ]
        if not ordered:
            ordered = DROP_MIMES

        action = _pick_drag_action(drop)
        cancellable = Gio.Cancellable.new()
        timeout_id = {"id": None, "done": False}

        def cancel_stuck_read() -> bool:
            timeout_id["id"] = None
            if not timeout_id["done"]:
                print(f"[stash:{self.side}] DND read timed out, cancelling", flush=True)
                cancellable.cancel()
                self._collapse_idle()
            return False

        timeout_id["id"] = GLib.timeout_add(2000, cancel_stuck_read)

        print(f"[stash:{self.side}] drop y={y:.1f} ordered={ordered}", flush=True)

        def finish_payload(chosen_mime: str, raw: bytes) -> None:
            if timeout_id["id"] is not None:
                GLib.source_remove(timeout_id["id"])
                timeout_id["id"] = None
            timeout_id["done"] = True
            print(
                f"[stash:{self.side}] read {len(raw)} bytes as {chosen_mime}",
                flush=True,
            )

            def on_enriched(updated: StashItem) -> None:
                GLib.idle_add(self.bus.publish, "item_updated", updated.to_dict())

            saved = self.store.ingest_mime_bytes(
                chosen_mime or "text/plain",
                raw,
                corner=self.corner_label,
                on_enriched=on_enriched,
            )
            if not saved:
                self._collapse_idle()
                return

            for item in saved:
                self.bus.publish("item_created", item.to_dict())

            first = saved[0]
            self.play_eat_animation(first.kind, first.title, y=y)
            label_map = {
                "photo": "Photo",
                "screenshot": "Screenshot",
                "link": "Link",
                "note": "Note",
                "file": "File",
            }
            kind_label = label_map.get(first.kind, "Item")
            if len(saved) > 1:
                self.toast.show_message(
                    f"Nom! Stashed {len(saved)} items", f"Saved to {self.store.vault_dir}"
                )
            else:
                self.toast.show_message(f"Nom! Stashed {kind_label}", first.title)

        def on_open_stream(src_drop: Gdk.Drop, res: Gio.AsyncResult) -> None:
            try:
                stream, chosen_mime = src_drop.read_finish(res)
            except Exception as exc:
                print(f"[stash:{self.side}] read_finish error: {exc}", flush=True)
                if timeout_id["id"] is not None:
                    GLib.source_remove(timeout_id["id"])
                    timeout_id["id"] = None
                timeout_id["done"] = True
                try:
                    src_drop.finish(0)
                except Exception:
                    pass
                self._collapse_idle()
                return

            chunks: list[bytes] = []

            def read_next_chunk() -> None:
                stream.read_bytes_async(
                    65536, GLib.PRIORITY_DEFAULT, cancellable, on_chunk
                )

            def on_chunk(s: Gio.InputStream, chunk_res: Gio.AsyncResult) -> None:
                try:
                    gbytes = s.read_bytes_finish(chunk_res)
                except Exception as exc:
                    print(f"[stash:{self.side}] chunk error: {exc}", flush=True)
                    if timeout_id["id"] is not None:
                        GLib.source_remove(timeout_id["id"])
                        timeout_id["id"] = None
                    timeout_id["done"] = True
                    try:
                        s.close(None)
                    except Exception:
                        pass
                    try:
                        src_drop.finish(0)
                    except Exception:
                        pass
                    self._collapse_idle()
                    return

                data = gbytes.get_data()
                if data:
                    chunks.append(bytes(data))
                    read_next_chunk()
                else:
                    try:
                        s.close(None)
                    except Exception:
                        pass
                    try:
                        src_drop.finish(action)
                    except Exception:
                        pass
                    finish_payload(chosen_mime or "text/plain", b"".join(chunks))

            read_next_chunk()

        drop.read_async(ordered, GLib.PRIORITY_DEFAULT, cancellable, on_open_stream)
        return True

    def _collapse_idle(self) -> None:
        self._drag_active = False
        self.critter.set_idle()
        self._set_expanded(False)
        self._ensure_animating()


class StashDaemonApp(Gtk.Application):
    def __init__(self, port: int = DEFAULT_PORT) -> None:
        super().__init__(
            application_id="dev.stash.Daemon", flags=Gio.ApplicationFlags.FLAGS_NONE
        )
        self.port = port
        self.store = StashStore()
        self.bus = EventBus()
        self.windows: list[EdgePocketWindow] = []
        self.toast: Optional[ToastOverlay] = None
        self._file_monitors: list[Gio.FileMonitor] = []
        self._pending_imports: dict[str, int] = {}
        self.tray: Optional[StashTrayIcon] = None

    def _start_screenshot_watcher(self) -> None:
        pics_dir = Path.home() / "Pictures"
        shots_dir = pics_dir / "Screenshots"

        def import_one(p: Path, show_toast: bool) -> None:
            item = self.store.import_screenshot_file(p, corner="screenshot")
            if item:
                self.bus.publish("item_created", item.to_dict())
                if show_toast and self.toast:
                    self.toast.show_message("Stashed Screenshot", item.title)

        # Import existing screenshots from ~/Pictures/Screenshots and ~/Pictures/screenshot-*
        if shots_dir.exists():
            for p in sorted(shots_dir.iterdir()):
                if p.suffix.lower() in IMAGE_EXTS:
                    import_one(p, show_toast=False)
        if pics_dir.exists():
            for p in sorted(pics_dir.glob("screenshot-*")):
                if p.suffix.lower() in IMAGE_EXTS:
                    import_one(p, show_toast=False)

        def schedule_import(path_str: str) -> None:
            if path_str in self._pending_imports:
                GLib.source_remove(self._pending_imports[path_str])

            def run_cb() -> bool:
                self._pending_imports.pop(path_str, None)
                import_one(Path(path_str), show_toast=True)
                return False

            self._pending_imports[path_str] = GLib.timeout_add(250, run_cb)

        def on_changed(_mon, gfile: Gio.File, _other, event: Gio.FileMonitorEvent, require_prefix: bool) -> None:
            if event not in (
                Gio.FileMonitorEvent.CREATED,
                Gio.FileMonitorEvent.CHANGES_DONE_HINT,
            ):
                return
            path_str = gfile.get_path()
            if not path_str:
                return
            p = Path(path_str)
            if p.suffix.lower() not in IMAGE_EXTS:
                return
            if require_prefix and not p.name.lower().startswith("screenshot"):
                return
            schedule_import(path_str)

        for folder, req_prefix in ((shots_dir, False), (pics_dir, True)):
            if folder.exists():
                mon = Gio.File.new_for_path(str(folder)).monitor_directory(
                    Gio.FileMonitorFlags.NONE, None
                )
                mon.connect("changed", on_changed, req_prefix)
                self._file_monitors.append(mon)

    def _handle_remote_eat(
        self, side: str, kind: str, title: str, y: Optional[float]
    ) -> None:
        target_side = "right" if side == "right" else "left"
        prefer_top = y is not None and y < 70.0

        def trigger() -> bool:
            for w in self.windows:
                if w.side == target_side and w.is_top_corner == prefer_top:
                    w.play_eat_animation(kind, title, y=y)
                    break
            return False

        GLib.idle_add(trigger)

    def do_activate(self) -> None:
        if self.windows:
            return

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )

        start_web_server(
            self.store,
            self.bus,
            port=self.port,
            on_eat=self._handle_remote_eat,
        )
        self.toast = ToastOverlay(self)
        self._start_screenshot_watcher()
        if os.environ.get("STASH_TRAY") == "1":
            icon_dir = str(Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps")
            self.tray = StashTrayIcon(
                on_activate=open_workspace_ui,
                on_secondary=lambda: subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve().parent / "stash_swipe.py")],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ),
                icon_theme_path=icon_dir,
            )
            self.tray.start()

        monitors = display.get_monitors() if display else None
        n = monitors.get_n_items() if monitors else 0
        if n > 0:
            for i in range(n):
                mon = monitors.get_item(i)
                for side in ("left", "right"):
                    for top_corner in (False, True):
                        w = EdgePocketWindow(
                            self,
                            side,
                            mon,
                            self.store,
                            self.bus,
                            self.toast,
                            is_top_corner=top_corner,
                        )
                        w.present()
                        self.windows.append(w)
        else:
            for side in ("left", "right"):
                for top_corner in (False, True):
                    w = EdgePocketWindow(
                        self,
                        side,
                        None,
                        self.store,
                        self.bus,
                        self.toast,
                        is_top_corner=top_corner,
                    )
                    w.present()
                    self.windows.append(w)


def main() -> int:
    port = int(os.environ.get("STASH_PORT", str(DEFAULT_PORT)))
    app = StashDaemonApp(port=port)
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())

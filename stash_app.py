"""Standalone Native GTK4 Desktop GUI for Stash (Obsidian + Notion hybrid)."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from stash_store import StashItem, StashStore
from stash_web import DEFAULT_PORT, build_auth_headers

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

KIND_COLORS = {
    "screenshot": (0.36, 0.62, 0.98),
    "photo": (0.96, 0.45, 0.70),
    "link": (0.22, 0.82, 0.60),
    "note": (0.98, 0.76, 0.24),
    "file": (0.68, 0.54, 0.98),
}

APP_CSS = """
window.stash-app {
  background-color: #191919;
  color: #ebebea;
}

.sidebar {
  background-color: #202020;
  border-right: 1px solid #2f2f2f;
}

.brand-title {
  font-size: 17px;
  font-weight: 700;
  color: #f4f4f5;
}

.section-label {
  font-size: 11px;
  font-weight: 700;
  color: #71717a;
  letter-spacing: 0.06em;
}

.nav-row {
  border-radius: 6px;
  padding: 5px 8px;
}

.nav-row:selected, .nav-row.active-nav {
  background-color: #2c2c2c;
}

.count-pill {
  background-color: rgba(255, 255, 255, 0.07);
  color: #a1a1aa;
  border-radius: 99px;
  padding: 1px 7px;
  font-size: 11px;
}

.topbar {
  background-color: #191919;
  border-bottom: 1px solid #2f2f2f;
  padding: 10px 14px;
}

.stash-card {
  background-color: #242424;
  border: 1px solid #313131;
  border-radius: 10px;
  padding: 10px;
}

.stash-card:hover {
  border-color: #52525b;
  background-color: #292929;
}

.stash-card.selected-card {
  border-color: #3b82f6;
  background-color: #272d38;
}

.card-title {
  font-weight: 600;
  font-size: 13.5px;
  color: #f4f4f5;
}

.card-sub {
  font-size: 12px;
  color: #a1a1aa;
}

.card-url {
  font-size: 11.5px;
  color: #60a5fa;
}

.badge {
  border-radius: 5px;
  padding: 1px 7px;
  font-size: 10.5px;
  font-weight: 700;
}
.badge-screenshot { background-color: rgba(59,130,246,0.18); color: #93c5fd; }
.badge-photo { background-color: rgba(244,114,182,0.18); color: #f9a8d4; }
.badge-link { background-color: rgba(52,211,153,0.18); color: #6ee7b7; }
.badge-note { background-color: rgba(251,191,36,0.18); color: #fcd34d; }
.badge-file { background-color: rgba(167,139,250,0.18); color: #c4b5fd; }

.tag-chip {
  background-color: rgba(255, 255, 255, 0.08);
  color: #d4d4d8;
  border-radius: 5px;
  padding: 2px 7px;
  font-size: 11px;
}

.inspector {
  background-color: #1e1e1e;
  border-left: 1px solid #2f2f2f;
}

.title-entry {
  font-size: 19px;
  font-weight: 700;
  background: transparent;
  border: none;
  color: #f4f4f5;
}

.note-editor {
  background-color: #161618;
  color: #e4e4e7;
  border: 1px solid #2f2f2f;
  border-radius: 8px;
  padding: 8px;
  font-family: monospace;
  font-size: 13px;
}

.primary-btn {
  background-color: #3b82f6;
  color: #ffffff;
  border-radius: 7px;
  font-weight: 600;
}

.danger-btn {
  background-color: rgba(239, 68, 68, 0.16);
  color: #fca5a5;
  border: 1px solid rgba(239, 68, 68, 0.35);
  border-radius: 7px;
}

.drop-highlight {
  border: 2px dashed #60a5fa;
}
"""


class GraphNode:
    def __init__(self, item: StashItem, x: float, y: float) -> None:
        self.item = item
        self.x = x
        self.y = y
        self.vx = 0.0
        self.vy = 0.0


class ObsidianGraphView(Gtk.DrawingArea):
    """Interactive Obsidian-style force/radial node graph connecting stashed items."""

    def __init__(self, on_select_item) -> None:
        super().__init__()
        self.on_select_item = on_select_item
        self.nodes: list[GraphNode] = []
        self.edges: list[tuple[int, int]] = []
        self.selected_id: Optional[str] = None
        self.hover_idx: Optional[int] = None
        self.drag_idx: Optional[int] = None
        self._drag_moved = False
        self._last_size = (800, 600)

        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_draw_func(self._on_draw)

        motion = Gtk.EventControllerMotion.new()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

        drag = Gtk.GestureDrag.new()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.add_controller(drag)

        self._anim_id = GLib.timeout_add(33, self._step_physics)

    def set_items(self, items: list[StashItem], selected_id: Optional[str]) -> None:
        self.selected_id = selected_id
        old_pos = {n.item.id: (n.x, n.y) for n in self.nodes}
        w = max(400, self.get_width() or self._last_size[0])
        h = max(300, self.get_height() or self._last_size[1])
        cx, cy = w * 0.5, h * 0.5

        new_nodes: list[GraphNode] = []
        count = max(1, len(items))
        for i, it in enumerate(items):
            if it.id in old_pos:
                nx, ny = old_pos[it.id]
            else:
                angle = (i / count) * math.tau
                radius = min(w, h) * 0.30 * (0.65 + 0.35 * ((i % 3) / 2.0))
                nx = cx + math.cos(angle) * radius
                ny = cy + math.sin(angle) * radius
            new_nodes.append(GraphNode(it, nx, ny))

        self.nodes = new_nodes
        self.edges = self._compute_edges(new_nodes)
        self.queue_draw()

    @staticmethod
    def _compute_edges(nodes: list[GraphNode]) -> list[tuple[int, int]]:
        edges: list[tuple[int, int]] = []
        n = len(nodes)
        for i in range(n):
            tags_i = {t.lower() for t in nodes[i].item.tags}
            for j in range(i + 1, n):
                tags_j = {t.lower() for t in nodes[j].item.tags}
                shared = tags_i & tags_j
                if shared or (
                    nodes[i].item.kind == nodes[j].item.kind and len(nodes) <= 18
                ):
                    edges.append((i, j))
        return edges

    def _hit_test(self, x: float, y: float) -> Optional[int]:
        for i in range(len(self.nodes) - 1, -1, -1):
            n = self.nodes[i]
            r = 20.0 if n.item.pinned else 15.0
            if math.hypot(x - n.x, y - n.y) <= r + 6.0:
                return i
        return None

    def _on_motion(self, _ctrl, x: float, y: float) -> None:
        idx = self._hit_test(x, y)
        if idx != self.hover_idx:
            self.hover_idx = idx
            self.queue_draw()

    def _on_leave(self, _ctrl) -> None:
        self.hover_idx = None
        self.queue_draw()

    def _on_drag_begin(self, _g, x: float, y: float) -> None:
        self.drag_idx = self._hit_test(x, y)
        self._drag_moved = False

    def _on_drag_update(self, gesture, dx: float, dy: float) -> None:
        if self.drag_idx is None or self.drag_idx >= len(self.nodes):
            return
        if abs(dx) > 4 or abs(dy) > 4:
            self._drag_moved = True
        ok, sx, sy = gesture.get_start_point()
        if ok:
            self.nodes[self.drag_idx].x = sx + dx
            self.nodes[self.drag_idx].y = sy + dy
            self.nodes[self.drag_idx].vx = 0.0
            self.nodes[self.drag_idx].vy = 0.0
            self.queue_draw()

    def _on_drag_end(self, _g, _dx: float, _dy: float) -> None:
        if self.drag_idx is not None and self.drag_idx < len(self.nodes) and not self._drag_moved:
            item = self.nodes[self.drag_idx].item
            self.selected_id = item.id
            self.on_select_item(item)
        self.drag_idx = None
        self.queue_draw()

    def _step_physics(self) -> bool:
        if not self.get_mapped() or len(self.nodes) < 2:
            return True
        w = max(300, self.get_width() or 800)
        h = max(240, self.get_height() or 600)
        cx, cy = w * 0.5, h * 0.5

        n = len(self.nodes)
        for i in range(n):
            if i == self.drag_idx:
                continue
            ni = self.nodes[i]
            # Gentle gravity toward center
            ni.vx += (cx - ni.x) * 0.0025
            ni.vy += (cy - ni.y) * 0.0025
            # Node repulsion
            for j in range(i + 1, n):
                nj = self.nodes[j]
                dx = ni.x - nj.x
                dy = ni.y - nj.y
                d2 = max(16.0, dx * dx + dy * dy)
                if d2 < 24000.0:
                    f = 180.0 / d2
                    fx, fy = dx * f, dy * f
                    ni.vx += fx
                    ni.vy += fy
                    if j != self.drag_idx:
                        nj.vx -= fx
                        nj.vy -= fy

        # Spring attraction along edges
        for i, j in self.edges:
            ni, nj = self.nodes[i], self.nodes[j]
            dx = nj.x - ni.x
            dy = nj.y - ni.y
            dist = max(1.0, math.hypot(dx, dy))
            target = 115.0
            pull = (dist - target) * 0.0045
            fx, fy = (dx / dist) * pull, (dy / dist) * pull
            if i != self.drag_idx:
                ni.vx += fx
                ni.vy += fy
            if j != self.drag_idx:
                nj.vx -= fx
                nj.vy -= fy

        moved = False
        for i, node in enumerate(self.nodes):
            if i == self.drag_idx:
                continue
            node.vx *= 0.82
            node.vy *= 0.82
            if abs(node.vx) > 0.05 or abs(node.vy) > 0.05:
                node.x = max(36.0, min(w - 36.0, node.x + node.vx))
                node.y = max(36.0, min(h - 36.0, node.y + node.vy))
                moved = True
        if moved:
            self.queue_draw()
        return True

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        self._last_size = (width, height)
        cr.set_source_rgb(0.09, 0.09, 0.10)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        # Subtle Obsidian-style dot grid
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.04)
        for gx in range(24, width, 32):
            for gy in range(24, height, 32):
                cr.arc(gx, gy, 1.1, 0, math.tau)
                cr.fill()

        if not self.nodes:
            cr.set_source_rgba(0.7, 0.7, 0.75, 0.6)
            cr.select_font_face("Sans", 0, 0)
            cr.set_font_size(14)
            msg = "Drop links, photos, or notes onto screen edges or here to grow your graph"
            ext = cr.text_extents(msg)
            cr.move_to((width - ext.width) * 0.5, height * 0.5)
            cr.show_text(msg)
            return

        # Edges
        for i, j in self.edges:
            ni, nj = self.nodes[i], self.nodes[j]
            highlighted = self.hover_idx in (i, j) or self.selected_id in (ni.item.id, nj.item.id)
            if highlighted:
                cr.set_source_rgba(0.45, 0.70, 0.98, 0.55)
                cr.set_line_width(1.8)
            else:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.10)
                cr.set_line_width(1.0)
            cr.move_to(ni.x, ni.y)
            cr.line_to(nj.x, nj.y)
            cr.stroke()

        # Nodes
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(11.5)
        for i, node in enumerate(self.nodes):
            it = node.item
            r, g, b = KIND_COLORS.get(it.kind, (0.6, 0.6, 0.8))
            is_sel = it.id == self.selected_id
            is_hov = i == self.hover_idx
            rad = 18.0 if (is_sel or is_hov) else (15.0 if it.pinned else 12.0)

            if is_sel or is_hov:
                cr.set_source_rgba(r, g, b, 0.25)
                cr.arc(node.x, node.y, rad + 9.0, 0, math.tau)
                cr.fill()

            cr.set_source_rgb(r, g, b)
            cr.arc(node.x, node.y, rad, 0, math.tau)
            cr.fill()

            if is_sel:
                cr.set_source_rgb(1.0, 1.0, 1.0)
                cr.set_line_width(2.2)
                cr.arc(node.x, node.y, rad + 1.5, 0, math.tau)
                cr.stroke()

            label = it.title[:26] + ("..." if len(it.title) > 26 else "")
            ext = cr.text_extents(label)
            cr.set_source_rgba(0.92, 0.92, 0.94, 0.92 if (is_sel or is_hov) else 0.72)
            cr.move_to(node.x - ext.width * 0.5, node.y + rad + 15.0)
            cr.show_text(label)


class StashWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, store: StashStore) -> None:
        super().__init__(application=app, title="Stash — Notes, Links & Media")
        self.store = store
        self.set_default_size(1220, 760)
        self.add_css_class("stash-app")

        self.filter_kind = "all"
        self.filter_tag: Optional[str] = None
        self.search_query = ""
        self.view_mode = "gallery"  # gallery | graph | list
        self.items: list[StashItem] = []
        self.active_item: Optional[StashItem] = None
        self._suppress_editor_save = False
        self._save_timer: Optional[int] = None
        self._last_db_mtime = 0

        self._build_ui()
        self._setup_drop_target()
        self._setup_shortcuts()
        self.refresh_data()
        self._start_live_sync()

    def _build_ui(self) -> None:
        outer_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        outer_paned.set_position(228)
        self.set_child(outer_paned)

        # ---- Left Sidebar ----
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        sidebar.add_css_class("sidebar")
        sidebar.set_margin_top(14)
        sidebar.set_margin_bottom(12)
        sidebar.set_margin_start(10)
        sidebar.set_margin_end(10)

        brand_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        brand_lbl = Gtk.Label(label="Stash")
        brand_lbl.add_css_class("brand-title")
        brand_lbl.set_xalign(0)
        brand_lbl.set_hexpand(True)
        brand_row.append(brand_lbl)
        sidebar.append(brand_row)

        actions_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        new_btn = Gtk.Button(label="+ New Note")
        new_btn.add_css_class("primary-btn")
        new_btn.set_hexpand(True)
        new_btn.connect("clicked", self._on_new_note)
        swipe_btn = Gtk.Button(label="Swipe")
        swipe_btn.set_tooltip_text("Swipe-capture screenshot")
        swipe_btn.connect("clicked", self._on_swipe_capture)
        actions_row.append(new_btn)
        actions_row.append(swipe_btn)
        sidebar.append(actions_row)

        ws_lbl = Gtk.Label(label="WORKSPACE")
        ws_lbl.add_css_class("section-label")
        ws_lbl.set_xalign(0)
        ws_lbl.set_margin_top(6)
        sidebar.append(ws_lbl)

        self.nav_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        sidebar.append(self.nav_box)
        self.nav_counts: dict[str, Gtk.Label] = {}
        self.nav_buttons: dict[str, Gtk.Button] = {}
        for key, label in (
            ("all", "All Items"),
            ("pinned", "Pinned"),
            ("screenshot", "Screenshots"),
            ("photo", "Photos"),
            ("link", "Links"),
            ("note", "Notes"),
            ("file", "Files"),
        ):
            btn = Gtk.Button()
            btn.set_has_frame(False)
            btn.add_css_class("nav-row")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            lbl = Gtk.Label(label=label)
            lbl.set_xalign(0)
            lbl.set_hexpand(True)
            cnt = Gtk.Label(label="0")
            cnt.add_css_class("count-pill")
            row.append(lbl)
            row.append(cnt)
            btn.set_child(row)
            btn.connect("clicked", lambda _b, k=key: self._select_filter(k))
            self.nav_box.append(btn)
            self.nav_counts[key] = cnt
            self.nav_buttons[key] = btn

        tags_lbl = Gtk.Label(label="TAGS")
        tags_lbl.add_css_class("section-label")
        tags_lbl.set_xalign(0)
        tags_lbl.set_margin_top(8)
        sidebar.append(tags_lbl)

        tags_scroll = Gtk.ScrolledWindow()
        tags_scroll.set_vexpand(True)
        tags_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.tags_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        tags_scroll.set_child(self.tags_box)
        sidebar.append(tags_scroll)

        vault_btn = Gtk.Button(label=f"Folder: {self.store.vault_dir.name}/")
        vault_btn.set_tooltip_text(str(self.store.vault_dir))
        vault_btn.connect(
            "clicked",
            lambda *_: subprocess.Popen(
                ["xdg-open", str(self.store.vault_dir)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ),
        )
        sidebar.append(vault_btn)
        outer_paned.set_start_child(sidebar)

        # ---- Center + Right Split ----
        main_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        main_paned.set_position(610)
        outer_paned.set_end_child(main_paned)

        center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.center_box = center
        main_paned.set_start_child(center)

        # Topbar
        topbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        topbar.add_css_class("topbar")
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Search nodes, links, photos, tags... ( / )")
        self.search_entry.set_hexpand(True)
        self.search_entry.connect("search-changed", self._on_search_changed)
        topbar.append(self.search_entry)

        paste_btn = Gtk.Button(label="Paste")
        paste_btn.set_tooltip_text("Paste clipboard (Ctrl+V)")
        paste_btn.connect("clicked", lambda *_: self._paste_clipboard())
        topbar.append(paste_btn)

        self.export_btn = Gtk.Button(label="Export Bookmarks")
        self.export_btn.set_tooltip_text("Export all links to ~/Stash/bookmarks.html (for browser import)")
        self.export_btn.connect("clicked", self._on_export_bookmarks)
        topbar.append(self.export_btn)

        mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self.mode_buttons: dict[str, Gtk.ToggleButton] = {}
        first_btn: Optional[Gtk.ToggleButton] = None
        for mode, title in (("gallery", "Gallery"), ("graph", "Nodes Graph"), ("list", "List")):
            tb = Gtk.ToggleButton(label=title)
            if first_btn is None:
                first_btn = tb
                tb.set_active(True)
            else:
                tb.set_group(first_btn)
            tb.connect("toggled", self._on_mode_toggled, mode)
            mode_box.append(tb)
            self.mode_buttons[mode] = tb
        topbar.append(mode_box)
        center.append(topbar)

        # Center stack (Gallery | Graph | List)
        self.view_stack = Gtk.Stack()
        self.view_stack.set_vexpand(True)
        self.view_stack.set_hexpand(True)

        # 1. Gallery FlowBox
        gal_scroll = Gtk.ScrolledWindow()
        gal_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.gallery_flow = Gtk.FlowBox()
        self.gallery_flow.set_valign(Gtk.Align.START)
        self.gallery_flow.set_max_children_per_line(4)
        self.gallery_flow.set_min_children_per_line(1)
        self.gallery_flow.set_row_spacing(12)
        self.gallery_flow.set_column_spacing(12)
        self.gallery_flow.set_margin_top(14)
        self.gallery_flow.set_margin_bottom(24)
        self.gallery_flow.set_margin_start(14)
        self.gallery_flow.set_margin_end(14)
        self.gallery_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        gal_scroll.set_child(self.gallery_flow)
        self.view_stack.add_named(gal_scroll, "gallery")

        # 2. Obsidian-style Graph View
        self.graph_view = ObsidianGraphView(self._open_item)
        self.view_stack.add_named(self.graph_view, "graph")

        # 3. List View
        list_scroll = Gtk.ScrolledWindow()
        list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.list_box.connect("row-activated", self._on_list_row_activated)
        list_scroll.set_child(self.list_box)
        self.view_stack.add_named(list_scroll, "list")

        center.append(self.view_stack)

        # ---- Right Inspector / Page Editor ----
        self.inspector = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.inspector.add_css_class("inspector")
        self.inspector.set_margin_top(12)
        self.inspector.set_margin_bottom(14)
        self.inspector.set_margin_start(14)
        self.inspector.set_margin_end(14)

        insp_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.pin_btn = Gtk.ToggleButton(label="Pin")
        self.pin_btn.connect("toggled", self._on_pin_toggled)
        self.open_url_btn = Gtk.Button(label="Open")
        self.open_url_btn.connect("clicked", self._on_open_external)
        self.copy_btn = Gtk.Button(label="Copy")
        self.copy_btn.connect("clicked", self._on_copy_active)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        self.delete_btn = Gtk.Button(label="Delete")
        self.delete_btn.add_css_class("danger-btn")
        self.delete_btn.connect("clicked", self._on_delete_active)
        insp_top.append(self.pin_btn)
        insp_top.append(self.open_url_btn)
        insp_top.append(self.copy_btn)
        insp_top.append(spacer)
        insp_top.append(self.delete_btn)
        self.inspector.append(insp_top)

        self.title_entry = Gtk.Entry()
        self.title_entry.add_css_class("title-entry")
        self.title_entry.set_placeholder_text("Select an item or drop something here...")
        self.title_entry.connect("changed", self._on_editor_changed)
        self.inspector.append(self.title_entry)

        self.meta_lbl = Gtk.Label(label="")
        self.meta_lbl.add_css_class("card-sub")
        self.meta_lbl.set_xalign(0)
        self.inspector.append(self.meta_lbl)

        self.url_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.url_entry = Gtk.Entry()
        self.url_entry.set_placeholder_text("https://...")
        self.url_entry.set_hexpand(True)
        self.url_entry.connect("changed", self._on_editor_changed)
        self.url_row_open_btn = Gtk.Button(label="Open Link")
        self.url_row_open_btn.add_css_class("primary-btn")
        self.url_row_open_btn.connect("clicked", self._on_open_external)
        self.url_row_copy_btn = Gtk.Button(label="Copy URL")
        self.url_row_copy_btn.connect("clicked", self._on_copy_active)
        self.url_row.append(self.url_entry)
        self.url_row.append(self.url_row_open_btn)
        self.url_row.append(self.url_row_copy_btn)
        self.inspector.append(self.url_row)

        tags_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.item_tags_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.item_tags_box.set_hexpand(True)
        self.add_tag_entry = Gtk.Entry()
        self.add_tag_entry.set_placeholder_text("+ tag (Enter)")
        self.add_tag_entry.set_width_chars(12)
        self.add_tag_entry.connect("activate", self._on_add_tag)
        tags_row.append(self.item_tags_box)
        tags_row.append(self.add_tag_entry)
        self.inspector.append(tags_row)

        self.preview_pic = Gtk.Picture()
        self.preview_pic.set_can_shrink(True)
        self.preview_pic.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.preview_pic.set_size_request(-1, 200)
        self.preview_pic.set_visible(False)
        self.inspector.append(self.preview_pic)

        note_lbl = Gtk.Label(label="NOTES (Markdown)")
        note_lbl.add_css_class("section-label")
        note_lbl.set_xalign(0)
        self.inspector.append(note_lbl)

        note_scroll = Gtk.ScrolledWindow()
        note_scroll.set_vexpand(True)
        self.note_view = Gtk.TextView()
        self.note_view.add_css_class("note-editor")
        self.note_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.note_buf = self.note_view.get_buffer()
        self.note_buf.connect("changed", self._on_editor_changed)
        note_scroll.set_child(self.note_view)
        self.inspector.append(note_scroll)

        main_paned.set_end_child(self.inspector)
        self._set_inspector_enabled(False)

    def _setup_drop_target(self) -> None:
        formats = Gdk.ContentFormats.new(DROP_MIMES)
        dt = Gtk.DropTargetAsync.new(
            formats, Gdk.DragAction.COPY | Gdk.DragAction.MOVE | Gdk.DragAction.LINK
        )
        dt.connect("accept", lambda *_: True)
        dt.connect("drag-enter", self._on_drag_enter)
        dt.connect("drag-leave", self._on_drag_leave)
        dt.connect("drop", self._on_drop)
        self.center_box.add_controller(dt)

    def _setup_shortcuts(self) -> None:
        ctrl = Gtk.EventControllerKey.new()
        ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(ctrl)

    def _on_key_pressed(self, _ctrl, keyval: int, _code: int, state: Gdk.ModifierType) -> bool:
        focus = self.get_focus()
        in_text = isinstance(focus, (Gtk.Entry, Gtk.SearchEntry, Gtk.TextView))
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval in (Gdk.KEY_v, Gdk.KEY_V):
            if not in_text:
                self._paste_clipboard()
                return True
        if keyval == Gdk.KEY_slash and not in_text:
            self.search_entry.grab_focus()
            return True
        return False

    def _on_drag_enter(self, _dt, drop: Gdk.Drop, _x: float, _y: float) -> Gdk.DragAction:
        self.center_box.add_css_class("drop-highlight")
        actions = drop.get_actions()
        for act in (Gdk.DragAction.COPY, Gdk.DragAction.MOVE, Gdk.DragAction.LINK):
            if actions & act:
                return act
        return Gdk.DragAction.COPY

    def _on_drag_leave(self, _dt, _drop: Gdk.Drop) -> None:
        self.center_box.remove_css_class("drop-highlight")

    def _on_drop(self, _dt, drop: Gdk.Drop, _x: float, _y: float) -> bool:
        self.center_box.remove_css_class("drop-highlight")
        offered = drop.get_formats().get_mime_types()
        ordered = [m for m in DROP_MIMES if m in offered] + [
            m for m in offered if m not in DROP_MIMES
        ]
        if not ordered:
            ordered = DROP_MIMES
        actions = drop.get_actions()
        action = Gdk.DragAction.COPY
        for act in (Gdk.DragAction.COPY, Gdk.DragAction.MOVE, Gdk.DragAction.LINK):
            if actions & act:
                action = act
                break

        def on_open(src: Gdk.Drop, res: Gio.AsyncResult) -> None:
            try:
                stream, chosen = src.read_finish(res)
            except Exception:
                try:
                    src.finish(0)
                except Exception:
                    pass
                return
            chunks: list[bytes] = []

            def read_next() -> None:
                stream.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, on_chunk)

            def on_chunk(s: Gio.InputStream, cres: Gio.AsyncResult) -> None:
                try:
                    gb = s.read_bytes_finish(cres)
                except Exception:
                    return
                data = gb.get_data()
                if data:
                    chunks.append(bytes(data))
                    read_next()
                else:
                    try:
                        s.close(None)
                        src.finish(action)
                    except Exception:
                        pass
                    saved = self.store.ingest_mime_bytes(
                        chosen or "text/plain",
                        b"".join(chunks),
                        corner="app",
                        on_enriched=lambda *_: GLib.idle_add(self.refresh_data),
                    )
                    self.refresh_data()
                    if saved:
                        self._open_item(saved[0])

            read_next()

        drop.read_async(ordered, GLib.PRIORITY_DEFAULT, None, on_open)
        return True

    def _paste_clipboard(self) -> None:
        clip = Gdk.Display.get_default().get_clipboard()

        def on_tex(_c, res: Gio.AsyncResult) -> None:
            try:
                tex = clip.read_texture_finish(res)
                if tex:
                    png_bytes = bytes(tex.save_to_png_bytes().get_data())
                    item = self.store.save_image_bytes(png_bytes, corner="app")
                    self.refresh_data()
                    self._open_item(item)
                    return
            except Exception:
                pass
            clip.read_text_async(None, on_txt)

        def on_txt(_c, res: Gio.AsyncResult) -> None:
            try:
                txt = clip.read_text_finish(res)
                if txt and txt.strip():
                    saved = self.store.ingest_dropped_payload(text=txt.strip(), corner="app")
                    self.refresh_data()
                    if saved:
                        self._open_item(saved[0])
            except Exception:
                pass

        clip.read_texture_async(None, on_tex)

    def _select_filter(self, key: str) -> None:
        self.filter_kind = key
        self.filter_tag = None
        self.refresh_data()

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self.search_query = entry.get_text()
        self.refresh_data()

    def _on_mode_toggled(self, btn: Gtk.ToggleButton, mode: str) -> None:
        if btn.get_active():
            self.view_mode = mode
            self.view_stack.set_visible_child_name(mode)
            self.refresh_data()

    def _on_new_note(self, _btn) -> None:
        item = self.store.save_note("", title="Untitled Note", corner="app")
        self.refresh_data()
        self._open_item(item)
        self.title_entry.grab_focus()

    def _on_swipe_capture(self, _btn) -> None:
        swipe_script = Path(__file__).resolve().parent / "stash_swipe.py"
        subprocess.Popen(
            [sys.executable, str(swipe_script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def refresh_data(self) -> bool:
        stats = self.store.stats()
        counts = stats["counts"]
        self.nav_counts["all"].set_text(str(stats["total"]))
        self.nav_counts["pinned"].set_text(str(stats["pinned"]))
        for k in ("screenshot", "photo", "link", "note", "file"):
            self.nav_counts[k].set_text(str(counts.get(k, 0)))

        for k, btn in self.nav_buttons.items():
            if not self.filter_tag and k == self.filter_kind:
                btn.add_css_class("active-nav")
            else:
                btn.remove_css_class("active-nav")

        # Rebuild tag list
        while child := self.tags_box.get_first_child():
            self.tags_box.remove(child)
        for t in stats["tags"]:
            tname = t["name"]
            btn = Gtk.Button()
            btn.set_has_frame(False)
            btn.add_css_class("nav-row")
            if self.filter_tag == tname:
                btn.add_css_class("active-nav")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            lbl = Gtk.Label(label=f"# {tname}")
            lbl.set_xalign(0)
            lbl.set_hexpand(True)
            cnt = Gtk.Label(label=str(t["count"]))
            cnt.add_css_class("count-pill")
            row.append(lbl)
            row.append(cnt)
            btn.set_child(row)
            btn.connect("clicked", lambda _b, n=tname: self._toggle_tag_filter(n))
            self.tags_box.append(btn)

        kind = None if self.filter_kind in ("all", "pinned") else self.filter_kind
        self.items = self.store.list_items(
            kind=kind,
            tag=self.filter_tag,
            query=self.search_query or None,
            pinned_only=(self.filter_kind == "pinned"),
        )
        self._render_views()

        if self.active_item:
            fresh = self.store.get_item(self.active_item.id)
            if fresh:
                self.active_item = fresh
            else:
                self._set_inspector_enabled(False)
                self.active_item = None
        return False

    def _toggle_tag_filter(self, tag_name: str) -> None:
        self.filter_tag = None if self.filter_tag == tag_name else tag_name
        self.refresh_data()

    def _render_views(self) -> None:
        # Gallery
        while child := self.gallery_flow.get_first_child():
            self.gallery_flow.remove(child)
        for it in self.items:
            self.gallery_flow.append(self._make_card(it))

        # Graph
        self.graph_view.set_items(
            self.items, self.active_item.id if self.active_item else None
        )

        # List
        while child := self.list_box.get_first_child():
            self.list_box.remove(child)
        for it in self.items:
            row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row_box.set_margin_top(6)
            row_box.set_margin_bottom(6)
            row_box.set_margin_start(10)
            row_box.set_margin_end(10)
            badge = Gtk.Label(label=it.kind.upper())
            badge.add_css_class("badge")
            badge.add_css_class(f"badge-{it.kind}")
            title = Gtk.Label(label=it.title)
            title.set_xalign(0)
            title.set_hexpand(True)
            title.set_ellipsize(3)
            row_box.append(badge)
            row_box.append(title)
            if it.url:
                open_b = Gtk.Button(label="Open")
                open_b.connect("clicked", lambda _b, item=it: self._open_item_external(item))
                copy_b = Gtk.Button(label="Copy")
                copy_b.connect(
                    "clicked",
                    lambda b, item=it: self._copy_text(item.url, feedback_btn=b),
                )
                row_box.append(open_b)
                row_box.append(copy_b)
            date_lbl = Gtk.Label(label=time.strftime("%b %d %H:%M", time.localtime(it.created_at)))
            date_lbl.add_css_class("card-sub")
            row_box.append(date_lbl)
            lr = Gtk.ListBoxRow()
            lr.set_child(row_box)
            lr._stash_item = it  # type: ignore[attr-defined]
            self.list_box.append(lr)

    def _make_card(self, item: StashItem) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.set_size_request(220, -1)
        card.add_css_class("stash-card")
        if self.active_item and self.active_item.id == item.id:
            card.add_css_class("selected-card")

        img_rel = item.thumb_path or (
            item.file_path if item.kind in ("screenshot", "photo") else ""
        )
        if img_rel:
            p = self.store.vault_dir / img_rel
            if p.exists():
                pic = Gtk.Picture.new_for_file(Gio.File.new_for_path(str(p)))
                pic.set_content_fit(Gtk.ContentFit.COVER)
                pic.set_size_request(210, 128)
                card.append(pic)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        badge = Gtk.Label(label=item.kind.upper())
        badge.add_css_class("badge")
        badge.add_css_class(f"badge-{item.kind}")
        top.append(badge)
        if item.pinned:
            pin_lbl = Gtk.Label(label="★")
            top.append(pin_lbl)
        card.append(top)

        title = Gtk.Label(label=item.title)
        title.add_css_class("card-title")
        title.set_xalign(0)
        title.set_wrap(True)
        title.set_lines(2)
        title.set_ellipsize(3)
        card.append(title)

        if item.url:
            u = Gtk.Label(label=item.url)
            u.add_css_class("card-url")
            u.set_xalign(0)
            u.set_ellipsize(3)
            card.append(u)

            link_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            open_btn = Gtk.Button(label="Open")
            open_btn.set_hexpand(True)
            open_btn.connect("clicked", lambda _b, it=item: self._open_item_external(it))
            copy_btn = Gtk.Button(label="Copy")
            copy_btn.set_hexpand(True)
            copy_btn.connect(
                "clicked",
                lambda b, it=item: self._copy_text(it.url, feedback_btn=b),
            )
            link_actions.append(open_btn)
            link_actions.append(copy_btn)
            card.append(link_actions)
        elif item.body:
            b = Gtk.Label(label=item.body)
            b.add_css_class("card-sub")
            b.set_xalign(0)
            b.set_wrap(True)
            b.set_lines(2)
            b.set_ellipsize(3)
            card.append(b)

        if item.tags:
            tflow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            for t in item.tags[:3]:
                tl = Gtk.Label(label=f"#{t}")
                tl.add_css_class("tag-chip")
                tflow.append(tl)
            card.append(tflow)

        click = Gtk.GestureClick.new()
        click.connect(
            "pressed",
            lambda _g, n_press, _x, _y, it=item: (
                self._open_item_external(it)
                if (n_press == 2 and (it.url or it.file_path))
                else self._open_item(it)
            ),
        )
        card.add_controller(click)
        return card

    def _on_list_row_activated(self, _lb, row: Gtk.ListBoxRow) -> None:
        item = getattr(row, "_stash_item", None)
        if item:
            self._open_item(item)

    def _set_inspector_enabled(self, enabled: bool) -> None:
        for w in (
            self.pin_btn,
            self.open_url_btn,
            self.copy_btn,
            self.delete_btn,
            self.title_entry,
            self.url_entry,
            self.url_row_open_btn,
            self.url_row_copy_btn,
            self.add_tag_entry,
            self.note_view,
        ):
            w.set_sensitive(enabled)

    def _open_item(self, item: StashItem) -> None:
        fresh = self.store.get_item(item.id) or item
        self.active_item = fresh
        self._set_inspector_enabled(True)
        self._suppress_editor_save = True
        try:
            self.title_entry.set_text(fresh.title)
            self.url_entry.set_text(fresh.url)
            show_url = bool(fresh.url) or fresh.kind == "link"
            self.url_row.set_visible(show_url)
            self.open_url_btn.set_visible(bool(fresh.url or fresh.file_path))
            self.pin_btn.set_active(fresh.pinned)
            self.note_buf.set_text(fresh.body or "")
            date_s = time.strftime("%Y-%m-%d %H:%M", time.localtime(fresh.created_at))
            self.meta_lbl.set_text(f"{fresh.kind.title()}  ·  via {fresh.corner}  ·  {date_s}")

            img_rel = fresh.file_path if fresh.kind in ("screenshot", "photo") else fresh.thumb_path
            img_path = (self.store.vault_dir / img_rel) if img_rel else None
            if img_path and img_path.exists():
                self.preview_pic.set_file(Gio.File.new_for_path(str(img_path)))
                self.preview_pic.set_visible(True)
            else:
                self.preview_pic.set_visible(False)

            self._render_item_tags(fresh.tags)
        finally:
            self._suppress_editor_save = False
        self._render_views()

    def _render_item_tags(self, tags: list[str]) -> None:
        while child := self.item_tags_box.get_first_child():
            self.item_tags_box.remove(child)
        for t in tags:
            btn = Gtk.Button(label=f"#{t} ×")
            btn.add_css_class("tag-chip")
            btn.set_has_frame(False)
            btn.connect("clicked", lambda _b, tag=t: self._remove_tag(tag))
            self.item_tags_box.append(btn)

    def _on_editor_changed(self, *_args) -> None:
        if self._suppress_editor_save or not self.active_item:
            return
        if self._save_timer is not None:
            GLib.source_remove(self._save_timer)
        self._save_timer = GLib.timeout_add(300, self._commit_editor_save)

    def _commit_editor_save(self) -> bool:
        self._save_timer = None
        if not self.active_item:
            return False
        start, end = self.note_buf.get_bounds()
        body = self.note_buf.get_text(start, end, True)
        updated = self.store.update_item(
            self.active_item.id,
            title=self.title_entry.get_text(),
            url=self.url_entry.get_text(),
            body=body,
        )
        if updated:
            self.active_item = updated
            self.refresh_data()
        return False

    def _on_pin_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._suppress_editor_save or not self.active_item:
            return
        updated = self.store.update_item(self.active_item.id, pinned=btn.get_active())
        if updated:
            self.active_item = updated
            self.refresh_data()

    def _on_add_tag(self, entry: Gtk.Entry) -> None:
        if not self.active_item:
            return
        tag = entry.get_text().strip().lstrip("#")
        if not tag:
            return
        entry.set_text("")
        updated = self.store.update_item(
            self.active_item.id, tags=[*self.active_item.tags, tag]
        )
        if updated:
            self.active_item = updated
            self._render_item_tags(updated.tags)
            self.refresh_data()

    def _remove_tag(self, tag: str) -> None:
        if not self.active_item:
            return
        next_tags = [t for t in self.active_item.tags if t != tag]
        updated = self.store.update_item(self.active_item.id, tags=next_tags)
        if updated:
            self.active_item = updated
            self._render_item_tags(updated.tags)
            self.refresh_data()

    def _open_item_external(self, item: StashItem) -> None:
        target = item.url or (
            str(self.store.vault_dir / item.file_path) if item.file_path else ""
        )
        if not target:
            return
        if target.startswith(("http://", "https://")):
            try:
                Gio.AppInfo.launch_default_for_uri(target, None)
                return
            except Exception:
                pass
        subprocess.Popen(
            ["xdg-open", target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _copy_text(self, text: str, feedback_btn: Optional[Gtk.Button] = None) -> None:
        if not text:
            return
        try:
            Gdk.Display.get_default().get_clipboard().set(text)
        except Exception:
            pass
        try:
            proc = subprocess.Popen(
                ["wl-copy"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if proc.stdin:
                proc.stdin.write(text.encode("utf-8"))
                proc.stdin.close()
        except Exception:
            pass
        if feedback_btn is not None:
            orig = feedback_btn.get_label()
            if orig != "Copied!":
                feedback_btn.set_label("Copied!")
                GLib.timeout_add(
                    1300,
                    lambda: (feedback_btn.set_label(orig), False)[1],
                )

    def _on_export_bookmarks(self, btn: Gtk.Button) -> None:
        out_path = self.store.export_bookmarks_html()
        self._copy_text(str(out_path))
        orig = btn.get_label()
        btn.set_label("Saved bookmarks.html!")
        GLib.timeout_add(1800, lambda: (btn.set_label(orig), False)[1])

    def _on_open_external(self, _btn) -> None:
        if not self.active_item:
            return
        self._open_item_external(self.active_item)

    def _on_copy_active(self, btn: Gtk.Button) -> None:
        if not self.active_item:
            return
        text = self.active_item.url or self.active_item.body or self.active_item.title
        self._copy_text(text, feedback_btn=btn)

    def _on_delete_active(self, _btn) -> None:
        if not self.active_item:
            return
        self.store.delete_item(self.active_item.id, delete_file=True)
        self.active_item = None
        self._suppress_editor_save = True
        self.title_entry.set_text("")
        self.url_entry.set_text("")
        self.note_buf.set_text("")
        self.preview_pic.set_visible(False)
        self._render_item_tags([])
        self._suppress_editor_save = False
        self._set_inspector_enabled(False)
        self.refresh_data()

    def _start_live_sync(self) -> None:
        # Watch DB file mtime as fallback + subscribe to daemon SSE
        def poll_db() -> bool:
            try:
                st = self.store.db_path.stat().st_mtime_ns
                if st != self._last_db_mtime:
                    self._last_db_mtime = st
                    self.refresh_data()
            except Exception:
                pass
            return True

        try:
            self._last_db_mtime = self.store.db_path.stat().st_mtime_ns
        except Exception:
            pass
        GLib.timeout_add(1500, poll_db)

        port = int(os.environ.get("STASH_PORT", str(DEFAULT_PORT)))

        def sse_worker() -> None:
            while True:
                try:
                    headers = build_auth_headers(self.store.vault_dir)
                    if not headers:
                        time.sleep(3)
                        continue
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/events", headers=headers
                    )
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        for raw_line in resp:
                            line = raw_line.decode("utf-8", errors="ignore").strip()
                            if line.startswith("event:"):
                                GLib.idle_add(self.refresh_data)
                except Exception:
                    time.sleep(3)

        threading.Thread(target=sse_worker, daemon=True).start()


class StashDesktopApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id="dev.stash.App", flags=Gio.ApplicationFlags.FLAGS_NONE
        )
        self.win: Optional[StashWindow] = None

    def do_activate(self) -> None:
        if not self.win:
            provider = Gtk.CssProvider()
            provider.load_from_data(APP_CSS.encode("utf-8"))
            display = Gdk.Display.get_default()
            if display:
                Gtk.StyleContext.add_provider_for_display(
                    display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
            self.win = StashWindow(self, StashStore())
        self.win.present()


def main() -> int:
    app = StashDesktopApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())

"""StatusNotifierItem (System Tray / Status Bar) integration for Stash using Gio.DBus."""

from __future__ import annotations

import math
from typing import Callable, Optional

import cairo
from gi.repository import Gio, GLib

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <method name="Activate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="ContextMenu">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="Scroll">
      <arg type="i" name="delta" direction="in"/>
      <arg type="s" name="orientation" direction="in"/>
    </method>
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewStatus">
      <arg type="s" name="status"/>
    </signal>
  </interface>
</node>
"""


def build_tray_icon_argb(size: int = 32) -> bytes:
    """Render a crisp 32x32 ARGB32 big-endian tray icon for StatusNotifierItem."""
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    cr = cairo.Context(surf)
    s = size / 32.0

    # Rounded badge background
    r = 7.5 * s
    x0, y0, x1, y1 = 2 * s, 2 * s, size - 2 * s, size - 2 * s
    cr.new_sub_path()
    cr.arc(x1 - r, y0 + r, r, -math.pi / 2, 0)
    cr.arc(x1 - r, y1 - r, r, 0, math.pi / 2)
    cr.arc(x0 + r, y1 - r, r, math.pi / 2, math.pi)
    cr.arc(x0 + r, y0 + r, r, math.pi, math.pi * 1.5)
    cr.close_path()
    pat = cairo.LinearGradient(0, 0, size, size)
    pat.add_color_stop_rgb(0.0, 0.23, 0.51, 0.96)
    pat.add_color_stop_rgb(1.0, 0.55, 0.36, 0.96)
    cr.set_source(pat)
    cr.fill()

    # Cute chibi ears + head silhouette in white
    cr.set_source_rgb(1.0, 1.0, 1.0)
    cr.move_to(9 * s, 13 * s)
    cr.line_to(11 * s, 6 * s)
    cr.line_to(15 * s, 11 * s)
    cr.close_path()
    cr.fill()
    cr.move_to(23 * s, 13 * s)
    cr.line_to(21 * s, 6 * s)
    cr.line_to(17 * s, 11 * s)
    cr.close_path()
    cr.fill()

    cr.arc(16 * s, 17.5 * s, 8.2 * s, 0, math.tau)
    cr.fill()

    # Eyes + mouth
    cr.set_source_rgb(0.18, 0.16, 0.36)
    cr.arc(13 * s, 17 * s, 1.4 * s, 0, math.tau)
    cr.fill()
    cr.arc(19 * s, 17 * s, 1.4 * s, 0, math.tau)
    cr.fill()
    cr.set_source_rgb(0.92, 0.30, 0.52)
    cr.arc(16 * s, 20.5 * s, 2.0 * s, 0, math.pi)
    cr.fill()

    surf.flush()
    bgra = bytes(surf.get_data())
    # Cairo ARGB32 on little-endian is [B, G, R, A]; SNI expects big-endian [A, R, G, B]
    argb = bytearray(len(bgra))
    argb[0::4] = bgra[3::4]
    argb[1::4] = bgra[2::4]
    argb[2::4] = bgra[1::4]
    argb[3::4] = bgra[0::4]
    return bytes(argb)


class StashTrayIcon:
    """Exports /StatusNotifierItem on the session D-Bus for top-bar status integration."""

    def __init__(
        self,
        on_activate: Callable[[], None],
        on_secondary: Callable[[], None],
        icon_theme_path: str = "",
    ) -> None:
        self.on_activate = on_activate
        self.on_secondary = on_secondary
        self.icon_theme_path = icon_theme_path
        self._icon_bytes = build_tray_icon_argb(32)
        self._conn: Optional[Gio.DBusConnection] = None
        self._reg_id: int = 0
        self._watcher_sub: int = 0
        self._node_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML)

    def start(self) -> None:
        try:
            self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception as exc:
            print(f"[stash:tray] D-Bus session unavailable: {exc}", flush=True)
            return

        iface_info = self._node_info.lookup_interface("org.kde.StatusNotifierItem")
        self._reg_id = self._conn.register_object(
            "/StatusNotifierItem",
            iface_info,
            self._on_method_call,
            self._on_get_property,
            None,
        )
        self._watcher_sub = self._conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            "org.kde.StatusNotifierWatcher",
            Gio.DBusSignalFlags.NONE,
            self._on_watcher_changed,
        )
        self._register_with_watcher()

    def _on_watcher_changed(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        _name, _old, new_owner = params.unpack()
        if new_owner:
            self._register_with_watcher()

    def _register_with_watcher(self) -> None:
        if not self._conn:
            return
        unique = self._conn.get_unique_name()
        if not unique:
            return
        try:
            self._conn.call(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (unique,)),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
                None,
            )
        except Exception as exc:
            print(f"[stash:tray] register failed: {exc}", flush=True)

    def _on_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        _params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "Activate":
            GLib.idle_add(lambda: (self.on_activate(), False)[1])
        elif method in ("SecondaryActivate", "ContextMenu"):
            GLib.idle_add(lambda: (self.on_secondary(), False)[1])
        invocation.return_value(None)

    def _on_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> Optional[GLib.Variant]:
        if prop == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if prop == "Id":
            return GLib.Variant("s", "stash")
        if prop == "Title":
            return GLib.Variant("s", "Stash")
        if prop == "Status":
            return GLib.Variant("s", "Active")
        if prop == "IconName":
            return GLib.Variant("s", "stash")
        if prop == "IconThemePath":
            return GLib.Variant("s", self.icon_theme_path)
        if prop == "IconPixmap":
            return GLib.Variant("a(iiay)", [(32, 32, self._icon_bytes)])
        if prop == "ToolTip":
            return GLib.Variant(
                "(sa(iiay)ss)",
                (
                    "stash",
                    [],
                    "Stash",
                    "Click: Open Stash App | Middle/Right-click: Swipe Screenshot",
                ),
            )
        if prop == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop == "Menu":
            return GLib.Variant("o", "/NO_MENU")
        return None

"""Automated tests for Stash store, HTTP API, and swipe gesture classifier."""

from __future__ import annotations

import base64
import json
import os
import stat
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from stash_critter import CritterAnimator
from stash_store import StashStore
from stash_swipe import Rect, classify_swipe_gesture
from stash_tray import build_tray_icon_argb
from stash_web import (
    EventBus,
    ensure_api_token,
    get_token_path,
    load_api_token,
    start_web_server,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class TestStashStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "Stash"
        self.store = StashStore(vault_dir=self.vault)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_save_note_and_markdown_sync(self) -> None:
        item = self.store.save_note("Hello **world**\n- [ ] task 1", corner="left")
        self.assertEqual(item.kind, "note")
        md_files = list((self.vault / "notes").glob(f"{item.id}-*.md"))
        self.assertEqual(len(md_files), 1)
        content = md_files[0].read_text(encoding="utf-8")
        self.assertIn("Hello **world**", content)

        updated = self.store.update_item(
            item.id, title="Renamed Note", tags=["work", "Work", "ideas"], pinned=True
        )
        self.assertIsNotNone(updated)
        self.assertEqual(updated.tags, ["work", "ideas"])
        self.assertTrue(updated.pinned)
        md_files_after = list((self.vault / "notes").glob(f"{item.id}-*.md"))
        self.assertEqual(len(md_files_after), 1)
        self.assertIn("renamed-note", md_files_after[0].name)

    def test_save_screenshot_and_delete(self) -> None:
        item = self.store.save_screenshot_bytes(TINY_PNG, corner="right")
        self.assertEqual(item.kind, "screenshot")
        saved_file = self.vault / item.file_path
        self.assertTrue(saved_file.exists())
        self.assertTrue(self.store.delete_item(item.id, delete_file=True))
        self.assertFalse(saved_file.exists())
        self.assertIsNone(self.store.get_item(item.id))

    def test_ingest_moz_url_and_data_image_and_local_file(self) -> None:
        moz_items = self.store.ingest_dropped_payload(
            text="https://example.com/article\nGreat Article",
            corner="right",
            fetch_remote=False,
        )
        self.assertEqual(len(moz_items), 1)
        self.assertEqual(moz_items[0].kind, "link")
        self.assertEqual(moz_items[0].title, "Great Article")
        self.assertEqual(moz_items[0].url, "https://example.com/article")

        data_uri = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
        img_items = self.store.ingest_dropped_payload(
            uris=[data_uri], corner="left", fetch_remote=False
        )
        self.assertEqual(len(img_items), 1)
        self.assertEqual(img_items[0].kind, "photo")
        self.assertTrue((self.vault / img_items[0].file_path).exists())

        src_file = Path(self.tmp.name) / "sample.txt"
        src_file.write_text("file contents", encoding="utf-8")
        file_items = self.store.ingest_dropped_payload(
            uris=[src_file.as_uri()], corner="left", fetch_remote=False
        )
        self.assertEqual(len(file_items), 1)
        self.assertEqual(file_items[0].kind, "file")
        self.assertTrue((self.vault / file_items[0].file_path).exists())

    def test_filters_and_stats(self) -> None:
        self.store.save_note("Alpha idea", tags=["alpha"])
        self.store.save_screenshot_bytes(TINY_PNG, tags=["ui", "alpha"])
        all_items = self.store.list_items()
        self.assertEqual(len(all_items), 2)
        self.assertEqual(len(self.store.list_items(kind="screenshot")), 1)
        self.assertEqual(len(self.store.list_items(tag="alpha")), 2)
        self.assertEqual(len(self.store.list_items(query="Alpha idea")), 1)
        stats = self.store.stats()
        self.assertEqual(stats["total"], 2)

    def test_import_screenshot_file_dedup(self) -> None:
        ext_shot = Path(self.tmp.name) / "screenshot-2026-12-18_13-42-04.png"
        ext_shot.write_bytes(TINY_PNG)
        first = self.store.import_screenshot_file(ext_shot)
        self.assertIsNotNone(first)
        self.assertEqual(first.kind, "screenshot")
        self.assertTrue((self.vault / first.file_path).exists())
        # Second import of the same source file must be skipped
        second = self.store.import_screenshot_file(ext_shot)
        self.assertIsNone(second)

    def test_export_bookmarks_html(self) -> None:
        self.store.save_url(
            "https://example.com/docs", title="Example Docs", fetch_remote=False
        )
        out = self.store.export_bookmarks_html()
        self.assertTrue(out.exists())
        text = out.read_text(encoding="utf-8")
        self.assertIn("NETSCAPE-Bookmark-file-1", text)
        self.assertIn('HREF="https://example.com/docs"', text)
        self.assertIn(">Example Docs</A>", text)

    def test_ingest_mime_bytes_utf16_moz_url_and_html(self) -> None:
        utf16_moz = "https://example.org/cool\nCool Link".encode("utf-16-le")
        items = self.store.ingest_mime_bytes(
            "text/x-moz-url", utf16_moz, corner="right", fetch_remote=False
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "link")
        self.assertEqual(items[0].url, "https://example.org/cool")
        self.assertEqual(items[0].title, "Cool Link")

        html_payload = b'<a href="https://example.net/page">Read</a>'
        h_items = self.store.ingest_mime_bytes(
            "text/html", html_payload, corner="left", fetch_remote=False
        )
        self.assertEqual(len(h_items), 1)
        self.assertEqual(h_items[0].url, "https://example.net/page")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestStashWebAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "Stash"
        self.store = StashStore(vault_dir=self.vault)
        self.server, self.bus = start_web_server(self.store, EventBus(), port=0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.token = self.server.auth_token
        self.opener = urllib.request.build_opener(_NoRedirect)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(
        self,
        path: str,
        method: str = "GET",
        payload: dict | None = None,
        *,
        auth: bool = True,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
    ):
        data = raw_body
        req_headers = dict(headers or {})
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        if auth:
            req_headers.setdefault("Authorization", f"Bearer {self.token}")
        req = urllib.request.Request(
            self.base + path, data=data, headers=req_headers, method=method
        )
        with self.opener.open(req, timeout=3) as resp:
            return resp.status, resp.read(), resp.headers

    def test_token_file_permissions_and_symlink_rejection(self) -> None:
        token_path = get_token_path(self.vault)
        self.assertTrue(token_path.exists())
        mode = stat.S_IMODE(token_path.stat().st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(load_api_token(self.vault), self.token)

        # Loose permissions are tightened back to 0600 on ensure_api_token
        os.chmod(token_path, 0o644)
        self.assertEqual(ensure_api_token(self.vault), self.token)
        self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)

        # Symlinked token file must be refused
        sym_vault = Path(self.tmp.name) / "SymStash"
        sym_vault.mkdir()
        target = Path(self.tmp.name) / "secret.txt"
        target.write_text("fake-secret", encoding="utf-8")
        (sym_vault / ".api-token").symlink_to(target)
        with self.assertRaises(PermissionError):
            load_api_token(sym_vault)
        with self.assertRaises(PermissionError):
            ensure_api_token(sym_vault)

    def test_unauthenticated_requests_denied(self) -> None:
        item = self.store.save_screenshot_bytes(TINY_PNG, corner="left", title="Private")
        for path, method in (
            ("/", "GET"),
            ("/api/items", "GET"),
            (f"/api/items/{item.id}", "GET"),
            ("/api/events", "GET"),
            ("/vault/" + item.file_path, "GET"),
            ("/api/items", "POST"),
            ("/api/eat", "POST"),
            ("/api/auth/ticket", "POST"),
            (f"/api/items/{item.id}", "PATCH"),
            (f"/api/items/{item.id}", "DELETE"),
        ):
            payload = {"title": "pwn"} if method in ("POST", "PATCH") else None
            with self.assertRaises(urllib.error.HTTPError, msg=f"{method} {path}") as ctx:
                self._req(path, method=method, payload=payload, auth=False)
            self.assertEqual(ctx.exception.code, 401, msg=f"{method} {path}")
            ctx.exception.close()

        # Wrong bearer token must also be rejected
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/api/items",
                auth=False,
                headers={"Authorization": "Bearer wrong-token"},
            )
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Ensure item was not deleted or modified
        stored = self.store.get_item(item.id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.title, "Private")

    def test_host_and_origin_protections(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/api/items", headers={"Host": "evil.example"})
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/api/items",
                method="POST",
                payload={"kind": "note", "body": "csrf"},
                headers={"Origin": "https://evil.example"},
            )
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/api/items",
                method="POST",
                payload={"kind": "note", "body": "csrf"},
                headers={"Origin": "null"},
            )
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_ticket_and_session_auth_flow(self) -> None:
        # Mint single-use ticket with bearer token
        status, body, _ = self._req("/api/auth/ticket", method="POST", payload={})
        self.assertEqual(status, 200)
        ticket = json.loads(body)["ticket"]

        # Exchange ticket for HttpOnly SameSite=Strict session cookie
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(f"/auth?ticket={ticket}", auth=False)
        self.assertEqual(ctx.exception.code, 303)
        cookie_hdr = ctx.exception.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie_hdr)
        self.assertIn("SameSite=Strict", cookie_hdr)
        self.assertEqual(ctx.exception.headers.get("Location"), "/")
        cookie_pair = cookie_hdr.split(";", 1)[0]
        ctx.exception.close()

        # Ticket cannot be reused
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(f"/auth?ticket={ticket}", auth=False)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Session cookie authenticates / and /api/items, but cannot mint tickets
        status, html_bytes, _ = self._req("/", auth=False, headers={"Cookie": cookie_pair})
        self.assertEqual(status, 200)
        self.assertIn(b"Stash", html_bytes)

        status, _, _ = self._req("/api/items", auth=False, headers={"Cookie": cookie_pair})
        self.assertEqual(status, 200)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/api/auth/ticket",
                method="POST",
                payload={},
                auth=False,
                headers={"Cookie": cookie_pair},
            )
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Logout revokes session cookie
        status, _, _ = self._req(
            "/api/logout", method="POST", payload={}, auth=False, headers={"Cookie": cookie_pair}
        )
        self.assertEqual(status, 200)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/api/items", auth=False, headers={"Cookie": cookie_pair})
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Form login works with valid token and fails with invalid token
        bad_form = urllib.parse.urlencode({"token": "nope"}).encode("utf-8")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/api/auth",
                method="POST",
                auth=False,
                raw_body=bad_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        self.assertEqual(ctx.exception.code, 401)
        err_html = ctx.exception.read().decode("utf-8")
        self.assertIn('for="tokenInput"', err_html)
        self.assertIn('role="alert"', err_html)
        self.assertIn(str(get_token_path(self.vault)), err_html)
        ctx.exception.close()

        good_form = urllib.parse.urlencode({"token": self.token}).encode("utf-8")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "/api/auth",
                method="POST",
                auth=False,
                raw_body=good_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        self.assertEqual(ctx.exception.code, 303)
        self.assertIn("HttpOnly", ctx.exception.headers.get("Set-Cookie", ""))
        ctx.exception.close()

    def test_crud_and_vault_security(self) -> None:
        status, html_bytes, _ = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Stash", html_bytes)
        self.assertIn(b'class="skip-link"', html_bytes)
        self.assertIn(b'prefers-reduced-motion', html_bytes)
        self.assertIn(b'id="logoutBtn"', html_bytes)

        status, body, _ = self._req(
            "/api/items",
            method="POST",
            payload={
                "kind": "screenshot",
                "corner": "left",
                "title": "Test Shot",
                "image_base64": base64.b64encode(TINY_PNG).decode("ascii"),
            },
        )
        self.assertEqual(status, 201)
        item = json.loads(body)["item"]
        item_id = item["id"]

        # Fetch image from /vault/
        status, img_data, hdrs = self._req("/vault/" + item["file_path"])
        self.assertEqual(status, 200)
        self.assertEqual(img_data, TINY_PNG)
        self.assertIn("default-src 'none'", hdrs.get("Content-Security-Policy", ""))

        # Internal vault metadata and path traversal attempts must fail
        for bad_path in (
            "/vault/../../etc/passwd",
            "/vault/.api-token",
            "/vault/stash.db",
        ):
            with self.assertRaises(urllib.error.HTTPError, msg=bad_path) as ctx:
                self._req(bad_path)
            self.assertEqual(ctx.exception.code, 404, msg=bad_path)
            ctx.exception.close()

        # Patch item
        status, patched, _ = self._req(
            f"/api/items/{item_id}",
            method="PATCH",
            payload={"title": "Updated Shot", "tags": ["design"], "pinned": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(patched)["item"]["title"], "Updated Shot")

        # Delete item
        status, _, _ = self._req(f"/api/items/{item_id}", method="DELETE")
        self.assertEqual(status, 200)


class TestSwipeClassifier(unittest.TestCase):
    def test_gestures(self) -> None:
        win = Rect(200, 150, 1000, 700)

        # Horizontal swipe to left edge (middle Y) -> active window
        d = classify_swipe_gesture(900, 500, 40, 510, 1920, 1080, win)
        self.assertEqual(d.mode, "window")
        self.assertEqual(d.edge, "left")

        # Swipe into bottom-right corner -> fullscreen
        d2 = classify_swipe_gesture(900, 880, 1880, 1020, 1920, 1080, win)
        self.assertEqual(d2.mode, "fullscreen")
        self.assertEqual(d2.edge, "right")

        # Diagonal region box in center
        d3 = classify_swipe_gesture(300, 200, 750, 620, 1920, 1080, win)
        self.assertEqual(d3.mode, "region")
        self.assertEqual(d3.rect, Rect(300, 200, 450, 420))

        # Tiny tap in middle -> cancel
        d4 = classify_swipe_gesture(500, 500, 504, 503, 1920, 1080, win)
        self.assertEqual(d4.mode, "cancel")


class TestCritterAnimator(unittest.TestCase):
    def test_state_transitions_and_cairo_draw(self) -> None:
        done_calls = []
        anim = CritterAnimator("right")
        anim.set_hungry(240.0, "Article")
        t0 = anim._last_tick
        anim.step(t0 + 0.05)
        self.assertEqual(anim.state, "hungry")
        self.assertGreater(anim.mouth_open, 0.5)

        anim.trigger_eat(240.0, "link", "Example Link", on_done=lambda: done_calls.append(True))
        self.assertEqual(anim.state, "eating")
        self.assertGreater(len(anim.particles), 0)

        try:
            import cairo

            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 220, 600)
            ctx = cairo.Context(surf)
            anim.step(anim.eat_start + 0.10)
            anim.draw(ctx, 220, 600)
            anim.step(anim.eat_start + 0.55)
            anim.draw(ctx, 220, 600)
        except ImportError:
            pass

        anim.step(anim.eat_start + anim.EAT_DURATION + 0.05)
        self.assertEqual(anim.state, "idle")
        self.assertEqual(done_calls, [True])

    def test_tray_icon_argb_bytes(self) -> None:
        raw = build_tray_icon_argb(32)
        self.assertEqual(len(raw), 32 * 32 * 4)
        self.assertGreater(max(raw[0::4]), 0)


if __name__ == "__main__":
    unittest.main()

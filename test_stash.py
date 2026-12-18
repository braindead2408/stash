"""Automated tests for Stash store, HTTP API, and swipe gesture classifier."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from stash_critter import CritterAnimator
from stash_store import StashStore
from stash_swipe import Rect, classify_swipe_gesture
from stash_tray import build_tray_icon_argb
from stash_web import EventBus, start_web_server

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


class TestStashWebAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StashStore(vault_dir=Path(self.tmp.name) / "Stash")
        self.server, self.bus = start_web_server(self.store, EventBus(), port=0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", payload: dict | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, resp.read()

    def test_crud_and_vault_security(self) -> None:
        status, html_bytes = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Stash", html_bytes)

        status, body = self._req(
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
        status, img_data = self._req("/vault/" + item["file_path"])
        self.assertEqual(status, 200)
        self.assertEqual(img_data, TINY_PNG)

        # Path traversal attempt must fail
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/vault/../../etc/passwd")
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

        # Patch item
        status, patched = self._req(
            f"/api/items/{item_id}",
            method="PATCH",
            payload={"title": "Updated Shot", "tags": ["design"], "pinned": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(patched)["item"]["title"], "Updated Shot")

        # Delete item
        status, _ = self._req(f"/api/items/{item_id}", method="DELETE")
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

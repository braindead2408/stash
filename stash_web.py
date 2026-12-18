"""Local HTTP server + Notion-style workspace API for Stash."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import queue
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from stash_store import StashItem, StashStore

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_PORT = int(os.environ.get("STASH_PORT", "1111"))


class EventBus:
    """Broadcasts live item updates to connected SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[str]] = []

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def publish(self, event: str, payload: Any) -> None:
        msg = f"event: {event}\ndata: {json.dumps(payload)}\n\n"
        with self._lock:
            dead: list[queue.Queue[str]] = []
            for q in self._clients:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._clients.remove(q)


def make_handler(store: StashStore, bus: EventBus, on_eat=None):
    class StashHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep daemon stdout clean
            return

        def _send_json(self, status: int, data: Any) -> None:
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, status: int, raw: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                index_file = STATIC_DIR / "index.html"
                if not index_file.exists():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "index.html missing"})
                    return
                self._send_bytes(
                    HTTPStatus.OK,
                    index_file.read_bytes(),
                    "text/html; charset=utf-8",
                )
                return

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = bus.subscribe()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=20)
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    bus.unsubscribe(q)
                return

            if path == "/api/items":
                qs = urllib.parse.parse_qs(parsed.query)
                kind = qs.get("kind", [None])[0]
                tag = qs.get("tag", [None])[0]
                query = qs.get("q", [None])[0]
                pinned = qs.get("pinned", ["0"])[0] in ("1", "true", "yes")
                items = store.list_items(
                    kind=kind, tag=tag, query=query, pinned_only=pinned
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "items": [it.to_dict() for it in items],
                        "stats": store.stats(),
                    },
                )
                return

            if path.startswith("/api/items/"):
                item_id = path[len("/api/items/"):].strip("/")
                item = store.get_item(item_id)
                if not item:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                self._send_json(HTTPStatus.OK, {"item": item.to_dict()})
                return

            if path.startswith("/vault/"):
                rel = urllib.parse.unquote(path[len("/vault/"):]).lstrip("/")
                target = (store.vault_dir / rel).resolve()
                if (
                    store.vault_dir not in target.parents
                    or not target.exists()
                    or not target.is_file()
                ):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found"})
                    return
                ctype, _ = mimetypes.guess_type(str(target))
                self._send_bytes(
                    HTTPStatus.OK,
                    target.read_bytes(),
                    ctype or "application/octet-stream",
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown route"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/eat":
                try:
                    data = self._read_json()
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                    return
                if on_eat:
                    on_eat(
                        data.get("side", "left"),
                        data.get("kind", "screenshot"),
                        data.get("title", "Screenshot"),
                        data.get("y"),
                    )
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if parsed.path != "/api/items":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown route"})
                return

            try:
                data = self._read_json()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                return

            kind = data.get("kind", "note")
            corner = data.get("corner", "web")
            tags = data.get("tags")
            title = data.get("title")

            def notify_enriched(updated: StashItem) -> None:
                bus.publish("item_updated", updated.to_dict())

            item: Optional[StashItem] = None
            if kind == "note":
                body = data.get("body", "")
                item = store.save_note(
                    body or title or "Untitled Note",
                    title=title or None,
                    corner=corner,
                    tags=tags,
                )
            elif kind == "link" and data.get("url"):
                item = store.save_url(
                    data["url"],
                    title=title or None,
                    corner=corner,
                    fetch_remote=bool(data.get("fetch_remote", True)),
                    on_enriched=notify_enriched,
                )
                if data.get("body"):
                    item = store.update_item(item.id, body=data["body"]) or item
            elif data.get("image_base64"):
                b64 = data["image_base64"]
                if "," in b64 and b64.startswith("data:"):
                    b64 = b64.split(",", 1)[1]
                raw = base64.b64decode(b64)
                ext = data.get("ext", ".png")
                if kind == "screenshot":
                    item = store.save_screenshot_bytes(raw, corner=corner, title=title, tags=tags)
                else:
                    item = store.save_image_bytes(raw, ext=ext, corner=corner, title=title, tags=tags)
            elif data.get("text"):
                saved = store.ingest_dropped_payload(text=data["text"], corner=corner)
                item = saved[0] if saved else None
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing payload"})
                return

            if not item:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Could not create item"})
                return

            bus.publish("item_created", item.to_dict())
            self._send_json(HTTPStatus.CREATED, {"item": item.to_dict()})

        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/api/items/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown route"})
                return
            item_id = parsed.path[len("/api/items/"):].strip("/")
            try:
                data = self._read_json()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                return

            updated = store.update_item(
                item_id,
                title=data.get("title"),
                body=data.get("body"),
                tags=data.get("tags"),
                pinned=data.get("pinned"),
                url=data.get("url"),
            )
            if not updated:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            bus.publish("item_updated", updated.to_dict())
            self._send_json(HTTPStatus.OK, {"item": updated.to_dict()})

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/api/items/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown route"})
                return
            item_id = parsed.path[len("/api/items/"):].strip("/")
            ok = store.delete_item(item_id, delete_file=True)
            if not ok:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            bus.publish("item_deleted", {"id": item_id})
            self._send_json(HTTPStatus.OK, {"deleted": item_id})

    return StashHandler


def start_web_server(
    store: StashStore,
    bus: Optional[EventBus] = None,
    port: int = DEFAULT_PORT,
    on_eat=None,
) -> tuple[ThreadingHTTPServer, EventBus]:
    """Start the local HTTP server on a background thread."""
    bus = bus or EventBus()
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(store, bus, on_eat=on_eat))
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, bus


if __name__ == "__main__":
    s = StashStore()
    srv, _ = start_web_server(s, port=DEFAULT_PORT)
    print(f"Stash workspace running at http://127.0.0.1:{DEFAULT_PORT} (vault: {s.vault_dir})")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.shutdown()

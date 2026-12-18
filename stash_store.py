"""Core storage layer for Stash: local files in ~/Stash + SQLite index."""

from __future__ import annotations

import base64
import contextlib
import html
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".avif"}


def get_vault_dir() -> Path:
    env_dir = os.environ.get("STASH_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return Path.home() / "Stash"


def slugify(text: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return (cleaned[:max_len] or "item")


def timestamp_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


@dataclass
class StashItem:
    id: str
    kind: str  # screenshot | photo | link | note | file
    title: str
    url: str
    body: str
    file_path: str
    thumb_path: str
    tags: list[str]
    corner: str  # left | right | swipe | web
    pinned: bool
    created_at: float
    updated_at: float
    meta: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "url": self.url,
            "body": self.body,
            "file_path": self.file_path,
            "thumb_path": self.thumb_path,
            "tags": self.tags,
            "corner": self.corner,
            "pinned": self.pinned,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "meta": self.meta,
        }


class StashStore:
    """Manages ~/Stash files and ~/Stash/stash.db."""

    def __init__(self, vault_dir: Optional[Path] = None) -> None:
        self.vault_dir = (vault_dir or get_vault_dir()).resolve()
        self.screenshots_dir = self.vault_dir / "screenshots"
        self.photos_dir = self.vault_dir / "photos"
        self.notes_dir = self.vault_dir / "notes"
        self.files_dir = self.vault_dir / "files"
        self.thumbs_dir = self.vault_dir / ".thumbs"
        self.db_path = self.vault_dir / "stash.db"
        self._lock = threading.RLock()
        self._ensure_layout()
        self._init_db()

    def _ensure_layout(self) -> None:
        for d in (
            self.vault_dir,
            self.screenshots_dir,
            self.photos_dir,
            self.notes_dir,
            self.files_dir,
            self.thumbs_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS items (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    file_path TEXT NOT NULL DEFAULT '',
                    thumb_path TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    corner TEXT NOT NULL DEFAULT 'left',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_created ON items(created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_kind ON items(kind)"
            )
            conn.commit()

    def _row_to_item(self, row: sqlite3.Row) -> StashItem:
        return StashItem(
            id=row["id"],
            kind=row["kind"],
            title=row["title"],
            url=row["url"],
            body=row["body"],
            file_path=row["file_path"],
            thumb_path=row["thumb_path"],
            tags=json.loads(row["tags_json"] or "[]"),
            corner=row["corner"],
            pinned=bool(row["pinned"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            meta=json.loads(row["meta_json"] or "{}"),
        )

    def _insert_item(self, item: StashItem) -> StashItem:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO items (
                    id, kind, title, url, body, file_path, thumb_path,
                    tags_json, corner, pinned, created_at, updated_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.id,
                    item.kind,
                    item.title,
                    item.url,
                    item.body,
                    item.file_path,
                    item.thumb_path,
                    json.dumps(item.tags),
                    item.corner,
                    1 if item.pinned else 0,
                    item.created_at,
                    item.updated_at,
                    json.dumps(item.meta),
                ),
            )
            conn.commit()
        self._sync_markdown_note(item)
        return item

    def _sync_markdown_note(self, item: StashItem) -> None:
        """Keep a clean Markdown mirror for notes and links in ~/Stash/notes/."""
        if item.kind not in ("note", "link"):
            return
        safe_name = f"{item.id}-{slugify(item.title)}.md"
        # Clean up any prior markdown file for this item id if renamed
        for old in self.notes_dir.glob(f"{item.id}-*.md"):
            if old.name != safe_name:
                old.unlink(missing_ok=True)
        lines = [
            "---",
            f"id: {item.id}",
            f"kind: {item.kind}",
            f"title: {json.dumps(item.title)}",
            f"tags: {json.dumps(item.tags)}",
            f"pinned: {str(item.pinned).lower()}",
        ]
        if item.url:
            lines.append(f"url: {item.url}")
        lines.extend(["---", "", f"# {item.title}", ""])
        if item.url:
            lines.extend([f"[{item.url}]({item.url})", ""])
        if item.body:
            lines.append(item.body)
        (self.notes_dir / safe_name).write_text("\n".join(lines), encoding="utf-8")

    # ------------------------------------------------------------------
    # CRUD & Queries
    # ------------------------------------------------------------------

    def list_items(
        self,
        kind: Optional[str] = None,
        tag: Optional[str] = None,
        query: Optional[str] = None,
        pinned_only: bool = False,
        limit: int = 300,
    ) -> list[StashItem]:
        sql = "SELECT * FROM items WHERE 1=1"
        params: list[Any] = []
        if kind and kind != "all":
            sql += " AND kind = ?"
            params.append(kind)
        if pinned_only:
            sql += " AND pinned = 1"
        if query:
            like = f"%{query.strip()}%"
            sql += " AND (title LIKE ? OR body LIKE ? OR url LIKE ? OR tags_json LIKE ?)"
            params.extend([like, like, like, like])
        sql += " ORDER BY pinned DESC, created_at DESC LIMIT ?"
        params.append(limit)

        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        items = [self._row_to_item(r) for r in rows]
        if tag:
            t_low = tag.strip().lower()
            items = [it for it in items if any(t.lower() == t_low for t in it.tags)]
        return items

    def get_item(self, item_id: str) -> Optional[StashItem]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return self._row_to_item(row) if row else None

    def update_item(
        self,
        item_id: str,
        *,
        title: Optional[str] = None,
        body: Optional[str] = None,
        tags: Optional[list[str]] = None,
        pinned: Optional[bool] = None,
        url: Optional[str] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> Optional[StashItem]:
        item = self.get_item(item_id)
        if not item:
            return None
        if title is not None:
            item.title = title.strip() or item.title
        if body is not None:
            item.body = body
        if tags is not None:
            cleaned = []
            seen = set()
            for t in tags:
                s = t.strip()
                if s and s.lower() not in seen:
                    seen.add(s.lower())
                    cleaned.append(s)
            item.tags = cleaned
        if pinned is not None:
            item.pinned = bool(pinned)
        if url is not None:
            item.url = url.strip()
        if meta is not None:
            item.meta = {**item.meta, **meta}
        item.updated_at = time.time()

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE items
                SET title = ?, url = ?, body = ?, tags_json = ?, pinned = ?, updated_at = ?, meta_json = ?
                WHERE id = ?
                """,
                (
                    item.title,
                    item.url,
                    item.body,
                    json.dumps(item.tags),
                    1 if item.pinned else 0,
                    item.updated_at,
                    json.dumps(item.meta),
                    item.id,
                ),
            )
            conn.commit()
        self._sync_markdown_note(item)
        return item

    def delete_item(self, item_id: str, delete_file: bool = True) -> bool:
        item = self.get_item(item_id)
        if not item:
            return False
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            conn.commit()
        if delete_file:
            for p_str in (item.file_path, item.thumb_path):
                if p_str:
                    p = Path(p_str)
                    if not p.is_absolute():
                        p = self.vault_dir / p
                    if p.exists() and self.vault_dir in p.resolve().parents:
                        p.unlink(missing_ok=True)
            for md in self.notes_dir.glob(f"{item.id}-*.md"):
                md.unlink(missing_ok=True)
        return True

    def stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) AS c FROM items GROUP BY kind"
            ).fetchall()
            pinned_count = conn.execute(
                "SELECT COUNT(*) FROM items WHERE pinned = 1"
            ).fetchone()[0]
            tag_rows = conn.execute("SELECT tags_json FROM items").fetchall()
        counts = {r["kind"]: r["c"] for r in rows}
        total = sum(counts.values())
        tag_counts: dict[str, int] = {}
        for r in tag_rows:
            for t in json.loads(r["tags_json"] or "[]"):
                tag_counts[t] = tag_counts.get(t, 0) + 1
        return {
            "total": total,
            "pinned": pinned_count,
            "counts": counts,
            "tags": sorted(
                [{"name": k, "count": v} for k, v in tag_counts.items()],
                key=lambda x: (-x["count"], x["name"].lower()),
            ),
            "vault_dir": str(self.vault_dir),
        }

    def export_bookmarks_html(self, dest_path: Optional[Path] = None) -> Path:
        """Export all saved links as standard Netscape bookmarks HTML (importable into browsers)."""
        links = self.list_items(kind="link", limit=5000)
        target = (dest_path or (self.vault_dir / "bookmarks.html")).expanduser().resolve()
        lines = [
            "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
            '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
            "<TITLE>Stash Bookmarks</TITLE>",
            "<H1>Stash Bookmarks</H1>",
            "<DL><p>",
            "  <DT><H3>Stash Links</H3>",
            "  <DL><p>",
        ]
        for it in links:
            if not it.url:
                continue
            add_date = int(it.created_at)
            safe_url = html.escape(it.url, quote=True)
            safe_title = html.escape(it.title or it.url)
            lines.append(
                f'    <DT><A HREF="{safe_url}" ADD_DATE="{add_date}">{safe_title}</A>'
            )
        lines.extend(["  </DL><p>", "</DL><p>"])
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return target

    # ------------------------------------------------------------------
    # Ingestion helpers (screenshots, photos, links, notes, files)
    # ------------------------------------------------------------------

    def save_screenshot_bytes(
        self,
        png_bytes: bytes,
        corner: str = "swipe",
        title: Optional[str] = None,
        tags: Optional[list[str]] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> StashItem:
        item_id = timestamp_id()
        rel = Path("screenshots") / f"screenshot-{item_id}.png"
        dest = self.vault_dir / rel
        dest.write_bytes(png_bytes)
        now = time.time()
        return self._insert_item(
            StashItem(
                id=item_id,
                kind="screenshot",
                title=title or f"Screenshot {time.strftime('%b %d, %H:%M')}",
                url="",
                body="",
                file_path=str(rel),
                thumb_path=str(rel),
                tags=tags or ["screenshot"],
                corner=corner,
                pinned=False,
                created_at=now,
                updated_at=now,
                meta=meta or {},
            )
        )

    def has_source_file(self, src_path: str | Path) -> bool:
        resolved = str(Path(src_path).expanduser().resolve())
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT meta_json FROM items WHERE kind = 'screenshot'"
            ).fetchall()
        for r in rows:
            try:
                m = json.loads(r["meta_json"] or "{}")
                if m.get("source_path") == resolved:
                    return True
            except Exception:
                continue
        return False

    def import_screenshot_file(
        self, src_path: str | Path, corner: str = "screenshot"
    ) -> Optional[StashItem]:
        """Copy an OS screenshot into ~/Stash/screenshots/ once (deduped by source_path)."""
        src = Path(src_path).expanduser().resolve()
        if not src.exists() or not src.is_file():
            return None
        if src.suffix.lower() not in IMAGE_EXTS:
            return None
        if src.stat().st_size == 0:
            return None
        if self.vault_dir in src.parents:
            return None
        if self.has_source_file(src):
            return None

        item_id = timestamp_id()
        dest_name = src.name if not (self.screenshots_dir / src.name).exists() else f"{src.stem}-{item_id}{src.suffix.lower()}"
        rel = Path("screenshots") / dest_name
        dest = self.vault_dir / rel
        shutil.copy2(src, dest)
        st = src.stat()
        now = float(st.st_mtime or time.time())
        return self._insert_item(
            StashItem(
                id=item_id,
                kind="screenshot",
                title=src.stem.replace("_", " "),
                url="",
                body="",
                file_path=str(rel),
                thumb_path=str(rel),
                tags=["screenshot"],
                corner=corner,
                pinned=False,
                created_at=now,
                updated_at=now,
                meta={"source_path": str(src)},
            )
        )

    def save_image_bytes(
        self,
        data: bytes,
        ext: str = ".png",
        corner: str = "left",
        title: Optional[str] = None,
        source_url: str = "",
        tags: Optional[list[str]] = None,
    ) -> StashItem:
        item_id = timestamp_id()
        ext = ext if ext.startswith(".") else f".{ext}"
        if ext.lower() not in IMAGE_EXTS:
            ext = ".png"
        rel = Path("photos") / f"photo-{item_id}{ext.lower()}"
        (self.vault_dir / rel).write_bytes(data)
        now = time.time()
        return self._insert_item(
            StashItem(
                id=item_id,
                kind="photo",
                title=title or f"Photo {time.strftime('%b %d, %H:%M')}",
                url=source_url,
                body="",
                file_path=str(rel),
                thumb_path=str(rel),
                tags=tags or ["photo"],
                corner=corner,
                pinned=False,
                created_at=now,
                updated_at=now,
                meta={"source_url": source_url} if source_url else {},
            )
        )

    def save_note(
        self,
        text: str,
        title: Optional[str] = None,
        corner: str = "left",
        tags: Optional[list[str]] = None,
    ) -> StashItem:
        item_id = timestamp_id()
        clean = text.strip()
        first_line = clean.splitlines()[0].lstrip("# ").strip() if clean else "Quick Note"
        derived_title = title or (first_line[:72] or "Quick Note")
        now = time.time()
        return self._insert_item(
            StashItem(
                id=item_id,
                kind="note",
                title=derived_title,
                url="",
                body=clean,
                file_path="",
                thumb_path="",
                tags=tags or ["note"],
                corner=corner,
                pinned=False,
                created_at=now,
                updated_at=now,
                meta={},
            )
        )

    def save_local_file(self, src_path: str | Path, corner: str = "left") -> StashItem:
        src = Path(src_path).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"File not found: {src}")
        item_id = timestamp_id()
        ext = src.suffix.lower()
        is_img = ext in IMAGE_EXTS
        target_dir = self.photos_dir if is_img else self.files_dir
        dest_name = f"{slugify(src.stem)}-{item_id}{ext}"
        dest = target_dir / dest_name
        shutil.copy2(src, dest)
        rel = dest.relative_to(self.vault_dir)
        now = time.time()
        return self._insert_item(
            StashItem(
                id=item_id,
                kind="photo" if is_img else "file",
                title=src.name,
                url="",
                body="",
                file_path=str(rel),
                thumb_path=str(rel) if is_img else "",
                tags=["photo"] if is_img else ["file"],
                corner=corner,
                pinned=False,
                created_at=now,
                updated_at=now,
                meta={"original_path": str(src), "size_bytes": dest.stat().st_size},
            )
        )

    def save_url(
        self,
        url: str,
        title: Optional[str] = None,
        corner: str = "left",
        fetch_remote: bool = True,
        on_enriched: Optional[Callable[[StashItem], None]] = None,
    ) -> StashItem:
        """Save a URL immediately as a link (or data-URI photo), and optionally enrich metadata."""
        url = url.strip()
        if url.startswith("data:image/"):
            return self._save_data_image_uri(url, corner=corner, title=title)

        parsed = urllib.parse.urlparse(url)
        domain = parsed.netloc.removeprefix("www.")
        path_ext = Path(parsed.path).suffix.lower()

        # Quick check if the URL itself looks directly like an image
        if fetch_remote and path_ext in IMAGE_EXTS:
            try:
                data, ctype = _http_get_bytes(url, max_bytes=25 * 1024 * 1024)
                if ctype.startswith("image/"):
                    ext = mimetypes.guess_extension(ctype.split(";")[0].strip()) or path_ext
                    name = Path(parsed.path).stem or domain or "Image"
                    return self.save_image_bytes(
                        data,
                        ext=ext,
                        corner=corner,
                        title=title or name,
                        source_url=url,
                    )
            except Exception:
                pass

        item_id = timestamp_id()
        now = time.time()
        fallback_title = title or domain or url[:64]
        item = self._insert_item(
            StashItem(
                id=item_id,
                kind="link",
                title=fallback_title,
                url=url,
                body="",
                file_path="",
                thumb_path="",
                tags=["link", domain] if domain else ["link"],
                corner=corner,
                pinned=False,
                created_at=now,
                updated_at=now,
                meta={"domain": domain},
            )
        )

        if fetch_remote:
            t = threading.Thread(
                target=self._enrich_url_worker,
                args=(item.id, url, title, on_enriched),
                daemon=True,
            )
            t.start()

        return item

    def _save_data_image_uri(
        self, data_uri: str, corner: str = "left", title: Optional[str] = None
    ) -> StashItem:
        header, _, payload = data_uri.partition(",")
        mime = header[5:].split(";")[0].strip().lower()
        ext = mimetypes.guess_extension(mime) or ".png"
        if ";base64" in header:
            raw = base64.b64decode(payload)
        else:
            raw = urllib.parse.unquote_to_bytes(payload)
        return self.save_image_bytes(raw, ext=ext, corner=corner, title=title)

    def _enrich_url_worker(
        self,
        item_id: str,
        url: str,
        explicit_title: Optional[str],
        on_enriched: Optional[Callable[[StashItem], None]],
    ) -> None:
        try:
            raw, ctype = _http_get_bytes(url, max_bytes=2 * 1024 * 1024)
        except Exception:
            return

        # If the URL actually resolved to an image (e.g. CDN image URL without extension)
        if ctype.startswith("image/"):
            try:
                ext = mimetypes.guess_extension(ctype.split(";")[0].strip()) or ".png"
                rel = Path("photos") / f"photo-{item_id}{ext}"
                (self.vault_dir / rel).write_bytes(raw)
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE items SET kind = 'photo', file_path = ?, thumb_path = ?, tags_json = ? WHERE id = ?",
                        (str(rel), str(rel), json.dumps(["photo"]), item_id),
                    )
                    conn.commit()
                for md in self.notes_dir.glob(f"{item_id}-*.md"):
                    md.unlink(missing_ok=True)
                updated = self.get_item(item_id)
                if updated and on_enriched:
                    on_enriched(updated)
            except Exception:
                pass
            return

        if "html" not in ctype:
            return

        text = raw.decode("utf-8", errors="replace")
        meta_info = _extract_html_meta(text, url)
        new_title = explicit_title or meta_info.get("title")
        desc = meta_info.get("description", "")
        og_image = meta_info.get("image", "")
        thumb_rel = ""

        if og_image:
            try:
                img_bytes, img_ctype = _http_get_bytes(og_image, max_bytes=4 * 1024 * 1024)
                if img_ctype.startswith("image/"):
                    ext = mimetypes.guess_extension(img_ctype.split(";")[0].strip()) or ".jpg"
                    rel = Path(".thumbs") / f"thumb-{item_id}{ext}"
                    (self.vault_dir / rel).write_bytes(img_bytes)
                    thumb_rel = str(rel)
            except Exception:
                pass

        item = self.get_item(item_id)
        if not item:
            return
        updated_meta = {**item.meta, **meta_info}
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE items
                SET title = ?, body = ?, thumb_path = ?, updated_at = ?, meta_json = ?
                WHERE id = ?
                """,
                (
                    new_title or item.title,
                    item.body or desc,
                    thumb_rel or item.thumb_path,
                    time.time(),
                    json.dumps(updated_meta),
                    item_id,
                ),
            )
            conn.commit()
        updated = self.get_item(item_id)
        if updated:
            self._sync_markdown_note(updated)
            if on_enriched:
                on_enriched(updated)

    def ingest_dropped_payload(
        self,
        *,
        uris: Optional[list[str]] = None,
        text: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        corner: str = "left",
        fetch_remote: bool = True,
    ) -> list[StashItem]:
        """Unified drop handler for Wayland DND / clipboard / API drops."""
        saved: list[StashItem] = []

        if image_bytes:
            saved.append(self.save_image_bytes(image_bytes, corner=corner))
            return saved

        if uris:
            for raw_uri in uris:
                u = raw_uri.strip()
                if not u:
                    continue
                if u.startswith("file://"):
                    local_p = urllib.parse.unquote(urllib.parse.urlparse(u).path)
                    try:
                        saved.append(self.save_local_file(local_p, corner=corner))
                    except FileNotFoundError:
                        pass
                elif u.startswith(("http://", "https://", "data:image/")):
                    saved.append(
                        self.save_url(u, corner=corner, fetch_remote=fetch_remote)
                    )
                else:
                    saved.append(self.save_note(u, corner=corner))
            if saved:
                return saved

        if text:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            # Firefox/Chromium sometimes drop text/x-moz-url as "URL\nTitle"
            if (
                len(lines) == 2
                and lines[0].startswith(("http://", "https://"))
                and not lines[1].startswith(("http://", "https://"))
            ):
                saved.append(
                    self.save_url(
                        lines[0],
                        title=lines[1],
                        corner=corner,
                        fetch_remote=fetch_remote,
                    )
                )
                return saved

            # Single or multiple URLs / file URIs in text
            if lines and all(
                ln.startswith(("http://", "https://", "file://", "data:image/"))
                for ln in lines
            ):
                return self.ingest_dropped_payload(
                    uris=lines, corner=corner, fetch_remote=fetch_remote
                )

            # Plain text note
            saved.append(self.save_note(text, corner=corner))
        return saved

    def ingest_mime_bytes(
        self,
        mime: str,
        raw: bytes,
        corner: str = "left",
        fetch_remote: bool = True,
        on_enriched: Optional[Callable[[StashItem], None]] = None,
    ) -> list[StashItem]:
        """Decode raw Wayland/X11 DND MIME payload (UTF-16LE moz-url, uri-list, html img, image/*, text)."""
        m = mime.split(";")[0].strip().lower()
        if m.startswith("image/"):
            ext = mimetypes.guess_extension(m) or ".png"
            return [self.save_image_bytes(raw, ext=ext, corner=corner)]

        if m == "text/x-moz-url":
            # Firefox & Chromium frequently encode text/x-moz-url as UTF-16LE ("URL\nTitle")
            if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:16]:
                text = raw.decode("utf-16", errors="replace")
            else:
                text = raw.decode("utf-8", errors="replace")
            text = text.lstrip("\ufeff").strip()
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if lines and lines[0].startswith(("http://", "https://")):
                title = lines[1] if len(lines) > 1 else None
                return [
                    self.save_url(
                        lines[0],
                        title=title,
                        corner=corner,
                        fetch_remote=fetch_remote,
                        on_enriched=on_enriched,
                    )
                ]

        if m == "text/html":
            text = raw.decode("utf-8", errors="replace")
            m_href = re.search(r'<a[^>]+href=["\']([^"\']+)["\']', text, re.IGNORECASE)
            if m_href:
                url = html.unescape(m_href.group(1))
                return [
                    self.save_url(
                        url,
                        corner=corner,
                        fetch_remote=fetch_remote,
                        on_enriched=on_enriched,
                    )
                ]
            m_img = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', text, re.IGNORECASE)
            if m_img:
                url = html.unescape(m_img.group(1))
                return [
                    self.save_url(
                        url,
                        corner=corner,
                        fetch_remote=fetch_remote,
                        on_enriched=on_enriched,
                    )
                ]

        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return []
        return self.ingest_dropped_payload(
            text=text, corner=corner, fetch_remote=fetch_remote
        )


def _http_get_bytes(url: str, max_bytes: int = 2 * 1024 * 1024, timeout: float = 6.0) -> tuple[bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Stash/1.0",
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        data = resp.read(max_bytes)
        return data, ctype


def _extract_html_meta(html_text: str, base_url: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    m_title = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    if m_title:
        meta["title"] = re.sub(r"\s+", " ", html.unescape(m_title.group(1))).strip()

    for m in re.finditer(r"<meta\s+([^>]+)>", html_text, re.IGNORECASE):
        attrs_raw = m.group(1)
        attrs = dict(
            (k.lower(), html.unescape(v))
            for k, v in re.findall(r'([a-zA-Z0-9_:-]+)\s*=\s*["\']([^"\']*)["\']', attrs_raw)
        )
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content", "").strip()
        if not key or not content:
            continue
        if key in ("og:title", "twitter:title") and "og_title" not in meta:
            meta["og_title"] = content
            meta["title"] = content
        elif key in ("og:description", "description", "twitter:description") and "description" not in meta:
            meta["description"] = content
        elif key in ("og:image", "twitter:image") and "image" not in meta:
            meta["image"] = urllib.parse.urljoin(base_url, content)
        elif key == "og:site_name":
            meta["site_name"] = content
    return meta

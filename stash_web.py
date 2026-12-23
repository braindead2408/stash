"""Local HTTP server + Notion-style workspace API for Stash."""

from __future__ import annotations

import base64
import hmac
import html
import json
import mimetypes
import os
import queue
import secrets
import stat
import tempfile
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from stash_store import StashItem, StashStore, get_vault_dir

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_PORT = int(os.environ.get("STASH_PORT", "1111"))

TOKEN_FILENAME = ".api-token"
SESSION_COOKIE = "stash_session"
SESSION_TTL_SECONDS = 24 * 60 * 60
MAX_SESSIONS = 64
TICKET_TTL_SECONDS = 30.0
MAX_TICKETS = 16
MAX_BODY_BYTES = 64 * 1024 * 1024
ALLOWED_VAULT_SUBDIRS = ("screenshots", "photos", "notes", "files", ".thumbs")

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


def get_token_path(vault_dir: Optional[Path] = None) -> Path:
    base = (vault_dir or get_vault_dir()).resolve()
    return base / TOKEN_FILENAME


def _read_token_fd(fd: int, path: Path, fix_perms: bool = False) -> str:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError(f"Refusing non-regular token file: {path}")
    if st.st_uid != os.getuid():
        raise PermissionError(f"Refusing token file not owned by current user: {path}")
    if fix_perms and (st.st_mode & 0o077) != 0:
        os.fchmod(fd, 0o600)
    raw = os.read(fd, 4096)
    return raw.decode("utf-8", errors="ignore").strip()


def load_api_token(vault_dir: Optional[Path] = None) -> Optional[str]:
    """Read the per-vault API token without following symlinks."""
    path = get_token_path(vault_dir)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PermissionError(f"Cannot safely open token file {path}: {exc}") from exc
    try:
        token = _read_token_fd(fd, path, fix_perms=False)
        return token or None
    finally:
        os.close(fd)


def ensure_api_token(vault_dir: Optional[Path] = None) -> str:
    """Return the per-vault API token, creating it with mode 0600 if absent."""
    base = (vault_dir or get_vault_dir()).resolve()
    base.mkdir(parents=True, exist_ok=True)
    path = base / TOKEN_FILENAME

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        token = secrets.token_urlsafe(32)
        try:
            wfd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except FileExistsError:
            existing = load_api_token(base)
            if existing:
                return existing
            raise PermissionError(f"Token file appeared empty or unreadable: {path}")
        try:
            os.fchmod(wfd, 0o600)
            os.write(wfd, (token + "\n").encode("ascii"))
        finally:
            os.close(wfd)
        return token
    except OSError as exc:
        raise PermissionError(f"Cannot safely open token file {path}: {exc}") from exc

    try:
        token = _read_token_fd(fd, path, fix_perms=True)
    finally:
        os.close(fd)

    if token:
        return token

    # Replace empty regular file atomically with a fresh token (mode 0600)
    token = secrets.token_urlsafe(32)
    tfd, tmp_name = tempfile.mkstemp(dir=base, prefix=".api-token.")
    try:
        os.fchmod(tfd, 0o600)
        os.write(tfd, (token + "\n").encode("ascii"))
        os.close(tfd)
        tfd = -1
        os.replace(tmp_name, path)
    except Exception:
        if tfd >= 0:
            os.close(tfd)
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return token


def build_auth_headers(vault_dir: Optional[Path] = None) -> dict[str, str]:
    """Return Authorization header for local clients, or {} if token unavailable."""
    try:
        token = load_api_token(vault_dir)
    except PermissionError:
        return {}
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def _render_unlock_page(error: str = "", token_path: Optional[Path] = None) -> bytes:
    err_html = (
        f'<p class="err" role="alert" id="tokenError">{html.escape(error)}</p>'
        if error
        else ""
    )
    described_by = ' aria-describedby="tokenHint tokenError"' if error else ' aria-describedby="tokenHint"'
    token_hint = html.escape(str(token_path)) if token_path else "~/Stash/.api-token"
    doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Stash — Unlock</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #18181b;
      --surface: #1c1c20;
      --input: #1a1a1f;
      --border: #31313a;
      --border-strong: #43434f;
      --text: #f0f0f2;
      --text-muted: #b8b6b1;
      --accent: #2563eb;
      --accent-hover: #1d4ed8;
      --focus-ring: #7cb5ff;
      --danger: #fca5a5;
      --danger-bg: #3a2225;
      --danger-border: rgba(252, 165, 165, 0.35);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{
      margin: 0; min-height: 100vh; display: grid; place-items: center;
      padding: 20px; background: var(--bg); color: var(--text);
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 14px; line-height: 1.5; caret-color: var(--focus-ring);
      -webkit-font-smoothing: antialiased;
    }}
    .card {{
      width: min(400px, 100%); padding: 28px; border-radius: 14px;
      background: var(--surface); border: 1px solid var(--border-strong);
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
    }}
    .brand {{
      display: flex; align-items: center; gap: 10px; margin-bottom: 14px;
    }}
    .brand-mark {{ width: 32px; height: 32px; border-radius: 9px; flex: 0 0 32px; }}
    h1 {{ margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }}
    .hint {{ margin: 0 0 18px; color: var(--text-muted); font-size: 13px; }}
    code {{
      color: var(--text); background: #2e2e36; padding: 1px 5px;
      border-radius: 4px; font-family: var(--mono); font-size: 12px;
      overflow-wrap: anywhere;
    }}
    label {{
      display: block; margin-bottom: 6px; font-size: 12.5px;
      font-weight: 600; color: var(--text-muted);
    }}
    input {{
      width: 100%; min-height: 40px; padding: 9px 12px; margin-bottom: 14px;
      border-radius: 8px; border: 1px solid var(--border); background: var(--input);
      color: var(--text); font-size: 14px;
    }}
    input:focus-visible, button:focus-visible {{
      outline: 2px solid var(--focus-ring); outline-offset: 2px;
    }}
    button {{
      width: 100%; min-height: 42px; padding: 10px 14px; border: 0; border-radius: 8px;
      background: var(--accent); color: #fff; font-weight: 600; font-size: 14px;
      cursor: pointer; transition: background-color 0.14s ease;
    }}
    button:hover {{ background: var(--accent-hover); }}
    .err {{
      margin: 0 0 14px; padding: 10px 12px; border-radius: 8px;
      background: var(--danger-bg); border: 1px solid var(--danger-border);
      color: var(--danger); font-size: 13px;
    }}
    @media (prefers-reduced-motion: reduce) {{
      button {{ transition: none; }}
    }}
  </style>
</head>
<body>
  <form class="card" method="post" action="/api/auth">
    <div class="brand">
      <svg class="brand-mark" viewBox="0 0 64 64" aria-hidden="true">
        <defs>
          <linearGradient id="unlockBrandBg" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stop-color="#2563eb"/>
            <stop offset="100%" stop-color="#7c3aed"/>
          </linearGradient>
        </defs>
        <rect x="2" y="2" width="60" height="60" rx="16" fill="url(#unlockBrandBg)"/>
        <path d="M18 24 L22 12 L30 21 Z" fill="#1e1b4b"/>
        <path d="M46 24 L42 12 L34 21 Z" fill="#1e1b4b"/>
        <path d="M20 22 L22.5 15 L27.5 21 Z" fill="#f472b6"/>
        <path d="M44 22 L41.5 15 L36.5 21 Z" fill="#f472b6"/>
        <circle cx="32" cy="35" r="17" fill="#ffe8dc"/>
        <path d="M15 33 C17 19, 47 19, 49 33 C44 28, 39 32, 37 33 C34 28, 30 28, 27 33 C24 28, 19 29, 15 33 Z" fill="#2e294e"/>
        <circle cx="25" cy="36" r="3.4" fill="#2563eb"/>
        <circle cx="39" cy="36" r="3.4" fill="#2563eb"/>
        <circle cx="24" cy="35" r="1.2" fill="#ffffff"/>
        <circle cx="38" cy="35" r="1.2" fill="#ffffff"/>
        <path d="M28 42 Q32 47 36 42 Z" fill="#be123c"/>
      </svg>
      <h1>Unlock Stash</h1>
    </div>
    <p class="hint" id="tokenHint">Run <code>stash browser</code> to open an authenticated session, or paste your access token from <code>{token_hint}</code>.</p>
    {err_html}
    <label for="tokenInput">Access token</label>
    <input id="tokenInput" type="password" name="token" placeholder="Paste token" autocomplete="current-password" required autofocus{described_by} />
    <button type="submit">Unlock workspace</button>
  </form>
</body>
</html>
"""
    return doc.encode("utf-8")


class AuthState:
    """In-memory bearer token verification, sessions, and single-use login tickets."""

    def __init__(self, api_token: str) -> None:
        if not api_token:
            raise ValueError("api_token must not be empty")
        self._api_token_bytes = api_token.encode("utf-8")
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._tickets: dict[str, float] = {}

    def verify_token(self, candidate: str) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self._api_token_bytes)

    def _prune(self, bucket: dict[str, float], now: float) -> None:
        expired = [k for k, exp in bucket.items() if exp <= now]
        for k in expired:
            bucket.pop(k, None)

    def create_session(self) -> str:
        now = time.monotonic()
        session_id = secrets.token_urlsafe(32)
        with self._lock:
            self._prune(self._sessions, now)
            while len(self._sessions) >= MAX_SESSIONS:
                oldest = min(self._sessions, key=self._sessions.get)
                self._sessions.pop(oldest, None)
            self._sessions[session_id] = now + SESSION_TTL_SECONDS
        return session_id

    def verify_session(self, candidate: str) -> bool:
        if not candidate:
            return False
        now = time.monotonic()
        cand_bytes = candidate.encode("utf-8")
        matched = False
        with self._lock:
            self._prune(self._sessions, now)
            for key in self._sessions:
                if hmac.compare_digest(cand_bytes, key.encode("utf-8")):
                    matched = True
        return matched

    def revoke_session(self, candidate: str) -> None:
        if not candidate:
            return
        cand_bytes = candidate.encode("utf-8")
        with self._lock:
            to_remove = [
                k for k in self._sessions if hmac.compare_digest(cand_bytes, k.encode("utf-8"))
            ]
            for k in to_remove:
                self._sessions.pop(k, None)

    def create_ticket(self) -> str:
        now = time.monotonic()
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            self._prune(self._tickets, now)
            while len(self._tickets) >= MAX_TICKETS:
                oldest = min(self._tickets, key=self._tickets.get)
                self._tickets.pop(oldest, None)
            self._tickets[ticket] = now + TICKET_TTL_SECONDS
        return ticket

    def consume_ticket(self, candidate: str) -> bool:
        if not candidate:
            return False
        now = time.monotonic()
        cand_bytes = candidate.encode("utf-8")
        matched_key: Optional[str] = None
        with self._lock:
            self._prune(self._tickets, now)
            for key in self._tickets:
                if hmac.compare_digest(cand_bytes, key.encode("utf-8")):
                    matched_key = key
            if matched_key is not None:
                self._tickets.pop(matched_key, None)
        return matched_key is not None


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


def make_handler(
    store: StashStore,
    bus: EventBus,
    on_eat=None,
    auth: Optional[AuthState] = None,
):
    auth_state = auth or AuthState(ensure_api_token(store.vault_dir))
    allowed_vault_roots = [
        (store.vault_dir / name).resolve() for name in ALLOWED_VAULT_SUBDIRS
    ]

    class StashHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep daemon stdout clean
            return

        def _send_security_headers(self, *, csp: Optional[str] = None) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            if csp:
                self.send_header("Content-Security-Policy", csp)

        def _send_json(
            self,
            status: int,
            data: Any,
            extra_headers: Optional[dict[str, str]] = None,
        ) -> None:
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers()
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(
            self,
            status: int,
            raw: bytes,
            ctype: str,
            *,
            csp: Optional[str] = None,
            extra_headers: Optional[dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers(csp=csp)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_redirect(
            self, location: str, extra_headers: Optional[dict[str, str]] = None
        ) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self._send_security_headers()
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def _session_cookie_header(self, session_id: str) -> str:
            return f"{SESSION_COOKIE}={session_id}; HttpOnly; SameSite=Strict; Path=/"

        def _clear_cookie_header(self) -> str:
            return f"{SESSION_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"

        def _is_loopback_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if not host:
                return False
            server_port = str(self.server.server_address[1])
            if host in _LOOPBACK_HOSTS:
                return True
            if host.startswith("["):
                end = host.find("]")
                if end == -1:
                    return False
                hostname = host[: end + 1]
                rest = host[end + 1 :]
            else:
                hostname, sep, port_str = host.partition(":")
                rest = f":{port_str}" if sep else ""
            if hostname not in _LOOPBACK_HOSTS:
                return False
            if not rest:
                return True
            if not rest.startswith(":"):
                return False
            return rest[1:] == server_port

        def _is_same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            origin = origin.strip().lower()
            if not origin or origin == "null":
                return False
            parsed = urllib.parse.urlparse(origin)
            if parsed.scheme != "http" or not parsed.hostname:
                return False
            host = parsed.hostname
            if host not in {"127.0.0.1", "localhost", "::1"}:
                return False
            server_port = self.server.server_address[1]
            if parsed.port is not None and parsed.port != server_port:
                return False
            return True

        def _has_valid_bearer(self) -> bool:
            auth_hdr = self.headers.get("Authorization") or ""
            scheme, _, value = auth_hdr.strip().partition(" ")
            if scheme.lower() != "bearer":
                return False
            return auth_state.verify_token(value.strip())

        def _get_session_cookie(self) -> str:
            raw = self.headers.get("Cookie")
            if not raw:
                return ""
            jar = SimpleCookie()
            try:
                jar.load(raw)
            except CookieError:
                return ""
            morsel = jar.get(SESSION_COOKIE)
            return morsel.value if morsel else ""

        def _is_authenticated(self) -> bool:
            if self._has_valid_bearer():
                return True
            return auth_state.verify_session(self._get_session_cookie())

        def _read_body(self) -> bytes:
            raw_len = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("Request body size out of range")
            if length == 0:
                return b""
            return self.rfile.read(length)

        def _read_json(self) -> dict[str, Any]:
            raw = self._read_body()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            if not self._is_loopback_host():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host"})
                return

            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/auth":
                qs = urllib.parse.parse_qs(parsed.query)
                ticket = qs.get("ticket", [""])[0]
                if not auth_state.consume_ticket(ticket):
                    self._send_bytes(
                        HTTPStatus.UNAUTHORIZED,
                        _render_unlock_page(
                            "Invalid or expired login link.",
                            token_path=get_token_path(store.vault_dir),
                        ),
                        "text/html; charset=utf-8",
                    )
                    return
                session_id = auth_state.create_session()
                self._send_redirect(
                    "/",
                    extra_headers={"Set-Cookie": self._session_cookie_header(session_id)},
                )
                return

            if path == "/" or path == "/index.html":
                if not self._is_authenticated():
                    self._send_bytes(
                        HTTPStatus.UNAUTHORIZED,
                        _render_unlock_page(token_path=get_token_path(store.vault_dir)),
                        "text/html; charset=utf-8",
                    )
                    return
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

            if not self._is_authenticated():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
                return

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "keep-alive")
                self._send_security_headers()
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
                    not any(root in target.parents for root in allowed_vault_roots)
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
                    csp="default-src 'none'; style-src 'unsafe-inline'",
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown route"})

        def do_POST(self) -> None:
            if not self._is_loopback_host() or not self._is_same_origin():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                return

            parsed = urllib.parse.urlparse(self.path)

            if parsed.path == "/api/auth":
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                is_form = ctype == "application/x-www-form-urlencoded"
                try:
                    raw = self._read_body()
                    if is_form:
                        form = urllib.parse.parse_qs(raw.decode("utf-8"))
                        candidate = form.get("token", [""])[0].strip()
                    else:
                        data = json.loads(raw.decode("utf-8")) if raw else {}
                        candidate = str(data.get("token", "")).strip()
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid request: {exc}"})
                    return

                if not auth_state.verify_token(candidate):
                    if is_form:
                        self._send_bytes(
                            HTTPStatus.UNAUTHORIZED,
                            _render_unlock_page(
                                "Invalid access token.",
                                token_path=get_token_path(store.vault_dir),
                            ),
                            "text/html; charset=utf-8",
                        )
                    else:
                        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid token"})
                    return

                session_id = auth_state.create_session()
                cookie = self._session_cookie_header(session_id)
                if is_form:
                    self._send_redirect("/", extra_headers={"Set-Cookie": cookie})
                else:
                    self._send_json(HTTPStatus.OK, {"ok": True}, extra_headers={"Set-Cookie": cookie})
                return

            if parsed.path == "/api/logout":
                auth_state.revoke_session(self._get_session_cookie())
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True},
                    extra_headers={"Set-Cookie": self._clear_cookie_header()},
                )
                return

            if parsed.path == "/api/auth/ticket":
                if not self._has_valid_bearer():
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
                    return
                ticket = auth_state.create_ticket()
                self._send_json(
                    HTTPStatus.OK,
                    {"ticket": ticket, "expires_in": int(TICKET_TTL_SECONDS)},
                )
                return

            if not self._is_authenticated():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
                return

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
            if not self._is_loopback_host() or not self._is_same_origin():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                return
            if not self._is_authenticated():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
                return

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
            if not self._is_loopback_host() or not self._is_same_origin():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                return
            if not self._is_authenticated():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
                return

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
    auth_token: Optional[str] = None,
) -> tuple[ThreadingHTTPServer, EventBus]:
    """Start the authenticated local HTTP server on a background thread."""
    bus = bus or EventBus()
    token = ensure_api_token(store.vault_dir) if auth_token is None else auth_token
    auth_state = AuthState(token)
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(
        ("127.0.0.1", port),
        make_handler(store, bus, on_eat=on_eat, auth=auth_state),
    )
    server.auth_token = token  # type: ignore[attr-defined]
    server.token_path = get_token_path(store.vault_dir)  # type: ignore[attr-defined]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, bus


if __name__ == "__main__":
    s = StashStore()
    srv, _ = start_web_server(s, port=DEFAULT_PORT)
    print(f"Stash workspace running at http://127.0.0.1:{DEFAULT_PORT} (vault: {s.vault_dir})")
    print(f"Auth token stored at {srv.token_path} (mode 0600)")
    print("Run `./stash browser` to open an authenticated browser session.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.shutdown()

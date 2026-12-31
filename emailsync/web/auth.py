"""Web UI login, session cookies and cross-site request forgery protection."""

import hashlib
import hmac
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException, Request

log = logging.getLogger(__name__)

SESSION_COOKIE = "emailsync_session"
SESSION_MAX_AGE_SECONDS = 30 * 24 * 3600
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"
PUBLIC_PATHS = {"/healthz", "/login"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOGIN_FAILURE_WINDOW_SECONDS = 300
LOGIN_FAILURE_LIMIT = 10


def _read_or_create(path: Path, generate) -> str:
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    value = generate()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text().strip()
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")
    return value


def safe_next(value: str | None) -> str:
    value = str(value or "")
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return "/"
    return value


class WebAuth:
    def __init__(self, password: str | None, data_dir: Path):
        self.password_file = data_dir / "admin-password"
        if password:
            self._password = password
        else:
            created = not self.password_file.exists()
            self._password = _read_or_create(self.password_file, lambda: secrets.token_urlsafe(18))
            if created:
                log.warning(
                    "No EMAIL_SYNC_PASSWORD set; generated a web UI password in %s", self.password_file
                )
        if not self._password:
            raise ValueError("The web UI password must not be empty.")
        key = _read_or_create(data_dir / "session.key", lambda: secrets.token_hex(32))
        password_digest = hashlib.sha256(self._password.encode()).digest()
        self._key = hmac.new(bytes.fromhex(key), b"session:" + password_digest, hashlib.sha256).digest()
        self._failures: dict[str, list[float]] = {}

    def _sign(self, purpose: str, value: str) -> str:
        return hmac.new(self._key, f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()

    def check_password(self, candidate: str) -> bool:
        expected = hashlib.sha256(self._password.encode()).digest()
        return hmac.compare_digest(hashlib.sha256(str(candidate).encode()).digest(), expected)

    def login_blocked(self, client: str) -> bool:
        now = time.time()
        recent = [at for at in self._failures.get(client, []) if now - at < LOGIN_FAILURE_WINDOW_SECONDS]
        self._failures[client] = recent
        return len(recent) >= LOGIN_FAILURE_LIMIT

    def record_failure(self, client: str) -> None:
        self._failures.setdefault(client, []).append(time.time())

    def clear_failures(self, client: str) -> None:
        self._failures.pop(client, None)

    def issue_session(self) -> str:
        value = f"{int(time.time())}.{secrets.token_hex(16)}"
        return f"{value}.{self._sign('session', value)}"

    def valid_session(self, cookie: str | None) -> bool:
        if not cookie or cookie.count(".") != 2:
            return False
        issued, nonce, signature = cookie.split(".")
        if not hmac.compare_digest(signature, self._sign("session", f"{issued}.{nonce}")):
            return False
        try:
            age = time.time() - int(issued)
        except ValueError:
            return False
        return 0 <= age < SESSION_MAX_AGE_SECONDS

    def csrf_token(self, cookie: str) -> str:
        return self._sign("csrf", cookie)

    def valid_csrf(self, cookie: str, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(str(token), self.csrf_token(cookie))


def _origin_of(url: str) -> str | None:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def same_origin(request: Request) -> bool:
    """Reject browser requests sent from another site (CSRF), using Origin, Referer and Fetch Metadata."""
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return False
    expected = {f"{request.url.scheme}://{request.url.netloc}".lower()}
    host = request.headers.get("host")
    if host:
        expected.update({f"http://{host}".lower(), f"https://{host}".lower()})
    origin = request.headers.get("origin")
    if origin is not None:
        return origin.lower() in expected
    referer = request.headers.get("referer")
    if referer:
        return _origin_of(referer) in expected
    return True


def wants_html(request: Request) -> bool:
    return (
        request.method in SAFE_METHODS
        and not request.url.path.startswith("/api/")
        and request.headers.get("x-requested-with") != "fetch"
        and "text/html" in request.headers.get("accept", "text/html")
    )


async def require_auth(request: Request) -> None:
    auth: WebAuth = request.app.state.auth
    path = request.url.path
    unsafe = request.method not in SAFE_METHODS
    if unsafe and not same_origin(request):
        raise HTTPException(status_code=403, detail="Cross-site request blocked.")
    if path in PUBLIC_PATHS:
        return
    cookie = request.cookies.get(SESSION_COOKIE)
    if not auth.valid_session(cookie):
        if wants_html(request):
            target = path + (f"?{request.url.query}" if request.url.query else "")
            raise HTTPException(
                status_code=303,
                headers={"Location": "/login?" + urlencode({"next": target})},
            )
        raise HTTPException(status_code=401, detail="Sign in to Email Sync first.")
    request.state.csrf_token = auth.csrf_token(cookie)
    if not unsafe:
        return
    if path.startswith("/api/"):
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        multipart_upload = path == "/api/uploads" and content_type == "multipart/form-data"
        if content_type != "application/json" and not multipart_upload:
            raise HTTPException(status_code=415, detail="Send JSON with Content-Type: application/json.")
    token = request.headers.get(CSRF_HEADER)
    if token is None and not path.startswith("/api/"):
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            token = (await request.form()).get(CSRF_FIELD)
    if not auth.valid_csrf(cookie, token):
        raise HTTPException(
            status_code=403, detail="Invalid or missing CSRF token; reload the page and try again."
        )

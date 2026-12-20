"""Error classification used by the retry logic."""

import imaplib
import math
import random
import re
import socket
import ssl
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx


class SyncError(Exception):
    """Base class for errors raised by connectors."""


class RunStopped(SyncError):
    """The run was paused, cancelled or aborted before the operation ran"""


class TransientError(SyncError):
    """Network/server hiccup: reconnect and retry."""


class PermanentError(SyncError):
    """This item can never succeed as-is (e.g. rejected message). Record and move on."""


class CollectionCreateRefused(PermanentError):
    """The DAV server does not allow creating this collection."""


class AuthError(SyncError):
    """Credentials rejected: the whole task fails."""


class ReauthRequired(AuthError):
    def __init__(self, account_name):
        super().__init__(
            f"Sign-in for account '{account_name}' has expired or was revoked. "
            "Sign in again on the Accounts page, then resume the job."
        )


class FatalError(SyncError):
    """Unrecoverable for the whole task (e.g. destination over quota)."""


class ThrottledError(TransientError):
    """Server asked us to slow down."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class DailyLimitError(ThrottledError):
    """The server's daily command or usage limit has been reached."""


def retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at is None:
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            seconds = (retry_at - datetime.now(UTC)).total_seconds()
        except (IndexError, TypeError, ValueError, OverflowError, OSError):
            return None
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


THROTTLE_MARKERS = (
    "[throttled]",
    "bandwidth",
    "too many simultaneous",
    "too many connections",
    "[limit]",
    "rate limit",
    "too many requests",
    "try again later",
    "[unavailable]",
)
DAILY_LIMIT_MARKERS = (
    "command or bandwidth limits",
    "daily limit",
    "dailylimitexceeded",
)
SIZE_MARKERS = (
    "[toobig]",
    "errormessagesizeexceeded",
    "message too large",
    "message too big",
    "message size exceeds",
    "exceeds the maximum message size",
)
THROTTLE_RETRY_AFTER_RE = re.compile(r"(?:retry|try\s+again)\s+in\s+(\d+)\s+seconds?", re.I)
AUTH_MARKERS = (
    "[authenticationfailed]",
    "invalid credentials",
    "authentication failed",
    "[auth]",
    "login failed",
)
FATAL_MARKERS = ("[overquota]", "quota exceeded", "over quota", "mailbox full")


def _exception_text(exc: BaseException) -> str:
    text = str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            text += "\n" + exc.response.text
        except Exception:
            pass
    return text.lower()


def _retry_after_from_text(text: str) -> float | None:
    match = THROTTLE_RETRY_AFTER_RE.search(text)
    return max(1, min(600, int(match.group(1)))) if match else None


def is_size_limit_error(exc: BaseException) -> bool:
    text = _exception_text(exc)
    return any(marker in text for marker in SIZE_MARKERS)


def format_message_size(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def classify(exc: BaseException) -> type[SyncError]:
    if isinstance(exc, SyncError):
        return type(exc)
    text = _exception_text(exc)
    if any(marker in text for marker in DAILY_LIMIT_MARKERS):
        return DailyLimitError
    if any(marker in text for marker in SIZE_MARKERS):
        return PermanentError
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429:
            return ThrottledError
        if status == 503:
            return (
                ThrottledError
                if retry_after_seconds(exc.response.headers.get("Retry-After")) is not None
                else TransientError
            )
    if any(m in text for m in THROTTLE_MARKERS):
        return ThrottledError
    if any(m in text for m in AUTH_MARKERS):
        return AuthError
    if any(m in text for m in FATAL_MARKERS):
        return FatalError
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return AuthError
        if code == 429:
            return ThrottledError
        if code == 507:
            return FatalError
        if code >= 500 or code in (408, 409, 423):
            return TransientError
        return PermanentError
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return TransientError
    if isinstance(exc, imaplib.IMAP4.abort):
        return TransientError
    if isinstance(
        exc, (socket.error, ssl.SSLError, TimeoutError, ConnectionError, EOFError, BrokenPipeError)
    ):
        return TransientError
    if isinstance(exc, imaplib.IMAP4.error):
        return PermanentError
    return PermanentError


def wrap(exc: BaseException) -> SyncError:
    if isinstance(exc, SyncError):
        return exc
    msg = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        retry_after = retry_after_seconds(exc.response.headers.get("Retry-After"))
        if classify(exc) is DailyLimitError:
            retry_after = (
                retry_after if retry_after is not None else _retry_after_from_text(_exception_text(exc))
            )
            return DailyLimitError(msg, retry_after)
        if is_size_limit_error(exc):
            return PermanentError(msg)
        if status == 429:
            return ThrottledError(msg, retry_after)
        if status == 503:
            if retry_after is not None:
                return ThrottledError(msg, retry_after)
            return TransientError(msg)
    cls = classify(exc)
    if cls is DailyLimitError:
        return DailyLimitError(msg, _retry_after_from_text(_exception_text(exc)))
    if cls is ThrottledError:
        retry_after = _retry_after_from_text(_exception_text(exc))
        if isinstance(exc, httpx.HTTPStatusError):
            header_delay = retry_after_seconds(exc.response.headers.get("Retry-After"))
            if header_delay is not None:
                retry_after = header_delay
        return ThrottledError(msg, retry_after)
    return cls(msg)


def backoff(attempt: int, base: float = 2.0, cap: float = 120.0) -> float:
    delay = min(cap, base * 2 ** max(0, attempt - 1))
    return delay / 2 + random.uniform(0, delay / 2)


def throttle_backoff(count: int) -> float:
    delay = min(600.0, 60.0 * 2 ** max(0, count - 1))
    return delay / 2 + random.uniform(0, delay / 2)

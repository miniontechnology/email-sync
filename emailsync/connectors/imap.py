"""Thin, retry-friendly wrapper around IMAPClient."""

import datetime as dt
import re
import ssl

from imapclient import IMAPClient
from imapclient.imap_utf7 import decode as utf7_decode
from imapclient.util import to_unicode

from emailsync.errors import (
    AuthError,
    PermanentError,
    ReauthRequired,
    TransientError,
    format_message_size,
    is_size_limit_error,
    wrap,
)
from emailsync.mail.fingerprint import HEADER_FIELDS
from emailsync.mail.folders import Folder
from emailsync.oauth import refresh_after_rejection
from emailsync.options import Endpoint

HEADER_ITEM = ("BODY.PEEK[HEADER.FIELDS (" + " ".join(HEADER_FIELDS) + ")]").encode()
APPENDUID_RE = re.compile(rb"APPENDUID (\d+) (\d+)", re.I)
APPENDLIMIT_RE = re.compile(r"APPENDLIMIT=(\d+)", re.I)
UNSETTABLE_FLAGS = {"\\recent", "\\deleted"}
UID_BATCH = 500


def ssl_context(insecure: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _str(value) -> str:
    return to_unicode(value) if isinstance(value, bytes) else str(value)


def _login_error_message(ep: Endpoint, exc: Exception) -> str:
    if ep.token_provider is not None:
        return f"IMAP OAuth login failed for {ep.username} on {ep.host}"

    user = ep.login_username or ep.username
    first_arg = exc.args[0] if exc.args else None
    detail = first_arg.decode("utf-8", "replace") if isinstance(first_arg, bytes) else str(exc)
    detail = detail.strip()
    message = f"Login failed for {user} on {ep.host}: {detail}"
    host = str(ep.host or "").lower()
    gmail_auth_errors = (
        "authenticationfailed",
        "invalid credentials",
        "application-specific password required",
    )
    if host in {"imap.gmail.com", "imap.googlemail.com"} and any(
        marker in detail.lower() for marker in gmail_auth_errors
    ):
        message += (
            " Gmail doesn't accept your normal Google password over IMAP. Use an app password "
            "(turn on 2-Step Verification, then create one at https://myaccount.google.com/apppasswords) "
            "or switch the account to Google sign-in. Also check that IMAP is enabled in Gmail settings."
        )
    return message


def _append_limit(capabilities) -> int | None:
    for capability in capabilities:
        match = APPENDLIMIT_RE.fullmatch(str(capability))
        if match:
            return int(match.group(1))
    return None


def decode_label(label) -> str:
    if isinstance(label, bytes):
        try:
            return utf7_decode(label)
        except Exception:
            return label.decode("utf-8", "replace")
    return str(label)


class ImapConnection:
    def __init__(self, endpoint: Endpoint, timeout: float = 120.0):
        self.endpoint = endpoint
        self.timeout = timeout
        self.client: IMAPClient | None = None
        self.selected: str | None = None
        self.selected_readonly: bool | None = None
        self.selected_info: dict = {}
        self.capabilities: set[str] = set()
        self.append_limit: int | None = None
        self.condstore = False

    # -- lifecycle ---------------------------------------------------------------------------
    def connect(self) -> "ImapConnection":
        ep = self.endpoint
        try:
            client = IMAPClient(
                ep.host,
                port=ep.effective_port(),
                ssl=ep.security == "ssl",
                ssl_context=ssl_context(ep.insecure_tls),
                timeout=self.timeout,
            )
            if ep.security == "starttls":
                client.starttls(ssl_context(ep.insecure_tls))
            client.normalise_times = False
        except Exception as exc:
            raise wrap(exc) from exc
        try:
            capabilities = {_str(c).upper() for c in client.capabilities()}
            if ep.token_provider is not None:
                if "AUTH=OAUTHBEARER" in capabilities:
                    mechanism = "OAUTHBEARER"
                elif "AUTH=XOAUTH2" in capabilities:
                    mechanism = "XOAUTH2"
                else:
                    raise AuthError("server doesn't support OAuth login")
                token = ep.token_provider.token()
                try:
                    self._oauth_login(client, ep.username, token, mechanism)
                except ReauthRequired:
                    raise
                except Exception:
                    token = refresh_after_rejection(ep.token_provider, token)
                    self._oauth_login(client, ep.username, token, mechanism)
            else:
                login_username = ep.login_username or ep.username
                if ep.authzid:
                    if "AUTH=PLAIN" not in capabilities:
                        raise AuthError("server doesn't support SASL PLAIN")
                    client.plain_login(
                        login_username,
                        ep.password,
                        authorization_identity=ep.authzid,
                    )
                else:
                    client.login(login_username, ep.password)
        except ReauthRequired:
            try:
                client.shutdown()
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                client.shutdown()
            except Exception:
                pass
            if isinstance(exc, (ReauthRequired, TransientError, AuthError)):
                raise
            raise AuthError(_login_error_message(ep, exc)) from exc
        self.client = client
        self.capabilities = {_str(c).upper() for c in client.capabilities()}
        self.append_limit = _append_limit(self.capabilities)
        self.condstore = False
        if {"ENABLE", "CONDSTORE"} <= self.capabilities:
            try:
                client.enable("CONDSTORE")
                self.condstore = True
            except Exception:
                self.condstore = False
        self.selected = None
        self.selected_readonly = None
        self.selected_info = {}
        return self

    @staticmethod
    def _oauth_login(client, username, access_token, mechanism):
        if mechanism == "OAUTHBEARER":
            return client.oauthbearer_login(username, access_token)
        return client.oauth2_login(username, access_token, mech="XOAUTH2")

    def close(self) -> None:
        if self.client is None:
            return
        try:
            self.client.logout()
        except Exception:
            try:
                self.client.shutdown()
            except Exception:
                pass
        self.client = None
        self.selected = None
        self.selected_readonly = None
        self.selected_info = {}

    def reconnect(self) -> None:
        self.close()
        self.connect()

    @property
    def c(self) -> IMAPClient:
        if self.client is None:
            self.connect()
        assert self.client is not None
        return self.client

    def has(self, capability: str) -> bool:
        return capability.upper() in self.capabilities

    # -- folders -----------------------------------------------------------------------------
    def list_folders(self) -> list[Folder]:
        out = []
        for flags, delim, name in self.c.list_folders():
            out.append(
                Folder(
                    name=_str(name),
                    delimiter=_str(delim) if delim else None,
                    flags=tuple(_str(f) for f in flags),
                )
            )
        return out

    def personal_namespace(self) -> tuple[str, str | None]:
        if not self.has("NAMESPACE"):
            return "", None
        try:
            ns = self.c.namespace()
        except Exception:
            return "", None
        if ns.personal:
            prefix, delim = ns.personal[0]
            return _str(prefix or ""), _str(delim) if delim else None
        return "", None

    def create_folder(self, name: str) -> None:
        self.c.create_folder(name)

    def select(self, name: str, readonly: bool = True) -> dict:
        info = self.c.select_folder(name, readonly=readonly)
        self.selected = name
        self.selected_readonly = readonly
        highestmodseq = info.get(b"HIGHESTMODSEQ")
        try:
            highestmodseq = int(highestmodseq) if highestmodseq is not None else None
        except (TypeError, ValueError):
            highestmodseq = None
        self.selected_info = {
            "uidvalidity": int(info.get(b"UIDVALIDITY", 0) or 0),
            "exists": int(info.get(b"EXISTS", 0) or 0),
            "uidnext": int(info.get(b"UIDNEXT", 0) or 0),
            "permanentflags": {_str(flag).lower() for flag in info.get(b"PERMANENTFLAGS", ())},
            "highestmodseq": highestmodseq,
            "nomodseq": b"NOMODSEQ" in info or "NOMODSEQ" in info,
        }
        return self.selected_info

    def ensure_selected(self, name: str, readonly: bool = True) -> dict:
        if self.selected != name or (not readonly and self.selected_readonly):
            return self.select(name, readonly=readonly)
        return self.selected_info

    def ensure_writable(self, name: str) -> dict:
        return self.ensure_selected(name, readonly=False)

    # -- messages ----------------------------------------------------------------------------
    @staticmethod
    def _uid_batches(uids: list[int]) -> list[list[int]]:
        ordered = sorted(uids)
        return [ordered[i : i + UID_BATCH] for i in range(0, len(ordered), UID_BATCH)]

    def search_uids(self, since: dt.date | None = None) -> list[int]:
        criteria = ["SINCE", since] if since else ["ALL"]
        return sorted(int(u) for u in self.c.search(criteria))

    def search_header(self, name: str, value: str) -> list[int]:
        return sorted(int(uid) for uid in self.c.search(["HEADER", name, value]))

    def _fetch_batched(self, uids: list[int], items: list) -> dict[int, dict]:
        resp = {}
        for batch in self._uid_batches(uids):
            batch_uids = set(batch)
            for uid, data in self.c.fetch(batch, items).items():
                uid = int(uid)
                if uid in batch_uids:
                    resp.setdefault(uid, {}).update(data)
        return resp

    def fetch_meta(self, uids: list[int], gmail: bool = False) -> dict[int, dict]:
        items = [HEADER_ITEM, b"FLAGS", b"INTERNALDATE", b"RFC822.SIZE"]
        if gmail:
            items += [b"X-GM-LABELS", b"X-GM-MSGID"]
        resp = self._fetch_batched(uids, items)
        out: dict[int, dict] = {}
        for uid, data in resp.items():
            header = b""
            for k, v in data.items():
                if isinstance(k, bytes) and k.upper().startswith(b"BODY[HEADER"):
                    header = v or b""
            out[int(uid)] = {
                "header": header,
                "flags": tuple(_str(f) for f in data.get(b"FLAGS", ())),
                "internaldate": data.get(b"INTERNALDATE"),
                "size": int(data.get(b"RFC822.SIZE", 0) or 0),
                "labels": [decode_label(lbl) for lbl in data.get(b"X-GM-LABELS", ())] if gmail else [],
                "gm_msgid": data.get(b"X-GM-MSGID"),
            }
        return out

    def fetch_state(self, uids: list[int], gmail: bool = False) -> dict[int, dict]:
        items = [b"FLAGS"]
        if gmail:
            items.append(b"X-GM-LABELS")
        resp = self._fetch_batched(uids, items)
        return self._state_response(resp, gmail)

    def fetch_changed_state(self, modseq: int, gmail: bool = False) -> dict[int, dict]:
        items = [b"FLAGS"]
        if gmail:
            items.append(b"X-GM-LABELS")
        resp = self.c.fetch("1:*", items, modifiers=[f"CHANGEDSINCE {int(modseq)}"])
        return self._state_response(resp, gmail)

    @staticmethod
    def _state_response(resp: dict, gmail: bool) -> dict[int, dict]:
        return {
            int(uid): {
                "flags": tuple(_str(flag) for flag in data.get(b"FLAGS", ())),
                "labels": [decode_label(label) for label in data.get(b"X-GM-LABELS", ())] if gmail else [],
            }
            for uid, data in resp.items()
        }

    def fetch_bodies(self, uids: list[int]) -> dict[int, bytes]:
        resp = self._fetch_batched(uids, [b"BODY.PEEK[]"])
        out = {}
        for uid, data in resp.items():
            body = data.get(b"BODY[]")
            if body is not None:
                out[int(uid)] = body
        return out

    def add_flags(self, uids: list[int], flags) -> None:
        flags = list(flags)
        for batch in self._uid_batches(uids):
            self.c.add_flags(batch, flags, silent=True)

    def remove_flags(self, uids: list[int], flags) -> None:
        flags = list(flags)
        for batch in self._uid_batches(uids):
            self.c.remove_flags(batch, flags, silent=True)

    def copy(self, uids: list[int], folder: str) -> None:
        for batch in self._uid_batches(uids):
            self.c.copy(batch, folder)

    def move(self, uids: list[int], folder: str) -> None:
        for batch in self._uid_batches(uids):
            self.c.move(batch, folder)

    def add_gmail_labels(self, uids: list[int], labels) -> None:
        labels = list(labels)
        for batch in self._uid_batches(uids):
            self.c.add_gmail_labels(batch, labels)

    def remove_gmail_labels(self, uids: list[int], labels) -> None:
        labels = list(labels)
        for batch in self._uid_batches(uids):
            self.c.remove_gmail_labels(batch, labels)

    def uid_expunge(self, uids: list[int]) -> None:
        for batch in self._uid_batches(uids):
            self.c.expunge(batch)

    def append(self, folder: str, raw: bytes, flags, internaldate) -> str | None:
        size = len(raw)
        if self.append_limit is not None and size > self.append_limit:
            raise PermanentError(
                f"Message is {format_message_size(size)}; the destination accepts at most "
                f"{format_message_size(self.append_limit)}"
            )
        clean = [f for f in flags if f.lower() not in UNSETTABLE_FLAGS]
        try:
            resp = self.c.append(folder, raw, flags=clean, msg_time=internaldate)
        except Exception as exc:
            if is_size_limit_error(exc):
                raise PermanentError(
                    f"Destination rejected the message as too large ({format_message_size(size)}): {exc}"
                ) from exc
            raise
        m = APPENDUID_RE.search(resp if isinstance(resp, bytes) else str(resp).encode())
        return f"{m.group(1).decode()}:{m.group(2).decode()}" if m else None

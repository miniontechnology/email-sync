"""Mail sources: generic IMAP and Gmail (All Mail + X-GM-LABELS)."""

import datetime as dt
import threading
from dataclasses import dataclass, field

from emailsync.connectors.imap import ImapConnection
from emailsync.errors import PermanentError
from emailsync.mail.fingerprint import summary_from_headers
from emailsync.mail.folders import Folder, gmail_real_targets, map_source_folder
from emailsync.options import Endpoint, Options


@dataclass
class Scope:
    name: str  # source folder name
    target: str | None = None  # fixed target for every message (generic folders); None = per message
    gmail_labels: bool = False
    source_data: dict = field(default_factory=dict)


@dataclass
class MessageMeta:
    uid: int
    key: str
    targets: list[str]
    flags: tuple[str, ...] = ()
    internaldate: dt.datetime | None = None
    size: int = 0
    subject: str = ""
    extra: dict = field(default_factory=dict)
    archived: bool = False

    @property
    def deleted(self) -> bool:
        return any(f.lower() == "\\deleted" for f in self.flags)


@dataclass
class SourceState:
    flags: tuple
    targets: list[str]
    archived: bool = False


class ImapSource:
    def __init__(self, endpoint: Endpoint, options: Options, gmail: bool = False):
        self.endpoint = endpoint
        self.options = options
        self.gmail = gmail
        self.conn = ImapConnection(endpoint)
        self.cache = None
        self._cache_validated: dict[str, bool] = {}
        self._cache_items_by_scope: dict[str, dict[str, dict]] = {}
        self._cache_items_lock = threading.RLock()

    def connect(self) -> None:
        self.conn.connect()
        if self.gmail and not self.conn.has("X-GM-EXT-1"):
            raise PermanentError("Source is configured as Gmail but the server lacks X-GM-EXT-1")

    def close(self) -> None:
        self.conn.close()

    def reconnect(self) -> None:
        self.conn.reconnect()

    def folders(self) -> list[Folder]:
        return [f for f in self.conn.list_folders()]

    def scopes(self) -> list[Scope]:
        folders = [f for f in self.folders() if f.selectable]
        if not self.gmail:
            out = []
            for f in folders:
                target = map_source_folder(f, self.options)
                if self.options.two_way and f.role == "trash" and target is None:
                    target = "@trash"
                if target:
                    out.append(Scope(name=f.name, target=target))
            return out
        all_mail = next((f for f in folders if f.role == "all"), None)
        if all_mail is None:
            raise PermanentError(
                "Could not find Gmail's 'All Mail' folder. Enable 'Show in IMAP' for All Mail."
            )
        out = [Scope(name=all_mail.name, gmail_labels=True)]
        for f in folders:
            if f.role == "junk" and self.options.include_spam:
                out.append(Scope(name=f.name, target=self.options.folder_map.get(f.name) or "@junk"))
            if f.role == "trash" and self.options.include_trash:
                out.append(Scope(name=f.name, target=self.options.folder_map.get(f.name) or "@trash"))
        return out

    def open_scope(self, scope: Scope) -> tuple[int, list[int]]:
        info = self.conn.select(scope.name, readonly=True)
        cache = self.cache
        validated = False
        with self._cache_items_lock:
            self._cache_validated[scope.name] = False
        if cache is not None:
            previous = cache.folder(scope.name)
            uidvalidity = info["uidvalidity"]
            changed_ids = previous and previous.get("uidvalidity") != uidvalidity
            rebuild = cache.needs_full_rebuild(scope.name) or not previous or changed_ids
            modseq = info["highestmodseq"]
            supported = self.conn.condstore and modseq is not None and not info["nomodseq"]
            can_delta = (
                not rebuild
                and supported
                and previous.get("highestmodseq") is not None
                and modseq >= previous["highestmodseq"]
            )
            with self._cache_items_lock:
                cached_items = cache.items(scope.name) if can_delta else {}
                self._cache_items_by_scope = {scope.name: cached_items}
            if rebuild:
                if changed_ids:
                    cache.fallback(scope.name, "folder IDs reset")
                with self._cache_items_lock:
                    cache.commit(
                        scope.name,
                        uidvalidity=uidvalidity,
                        highestmodseq=modseq,
                        replace=True,
                    )
                    cached_items.clear()
                cache.mark_rebuilt(scope.name)
                validated = supported
            elif can_delta:
                changed = self.conn.fetch_changed_state(previous["highestmodseq"], gmail=scope.gmail_labels)
                items = [
                    (
                        str(uid),
                        None,
                        {"flags": list(data["flags"]), "labels": data["labels"]},
                    )
                    for uid, data in changed.items()
                ]
                with self._cache_items_lock:
                    cache.commit(
                        scope.name,
                        uidvalidity=uidvalidity,
                        highestmodseq=modseq,
                        items=items,
                    )
                    cached_items.update(
                        {item: {"match_key": match_key, "data": data} for item, match_key, data in items}
                    )
                validated = True
            else:
                if (
                    self.conn.condstore
                    and not info["nomodseq"]
                    and previous.get("highestmodseq") is not None
                    and modseq is not None
                    and modseq < previous["highestmodseq"]
                ):
                    cache.fallback(scope.name, "server change counter went backwards")
                else:
                    cache.fallback(scope.name, "server doesn't support change tracking")
                with self._cache_items_lock:
                    cache.commit(
                        scope.name,
                        uidvalidity=uidvalidity,
                        highestmodseq=modseq,
                        replace=True,
                    )
                    cached_items.clear()
            with self._cache_items_lock:
                self._cache_validated[scope.name] = validated
        else:
            with self._cache_items_lock:
                self._cache_items_by_scope = {}
                self._cache_validated[scope.name] = False
        since = dt.date.fromisoformat(self.options.since) if self.options.since else None
        return info["uidvalidity"], self.conn.search_uids(since)

    def ensure_scope(self, scope: Scope) -> None:
        self.conn.ensure_selected(scope.name)

    def fetch_meta(self, scope: Scope, uids: list[int]) -> dict[int, MessageMeta]:
        self.ensure_scope(scope)
        raw = self.conn.fetch_meta(uids, gmail=scope.gmail_labels)
        out = {}
        for uid, data in raw.items():
            summary = summary_from_headers(data["header"])
            flags = data["flags"]
            archived = False
            if scope.gmail_labels:
                targets, starred = gmail_real_targets(data["labels"], self.options)
                archived = not targets and bool(self.options.archive_target)
                if archived:
                    targets = [self.options.archive_target]
                if starred and not any(f.lower() == "\\flagged" for f in flags):
                    flags = (*flags, "\\Flagged")
            else:
                targets = [scope.target] if scope.target else []
            out[uid] = MessageMeta(
                uid=uid,
                key=summary["key"],
                targets=targets,
                flags=tuple(flags),
                internaldate=data["internaldate"],
                size=data["size"],
                subject=summary["subject"],
                extra={"labels": data["labels"]},
                archived=archived,
            )
        return out

    def fetch_state(self, scope: Scope, uids: list[int]) -> dict[int, SourceState]:
        self.ensure_scope(scope)
        cache = self.cache
        raw = {}
        missing = list(uids)
        with self._cache_items_lock:
            validated = cache is not None and self._cache_validated.get(scope.name)
            if validated:
                items = self._cache_items_by_scope.get(scope.name, {})
                missing = []
                for uid in uids:
                    item = items.get(str(uid))
                    if item is None:
                        missing.append(uid)
                    else:
                        raw[uid] = item["data"]
        if missing:
            fetched = self.conn.fetch_state(missing, gmail=scope.gmail_labels)
            raw.update(fetched)
            if cache is not None and validated:
                selected = self.conn.selected_info
                items = [
                    (
                        str(uid),
                        None,
                        {"flags": list(data["flags"]), "labels": data["labels"]},
                    )
                    for uid, data in fetched.items()
                ]
                with self._cache_items_lock:
                    previous = cache.folder(scope.name) or {}
                    cache.commit(
                        scope.name,
                        uidvalidity=selected.get("uidvalidity"),
                        highestmodseq=previous.get("highestmodseq", selected.get("highestmodseq")),
                        items=items,
                    )
                    cached_items = self._cache_items_by_scope.get(scope.name)
                    if cached_items is not None:
                        cached_items.update(
                            {item: {"match_key": match_key, "data": data} for item, match_key, data in items}
                        )
        out = {}
        for uid, data in raw.items():
            flags = data["flags"]
            archived = False
            if scope.gmail_labels:
                real_targets, starred = gmail_real_targets(data["labels"], self.options)
                archived = not real_targets and bool(self.options.archive_target)
                targets = [self.options.archive_target] if archived else real_targets
                if starred and not any(flag.lower() == "\\flagged" for flag in flags):
                    flags = (*flags, "\\Flagged")
            else:
                targets = [scope.target] if scope.target else []
            out[uid] = SourceState(tuple(flags), targets, archived)
        return out

    def fetch_bodies(self, scope: Scope, uids: list[int]) -> dict[int, bytes]:
        self.ensure_scope(scope)
        return self.conn.fetch_bodies(uids)

    def trash_folder(self) -> str | None:
        return next((folder.name for folder in self.folders() if folder.role == "trash"), None)

    def has_message(self, folder: str, key: str) -> bool | None:
        if not key.startswith("mid:"):
            return None
        message_id = key.removeprefix("mid:")
        if self.gmail:
            all_mail = next((item.name for item in self.folders() if item.role == "all"), None)
            if not all_mail:
                return False
            folder = all_mail
        self.conn.ensure_selected(folder)
        return bool(self.conn.search_header("Message-ID", f"<{message_id}>"))

    def append(self, folder: str, raw: bytes, flags=(), internaldate=None):
        self.ensure_folder(folder)
        return self.conn.append(folder, raw, flags, internaldate)

    def ensure_folder(self, folder):
        if self.gmail and (folder.upper() == "INBOX" or folder.casefold().startswith("[gmail]/")):
            return
        if folder not in {item.name for item in self.folders()}:
            self.conn.create_folder(folder)

    def set_flags(self, locations, add=(), remove=()):
        grouped = {}
        for scope, uid in locations:
            grouped.setdefault(scope, []).append(uid)
        for scope, uids in grouped.items():
            self.conn.ensure_writable(scope)
            if add:
                self.conn.add_flags(sorted(set(uids)), [self._imap_flag(flag) for flag in add])
            if remove:
                self.conn.remove_flags(sorted(set(uids)), [self._imap_flag(flag) for flag in remove])

    @staticmethod
    def _imap_flag(flag):
        return {
            "\\seen": "\\Seen",
            "\\flagged": "\\Flagged",
            "\\answered": "\\Answered",
            "\\draft": "\\Draft",
        }.get(flag.lower(), flag)

    @staticmethod
    def _gmail_label(folder):
        return {
            "@inbox": "\\Inbox",
            "@sent": "\\Sent",
            "@drafts": "\\Draft",
            "@trash": "\\Trash",
            "@junk": "\\Spam",
        }.get(folder.lower(), folder)

    def add_folder(self, location, folder):
        scope, uid = location
        self.conn.ensure_writable(scope)
        if self.gmail:
            label = self._gmail_label(folder)
            if label:
                self.conn.add_gmail_labels([uid], [label])
            return True
        self.ensure_folder(folder)
        self.conn.copy([uid], folder)
        return True

    def move_folder(self, location, folder):
        if self.gmail or not self.conn.has("MOVE"):
            return False
        scope, uid = location
        self.ensure_folder(folder)
        self.conn.ensure_writable(scope)
        self.conn.move([uid], folder)
        return True

    def remove_folder(self, location, folder):
        scope, uid = location
        self.conn.ensure_writable(scope)
        if self.gmail:
            label = self._gmail_label(folder)
            if label:
                self.conn.remove_gmail_labels([uid], [label])
            return True
        if not self.conn.has("UIDPLUS"):
            return False
        self.conn.add_flags([uid], ["\\Deleted"])
        self.conn.uid_expunge([uid])
        return True

    def to_trash(self, locations):
        trash = self.trash_folder()
        if not trash:
            raise PermanentError("Source has no Trash folder; message was not deleted")
        moved = 0
        for scope, uid in locations:
            if scope == trash:
                continue
            self.conn.ensure_writable(scope)
            if self.conn.has("MOVE"):
                self.conn.move([uid], trash)
            elif self.conn.has("UIDPLUS"):
                self.conn.copy([uid], trash)
                self.conn.add_flags([uid], ["\\Deleted"])
                self.conn.uid_expunge([uid])
            else:
                raise PermanentError("Source lacks MOVE and UIDPLUS; message was not deleted")
            moved += 1
        return moved


def make_source(endpoint: Endpoint, options: Options, work_dir=None):
    if endpoint.type == "mbox":
        from emailsync.mail.mbox import MboxSource

        return MboxSource(endpoint, options, work_dir=work_dir)
    if endpoint.type == "ews":
        from emailsync.mail.ews_source import EwsSource

        return EwsSource(endpoint, options)
    return ImapSource(endpoint, options, gmail=endpoint.type == "gmail")

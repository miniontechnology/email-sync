"""Mail destinations: IMAP (APPEND) and JMAP (blob upload + Email/import)."""

import datetime as dt
import threading
from collections import defaultdict

from emailsync.connectors.imap import ImapConnection
from emailsync.connectors.jmap import JmapClient, JmapError, flags_to_keywords, keywords_to_flags
from emailsync.errors import AuthError, FatalError, PermanentError, RunStopped, SyncError, wrap
from emailsync.mail.cache import MailCache
from emailsync.mail.fingerprint import key_from_jmap, summary_from_headers
from emailsync.mail.folders import DEFAULT_ROLE_NAMES, Folder
from emailsync.mail.index import DestIndex
from emailsync.mail.state import StateChange, imap_flag
from emailsync.options import Endpoint, Options

INDEX_BATCH = 500


class StateApplyResult(dict[str, str | SyncError]):
    def __init__(self, errors=None, unsupported_flags=None):
        super().__init__(errors or {})
        self.unsupported_flags = {key: frozenset(flags) for key, flags in (unsupported_flags or {}).items()}


def _utc_iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ImapDest:
    index_mode = "lazy"

    def __init__(self, endpoint: Endpoint, options: Options):
        self.endpoint = endpoint
        self.options = options
        self.conn = ImapConnection(endpoint)
        self.folders: dict[str, Folder] = {}
        self.delimiter = "/"
        self.prefix = ""
        self._lock = threading.Lock()
        self.cache: MailCache | None = None

    def connect(self) -> None:
        self.conn.connect()
        self.refresh_folders()
        prefix, delim = self.conn.personal_namespace()
        self.prefix = prefix
        if delim:
            self.delimiter = delim
        elif self.folders:
            self.delimiter = next((f.delimiter for f in self.folders.values() if f.delimiter), "/")

    def close(self) -> None:
        self.conn.close()

    def reconnect(self) -> None:
        self.conn.reconnect()

    @property
    def can_remove(self) -> bool:
        return self.conn.has("UIDPLUS")

    def refresh_folders(self) -> None:
        self.folders = {f.name: f for f in self.conn.list_folders()}

    def _exists(self, name: str) -> str | None:
        if name.upper() == "INBOX":
            return next((n for n in self.folders if n.upper() == "INBOX"), "INBOX")
        return name if name in self.folders else None

    def _path_name(self, parts: list[str]) -> str:
        if parts[0].upper() == "INBOX" and len(parts) == 1:
            return "INBOX"
        name = self.delimiter.join(parts)
        if self.prefix and not name.startswith(self.prefix):
            name = self.prefix + name
        return name

    def resolve(self, target: str, create: bool) -> tuple[str, bool]:
        """Map a target to a real folder name. Returns (name, exists)."""
        with self._lock:
            if target.startswith("@"):
                role = target[1:]
                for f in self.folders.values():
                    if f.role == role and f.selectable:
                        return f.name, True
                name = self._path_name([DEFAULT_ROLE_NAMES.get(role, role.capitalize())])
                parts = [name]
            else:
                parts = [p for p in target.split("/") if p]
                if not parts:
                    raise PermanentError(f"Invalid destination folder {target!r}")
                name = self._path_name(parts)
            existing = self._exists(name)
            if existing:
                return existing, True
            if not create:
                return name, False
            self._create_with_parents(name)
            return name, True

    def _create_with_parents(self, name: str) -> None:
        pieces = name.split(self.delimiter)
        for i in range(1, len(pieces) + 1):
            sub = self.delimiter.join(pieces[:i])
            if self._exists(sub) or (self.prefix and sub + self.delimiter == self.prefix):
                continue
            try:
                self.conn.create_folder(sub)
            except Exception as exc:
                if "exist" not in str(exc).lower():
                    raise
        self.refresh_folders()
        if not self._exists(name):
            raise PermanentError(f"Destination folder {name!r} could not be created")

    def index_folder(self, name: str, index: DestIndex) -> None:
        if index.is_indexed(name):
            return
        if not self._exists(name):
            index.mark_indexed(name)
            return
        selected = self.conn.select(name, readonly=True)
        uids = self.conn.search_uids()
        if self.cache is None:
            entries = []
            for i in range(0, len(uids), INDEX_BATCH):
                for uid, data in self.conn.fetch_meta(uids[i : i + INDEX_BATCH]).items():
                    key = summary_from_headers(data["header"])["key"]
                    ref = f"{name}:{selected['uidvalidity']}:{uid}"
                    entries.append((key, ref, data["flags"]))
            for key, ref, flags in entries:
                index.add(name, key)
                if self.options.sync_flags_labels or self.options.two_way:
                    index.add_ref(key, ref, [name], flags)
        else:
            self._index_cached_folder(name, selected, uids, index)
        index.mark_indexed(name)

    def _index_cached_folder(self, name: str, selected: dict, uids: list[int], index: DestIndex) -> None:
        cache = self.cache
        previous = cache.folder(name)
        cached = cache.items(name)
        uidvalidity = selected["uidvalidity"]
        reset = previous is not None and previous.get("uidvalidity") != uidvalidity
        rebuild = cache.needs_full_rebuild(name) or previous is None or reset
        items = []
        if rebuild:
            if reset:
                cache.fallback(name, "folder IDs reset")
            for start in range(0, len(uids), INDEX_BATCH):
                for uid, data in self.conn.fetch_meta(uids[start : start + INDEX_BATCH]).items():
                    key = summary_from_headers(data["header"])["key"]
                    items.append((str(uid), key, {"flags": list(data["flags"])}))
            cache.commit(
                name,
                uidvalidity=uidvalidity,
                highestmodseq=selected["highestmodseq"],
                items=items,
                replace=True,
            )
            cache.mark_rebuilt(name)
            cached = {item: {"match_key": match_key, "data": data} for item, match_key, data in items}
        else:
            present = {str(uid) for uid in uids}
            deleted = set(cached) - present
            known = set(cached) & present
            new_uids = [uid for uid in uids if str(uid) not in cached]
            for start in range(0, len(new_uids), INDEX_BATCH):
                for uid, data in self.conn.fetch_meta(new_uids[start : start + INDEX_BATCH]).items():
                    key = summary_from_headers(data["header"])["key"]
                    items.append((str(uid), key, {"flags": list(data["flags"])}))

            retained = sorted(int(uid) for uid in known)
            modseq = selected["highestmodseq"]
            old_modseq = previous.get("highestmodseq")
            changed_tracking = (
                self.conn.condstore
                and modseq is not None
                and not selected["nomodseq"]
                and old_modseq is not None
                and modseq >= old_modseq
            )
            if retained and changed_tracking:
                changed = self.conn.fetch_changed_state(old_modseq)
                new_keys = {item: match_key for item, match_key, _data in items}
                for uid, data in changed.items():
                    if str(uid) in present:
                        match_key = (
                            cached[str(uid)]["match_key"] if str(uid) in cached else new_keys.get(str(uid))
                        )
                        if match_key is not None:
                            items.append((str(uid), match_key, {"flags": list(data["flags"])}))
            elif retained:
                if (
                    self.conn.condstore
                    and not selected["nomodseq"]
                    and modseq is not None
                    and old_modseq is not None
                    and modseq < old_modseq
                ):
                    cache.fallback(name, "server change counter went backwards")
                else:
                    cache.fallback(name, "server doesn't support change tracking")
                for start in range(0, len(retained), INDEX_BATCH):
                    changed = self.conn.fetch_state(retained[start : start + INDEX_BATCH])
                    for uid, data in changed.items():
                        items.append(
                            (str(uid), cached[str(uid)]["match_key"], {"flags": list(data["flags"])})
                        )
            cache.commit(
                name,
                uidvalidity=uidvalidity,
                highestmodseq=modseq,
                items=items,
                deleted=deleted,
            )
            for item in deleted:
                cached.pop(item, None)
            for item, match_key, data in items:
                cached[item] = {"match_key": match_key, "data": data}

        for uid in uids:
            item = cached.get(str(uid))
            if item is None:
                continue
            key = item["match_key"]
            index.add(name, key)
            if self.options.sync_flags_labels or self.options.two_way:
                index.add_ref(
                    key,
                    f"{name}:{uidvalidity}:{uid}",
                    [name],
                    item["data"].get("flags", ()),
                )

    def index_all(self, index: DestIndex) -> None:
        self.refresh_folders()
        for f in self.folders.values():
            if f.selectable:
                self.index_folder(f.name, index)

    def upload(
        self,
        raw: bytes,
        folders: list[str],
        flags,
        internaldate,
        key: str,
        index: DestIndex,
        done: dict[str, str] | None = None,
    ) -> str:
        done = done if done is not None else {}
        refs = []
        for name in folders:
            if name in done:
                refs.append(done[name])
                continue
            uid = self.conn.append(name, raw, flags, internaldate)
            ref = f"{name}:{uid}" if uid else f"{name}:?"
            done[name] = ref
            refs.append(ref)
        return ";".join(refs)

    def fetch_raw(self, ref: str) -> bytes:
        folder, validity, uid = self._parse_ref(ref)
        selected = self.conn.select(folder, readonly=True)
        if selected["uidvalidity"] != validity:
            raise PermanentError("destination folder changed")
        raw = self.conn.fetch_bodies([uid]).get(uid)
        if raw is None:
            raise PermanentError("destination message disappeared")
        return raw

    def fetch_internaldate(self, ref: str):
        folder, validity, uid = self._parse_ref(ref)
        selected = self.conn.select(folder, readonly=True)
        if selected["uidvalidity"] != validity:
            raise PermanentError("destination folder changed")
        return (self.conn.fetch_meta([uid]).get(uid) or {}).get("internaldate")

    @staticmethod
    def _parse_ref(ref: str) -> tuple[str, int, int]:
        try:
            folder, validity, uid = ref.rsplit(":", 2)
            return folder, int(validity), int(uid)
        except (TypeError, ValueError):
            raise PermanentError("destination folder changed") from None

    def apply_state(self, changes: list[StateChange], retry) -> dict[str, str | SyncError]:
        errors: dict[str, str | SyncError] = {}
        unsupported_flags = defaultdict(set)
        flag_groups = defaultdict(list)
        for change in changes:
            for copy, add, remove in change.flag_ops:
                try:
                    folder, validity, uid = self._parse_ref(copy.ref)
                except Exception as exc:
                    errors[change.source_key] = wrap(exc)
                    continue
                if add:
                    flag_groups[(folder, validity, frozenset(add), True)].append((change, uid))
                if remove:
                    flag_groups[(folder, validity, frozenset(remove), False)].append((change, uid))

        for (folder, validity, flags, adding), entries in flag_groups.items():
            entries = [(change, uid) for change, uid in entries if change.source_key not in errors]
            if not entries:
                continue

            def update_flags(folder=folder, validity=validity, flags=flags, adding=adding, entries=entries):
                selected = self.conn.ensure_writable(folder)
                if selected["uidvalidity"] != validity:
                    raise PermanentError("destination folder changed")
                permanent = selected["permanentflags"]
                permitted = flags if "\\*" in permanent else flags & permanent
                unsupported = flags - permitted
                for change, _uid in entries:
                    unsupported_flags[change.source_key].update(unsupported)
                imap_flags = [imap_flag(flag) for flag in sorted(permitted)]
                if not imap_flags:
                    return
                uids = sorted({uid for _change, uid in entries})
                if adding:
                    self.conn.add_flags(uids, imap_flags)
                else:
                    self.conn.remove_flags(uids, imap_flags)

            try:
                retry(update_flags)
            except RunStopped:
                raise
            except (AuthError, FatalError):
                raise
            except Exception as exc:
                error = wrap(exc)
                if isinstance(error, (AuthError, FatalError)):
                    raise error from exc
                for change, _uid in entries:
                    errors[change.source_key] = error

        for change in changes:
            if change.source_key in errors or not change.add_folders:
                continue
            removing = set(change.remove_folders)
            source_copy = next(
                (copy for copy in change.copies if not (copy.folders and copy.folders <= removing)),
                change.copies[0] if change.copies else None,
            )
            if source_copy is None:
                errors[change.source_key] = "No unambiguous destination copy is available"
                continue
            try:
                folder, validity, uid = self._parse_ref(source_copy.ref)
                for target in change.add_folders:
                    selected = self.conn.ensure_selected(folder)
                    if selected["uidvalidity"] != validity:
                        raise PermanentError("destination folder changed")
                    self.conn.copy([uid], target)
            except (AuthError, FatalError):
                raise
            except Exception as exc:
                error = wrap(exc)
                if isinstance(error, (AuthError, FatalError)):
                    raise error from exc
                errors[change.source_key] = error

        remove_groups = defaultdict(list)
        for change in changes:
            if change.source_key in errors:
                continue
            for copy in change.copies:
                for folder in change.remove_folders:
                    if folder not in copy.folders:
                        continue
                    try:
                        source_folder, validity, uid = self._parse_ref(copy.ref)
                    except Exception as exc:
                        errors[change.source_key] = wrap(exc)
                        break
                    if source_folder == folder:
                        remove_groups[(folder, validity)].append((change, uid))
                if change.source_key in errors:
                    break

        for (folder, validity), entries in remove_groups.items():
            entries = [(change, uid) for change, uid in entries if change.source_key not in errors]
            if not entries:
                continue

            def remove_copies(folder=folder, validity=validity, entries=entries):
                selected = self.conn.ensure_writable(folder)
                if selected["uidvalidity"] != validity:
                    raise PermanentError("destination folder changed")
                uids = sorted({uid for _change, uid in entries})
                self.conn.add_flags(uids, ["\\Deleted"])
                self.conn.uid_expunge(uids)

            try:
                retry(remove_copies)
            except RunStopped:
                raise
            except (AuthError, FatalError):
                raise
            except Exception as exc:
                error = wrap(exc)
                if isinstance(error, (AuthError, FatalError)):
                    raise error from exc
                for change, _uid in entries:
                    errors[change.source_key] = error
        return StateApplyResult(errors, unsupported_flags)

    def to_trash(self, copies: list) -> int:
        trash, _ = self.resolve("@trash", create=True)
        moved = 0
        for copy in copies:
            folder, validity, uid = self._parse_ref(copy.ref)
            if folder == trash:
                continue

            def move_one(folder=folder, validity=validity, uid=uid):
                selected = self.conn.ensure_writable(folder)
                if selected["uidvalidity"] != validity:
                    raise PermanentError("destination folder changed")
                if self.conn.has("MOVE"):
                    self.conn.move([uid], trash)
                elif self.conn.has("UIDPLUS"):
                    self.conn.copy([uid], trash)
                    self.conn.add_flags([uid], ["\\Deleted"])
                    self.conn.uid_expunge([uid])
                else:
                    raise PermanentError("Destination lacks MOVE and UIDPLUS; message was not deleted")

            move_one()
            moved += 1
        return moved


class JmapDest:
    index_mode = "all"
    can_remove = True

    def __init__(self, endpoint: Endpoint, options: Options):
        self.endpoint = endpoint
        self.options = options
        self.client = JmapClient(endpoint)
        self.path_to_id: dict[str, str] = {}
        self.id_to_path: dict[str, str] = {}
        self.role_to_path: dict[str, str] = {}
        self._lock = threading.Lock()
        self.cache: MailCache | None = None

    def connect(self) -> None:
        self.client.connect()
        self.refresh_folders()

    def close(self) -> None:
        self.client.close()

    def reconnect(self) -> None:
        self.client.close()
        self.client = JmapClient(self.endpoint)
        self.connect()

    def refresh_folders(self) -> None:
        boxes = {m["id"]: m for m in self.client.mailboxes()}

        def path(mid: str, depth: int = 0) -> str:
            m = boxes[mid]
            parent = m.get("parentId")
            if parent and parent in boxes and depth < 50:
                return path(parent, depth + 1) + "/" + m["name"]
            return m["name"]

        self.path_to_id, self.id_to_path, self.role_to_path = {}, {}, {}
        for mid, m in boxes.items():
            p = path(mid)
            if m.get("role") == "inbox":
                p = "INBOX"
            self.path_to_id[p] = mid
            self.id_to_path[mid] = p
            if m.get("role"):
                self.role_to_path[m["role"]] = p

    def resolve(self, target: str, create: bool) -> tuple[str, bool]:
        with self._lock:
            if target.startswith("@"):
                role = target[1:]
                if role in self.role_to_path:
                    return self.role_to_path[role], True
                target = DEFAULT_ROLE_NAMES.get(role, role.capitalize())
            parts = [p for p in target.split("/") if p]
            if not parts:
                raise PermanentError(f"Invalid destination folder {target!r}")
            if parts[0].upper() == "INBOX":
                parts[0] = "INBOX"
            name = "/".join(parts)
            if name in self.path_to_id:
                return name, True
            if not create:
                return name, False
            parent_id = None
            for i in range(1, len(parts) + 1):
                sub = "/".join(parts[:i])
                if sub not in self.path_to_id:
                    mid = self.client.create_mailbox(parts[i - 1], parent_id)
                    self.path_to_id[sub] = mid
                    self.id_to_path[mid] = sub
                parent_id = self.path_to_id[sub]
            return name, True

    def index_folder(self, name: str, index: DestIndex) -> None:
        if not index.is_indexed(name):
            index.mark_indexed(name)

    def index_all(self, index: DestIndex) -> None:
        self.refresh_folders()
        if self.cache is None:
            entries = []
            for obj in self.client.iter_email_index(on_restart=entries.clear):
                key = key_from_jmap(obj)
                paths = [self.id_to_path[m] for m in (obj.get("mailboxIds") or {}) if m in self.id_to_path]
                flags = keywords_to_flags(obj.get("keywords") or {})
                entries.append((key, obj["id"], paths, flags))
            for key, email_id, paths, flags in entries:
                for p in paths:
                    index.add(p, key)
                index.add_ref(key, email_id, paths, flags)
        else:
            self._index_cached_all(index)
        for p in self.path_to_id:
            index.mark_indexed(p)

    def _index_cached_all(self, index: DestIndex) -> None:
        cache = self.cache
        previous = cache.folder("*")
        rebuild = cache.needs_full_rebuild("*") or previous is None or not previous.get("token")
        if not rebuild:
            since_state = previous["token"]
            current_state = since_state
            created = set()
            updated = set()
            destroyed = set()
            try:
                while True:
                    changes = self.client.email_changes(current_state)
                    if not isinstance(changes, dict) or not isinstance(changes.get("newState"), str):
                        raise JmapError("JMAP Email/changes returned an invalid state")
                    next_state = changes["newState"]
                    if changes.get("hasMoreChanges") and next_state == current_state:
                        raise JmapError("JMAP Email/changes did not advance its state")
                    for field, target in (
                        ("created", created),
                        ("updated", updated),
                        ("destroyed", destroyed),
                    ):
                        values = changes.get(field) or ()
                        if not isinstance(values, (list, tuple)):
                            raise JmapError("JMAP Email/changes returned invalid IDs")
                        target.update(values)
                    current_state = next_state
                    if not changes.get("hasMoreChanges"):
                        break
            except JmapError:
                cache.fallback("*", "JMAP server couldn't list changes")
                rebuild = True
            else:
                changed = sorted((created | updated) - destroyed)
                items = []
                for obj in self.client.get_email_index(changed):
                    items.append(
                        (
                            obj["id"],
                            key_from_jmap(obj),
                            {
                                "mailboxIds": obj.get("mailboxIds") or {},
                                "keywords": obj.get("keywords") or {},
                            },
                        )
                    )
                missing = set(changed) - {item for item, _match_key, _data in items}
                cache.commit(
                    "*",
                    token=current_state,
                    items=items,
                    deleted=destroyed | missing,
                )
        if rebuild:
            state = self.client.email_state()
            items = []
            for obj in self.client.iter_email_index(on_restart=items.clear):
                items.append(
                    (
                        obj["id"],
                        key_from_jmap(obj),
                        {
                            "mailboxIds": obj.get("mailboxIds") or {},
                            "keywords": obj.get("keywords") or {},
                        },
                    )
                )
            cache.commit("*", token=state, items=items, replace=True)
            cache.mark_rebuilt("*")

        for email_id, item in cache.items("*").items():
            key = item["match_key"]
            data = item["data"]
            paths = [self.id_to_path[mid] for mid in (data.get("mailboxIds") or {}) if mid in self.id_to_path]
            for path in paths:
                index.add(path, key)
            index.add_ref(
                key,
                email_id,
                paths,
                keywords_to_flags(data.get("keywords") or {}),
            )

    def _ids(self, folders: list[str]) -> list[str]:
        missing = [f for f in folders if f not in self.path_to_id]
        if missing:
            self.refresh_folders()
        ids = []
        for f in folders:
            if f not in self.path_to_id:
                raise PermanentError(f"Destination mailbox {f!r} does not exist")
            ids.append(self.path_to_id[f])
        return ids

    def upload(
        self,
        raw: bytes,
        folders: list[str],
        flags,
        internaldate,
        key: str,
        index: DestIndex,
        done: dict[str, str] | None = None,
    ) -> str:
        ids = self._ids(folders)
        existing = index.ref_for(key)
        if existing:
            email_id, in_folders = existing
            if not set(folders) <= in_folders and self.client.add_to_mailboxes(email_id, ids):
                return f"{email_id} (added to mailbox)"
        blob = self.client.upload(raw)
        return self.client.import_email(blob, ids, flags_to_keywords(flags), _utc_iso(internaldate))

    def fetch_raw(self, email_id: str) -> bytes:
        response = self.client.call(
            [
                [
                    "Email/get",
                    {"accountId": self.client.account_id, "ids": [email_id], "properties": ["blobId"]},
                    "0",
                ]
            ]
        )
        item = next(iter(response[0][1].get("list") or ()), None)
        if not item or not item.get("blobId"):
            raise PermanentError(f"Destination message {email_id!r} has no downloadable blob")
        return self.client.download(item["blobId"])

    def fetch_internaldate(self, email_id: str):
        response = self.client.call(
            [
                [
                    "Email/get",
                    {
                        "accountId": self.client.account_id,
                        "ids": [email_id],
                        "properties": ["receivedAt"],
                    },
                    "0",
                ]
            ]
        )
        item = next(iter(response[0][1].get("list") or ()), None)
        value = item.get("receivedAt") if item else None
        if not value:
            return None
        import datetime as dt

        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))

    def apply_state(self, changes: list[StateChange], retry) -> dict[str, str | SyncError]:
        errors: dict[str, str | SyncError] = {}
        patches: dict[str, dict] = {}
        sources_by_id: dict[str, set[str]] = defaultdict(set)
        for change in changes:
            change_patches: dict[str, dict] = defaultdict(dict)
            try:
                if change.add_folders and not change.copies:
                    raise PermanentError("No unambiguous destination copy is available")
                for copy, add, remove in change.flag_ops:
                    patch = change_patches[copy.ref]
                    for keyword in flags_to_keywords(add):
                        patch[f"keywords/{keyword}"] = True
                    for keyword in flags_to_keywords(remove):
                        patch[f"keywords/{keyword}"] = None
                if change.add_folders:
                    copy = change.copies[0]
                    patch = change_patches[copy.ref]
                    for mailbox_id in self._ids(change.add_folders):
                        patch[f"mailboxIds/{mailbox_id}"] = True
                for copy in change.copies:
                    remove_from = [folder for folder in change.remove_folders if folder in copy.folders]
                    if not remove_from:
                        continue
                    folder_ids = self._ids(remove_from)
                    patch = change_patches[copy.ref]
                    for mailbox_id in folder_ids:
                        patch[f"mailboxIds/{mailbox_id}"] = None
            except (AuthError, FatalError):
                raise
            except Exception as exc:
                error = wrap(exc)
                if isinstance(error, (AuthError, FatalError)):
                    raise error from exc
                errors[change.source_key] = error
                continue
            for email_id, patch in change_patches.items():
                patches.setdefault(email_id, {}).update(patch)
                sources_by_id[email_id].add(change.source_key)

        ids = list(patches)
        for i in range(0, len(ids), 100):
            batch_ids = ids[i : i + 100]
            batch = {email_id: patches[email_id] for email_id in batch_ids}
            batch_sources = {email_id: sources_by_id[email_id] for email_id in batch_ids}
            try:
                not_updated = retry(lambda batch=batch: self.client.update_emails(batch))
            except RunStopped:
                raise
            except (AuthError, FatalError):
                raise
            except Exception as exc:
                error = wrap(exc)
                if isinstance(error, (AuthError, FatalError)):
                    raise error from exc
                for source_keys in batch_sources.values():
                    for source_key in source_keys:
                        errors[source_key] = error
                continue
            for email_id, error in not_updated.items():
                for source_key in batch_sources.get(email_id, ()):
                    errors[source_key] = JmapError(error)
        return errors

    def to_trash(self, copies: list) -> int:
        trash, _ = self.resolve("@trash", create=True)
        trash_id = self.path_to_id[trash]
        patches = {}
        for copy in copies:
            patch = {f"mailboxIds/{trash_id}": True}
            for folder_id in self._ids(list(copy.folders)):
                if folder_id != trash_id:
                    patch[f"mailboxIds/{folder_id}"] = None
            patches[copy.ref] = patch
        errors = self.client.update_emails(patches)
        if errors:
            raise PermanentError("; ".join(errors.values()))
        return len(patches)


def make_dest(endpoint: Endpoint, options: Options):
    if endpoint.type == "jmap":
        return JmapDest(endpoint, options)
    if endpoint.type == "ews":
        from emailsync.mail.ews_dest import EwsDest

        return EwsDest(endpoint, options)
    return ImapDest(endpoint, options)

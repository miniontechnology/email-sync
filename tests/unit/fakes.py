import threading
from collections import defaultdict, deque
from copy import copy as shallow_copy
from dataclasses import dataclass

from emailsync.mail.dest import StateApplyResult
from emailsync.mail.folders import Folder, gmail_real_targets
from emailsync.mail.source import MessageMeta, Scope, SourceState
from emailsync.mail.state import normalize_flags


@dataclass
class FakeMail:
    key: str
    raw: bytes
    targets: list[str]
    flags: tuple[str, ...] = ()
    size: int | None = None
    archived: bool = False
    uid: int | None = None

    def meta(self, uid):
        return MessageMeta(
            uid,
            self.key,
            list(self.targets),
            self.flags,
            size=len(self.raw) if self.size is None else self.size,
            archived=self.archived,
        )


class FakeMailState:
    def __init__(self, messages=None, gmail=False):
        self.messages = messages or {"INBOX": []}
        self.gmail = gmail
        for values in self.messages.values():
            for uid, message in enumerate(values, start=1):
                if message.uid is None:
                    message.uid = uid
        self.destination = {}
        self.destination_keys = {}
        self.destination_uids = {}
        self.next_destination_uid = {}
        self.dest_flags = {}
        self.destination_raw = {}
        self.raw_keys = {}
        self.dest_instances = []
        self.expunge_after_upload = False
        self.upload_count = 0
        self.body_fetch_count = 0
        self.apply_failures = {}
        self.can_remove = True
        self.lock = threading.RLock()
        self.transient_fetches = 0
        self.upload_fail_after = {}
        self.drop_uploads = False
        self.append_failures = 0
        self.append_after_write_failures = 0
        self.append_errors = []
        self.append_errors_by_folder = {}
        self.dest_reconnects = 0
        self.has_message_override = None
        self.has_message_calls = 0
        self.source_trash_enabled = True
        self.source_move_enabled = True
        self.source_move_count = 0
        self.source_removed_locations = []
        self.unsupported_destination_flags = set()
        self.apply_state_count = 0

    def destination_rows(self, folder):
        keys = list(self.destination.get(folder, []))
        previous_keys = self.destination_keys.get(folder, [])
        previous_uids = self.destination_uids.get(folder, [])
        uids_by_key = defaultdict(deque)
        for key, uid in zip(previous_keys, previous_uids, strict=True):
            uids_by_key[key].append(uid)
        next_uid = self.next_destination_uid.get(folder, max(previous_uids, default=0) + 1)
        uids = []
        for key in keys:
            if uids_by_key[key]:
                uids.append(uids_by_key[key].popleft())
            else:
                uids.append(next_uid)
                next_uid += 1
        self.destination_keys[folder] = keys
        self.destination_uids[folder] = uids
        self.next_destination_uid[folder] = next_uid
        return list(zip(uids, keys, strict=True))


class FakeSource:
    def __init__(self, state, endpoint=None, options=None):
        self.state = state
        self.options = options
        self.gmail = state.gmail

    def connect(self):
        return self

    def reconnect(self):
        return self

    def close(self):
        pass

    def scopes(self):
        scopes = []
        for name in self.state.messages:
            role_name = name.rsplit("/", 1)[-1].lower()
            if (
                self.options
                and self.options.two_way
                and (
                    name in self.options.exclude_folders
                    or role_name in ("junk", "spam")
                    and not self.options.include_spam
                    or role_name == "trash"
                    and not self.options.include_trash
                )
            ):
                continue
            if self.gmail and self.options and role_name in ("junk", "spam"):
                target = self.options.folder_map.get(name) or "@junk"
            elif self.gmail and self.options and role_name == "trash":
                target = self.options.folder_map.get(name) or "@trash"
            elif role_name == "trash":
                target = "@trash"
            else:
                target = name
            scopes.append(
                Scope(
                    name=name,
                    target=target,
                    gmail_labels=self.gmail and role_name == "all mail",
                )
            )
        return scopes

    def folders(self):
        return [
            Folder(
                name=name,
                flags=(
                    ("\\Trash",)
                    if name.rsplit("/", 1)[-1].lower() == "trash"
                    else ("\\Junk",)
                    if name.rsplit("/", 1)[-1].lower() in ("junk", "spam")
                    else ()
                ),
            )
            for name in self.state.messages
        ]

    def open_scope(self, scope):
        return 1, [message.uid for message in self.state.messages[scope.name]]

    def _message(self, scope, uid):
        return next(message for message in self.state.messages[scope] if message.uid == uid)

    def _targets(self, targets):
        if self.gmail and self.options:
            return gmail_real_targets(targets, self.options)[0]
        return list(targets)

    def fetch_meta(self, scope, uids):
        result = {}
        for uid in uids:
            message = self._message(scope.name, uid)
            meta = message.meta(uid)
            if self.gmail:
                if scope.gmail_labels:
                    meta.targets = self._targets(meta.targets)
                else:
                    meta.targets = [scope.target] if scope.target else []
            elif self.options and self.options.two_way:
                meta.targets = ["@trash"] if scope.target == "@trash" else [scope.target]
            result[uid] = meta
        return result

    def fetch_state(self, scope, uids):
        states = {}
        for uid in uids:
            message = self._message(scope.name, uid)
            if self.gmail and not scope.gmail_labels:
                targets = [scope.target] if scope.target else []
            else:
                targets = self._targets(message.targets)
            if self.options and self.options.two_way and not self.gmail:
                targets = ["@trash"] if scope.target == "@trash" else [scope.target]
            states[uid] = SourceState(tuple(message.flags), targets, message.archived)
        return states

    def fetch_bodies(self, scope, uids):
        with self.state.lock:
            self.state.body_fetch_count += 1
            if self.state.transient_fetches:
                self.state.transient_fetches -= 1
                from emailsync.errors import TransientError

                raise TransientError("temporary fake failure")
            return {uid: self._message(scope.name, uid).raw for uid in uids}

    def append(self, folder, raw, flags=(), internaldate=None):
        if self.state.append_failures:
            self.state.append_failures -= 1
            from emailsync.errors import PermanentError

            raise PermanentError("injected append failure")
        key = self.state.raw_keys.get(raw, f"raw:{raw.decode('utf-8', 'replace')}")
        if self.gmail:
            mailbox = next((name for name in self.state.messages if name.lower() == "all mail"), "All Mail")
            message = FakeMail(
                key,
                raw,
                [folder],
                tuple(flags),
                uid=max((item.uid or 0 for item in self.state.messages.get(mailbox, [])), default=0) + 1,
            )
            self.state.messages.setdefault(mailbox, []).append(message)
        else:
            messages = self.state.messages.setdefault(folder, [])
            messages.append(
                FakeMail(
                    key,
                    raw,
                    [folder],
                    tuple(flags),
                    uid=max((item.uid or 0 for item in messages), default=0) + 1,
                )
            )
        if self.state.append_after_write_failures:
            self.state.append_after_write_failures -= 1
            from emailsync.errors import PermanentError

            raise PermanentError("injected post-append failure")
        return len(self.state.messages[mailbox if self.gmail else folder])

    def has_message(self, folder, key):
        self.state.has_message_calls += 1
        if self.state.has_message_override is not None:
            return self.state.has_message_override
        if self.gmail:
            folder = next((name for name in self.state.messages if name.lower() == "all mail"), folder)
        return any(message.key == key for message in self.state.messages.get(folder, []))

    def set_flags(self, locations, add=(), remove=()):
        with self.state.lock:
            for scope, uid in locations:
                message = self._message(scope, uid)
                flags = set(normalize_flags(message.flags))
                flags.update(normalize_flags(add))
                flags.difference_update(normalize_flags(remove))
                message.flags = tuple(sorted(flags))

    def add_folder(self, location, folder):
        scope, uid = location
        message = self._message(scope, uid)
        if self.gmail:
            message.targets = list(dict.fromkeys([*message.targets, folder]))
        else:
            target = self.state.messages.setdefault(folder, [])
            if not any(item.key == message.key for item in target):
                clone = shallow_copy(message)
                clone.uid = max((item.uid or 0 for item in target), default=0) + 1
                target.append(clone)
        return True

    def remove_folder(self, location, folder):
        self.state.source_removed_locations.append(location)
        scope, uid = location
        message = self._message(scope, uid)
        if self.gmail:
            message.targets = [target for target in message.targets if target != folder]
            return True
        if self.state.can_remove:
            self.state.messages[scope].remove(message)
            return True
        return False

    def move_folder(self, location, folder):
        if self.gmail or not self.state.source_move_enabled:
            return False
        self.state.source_move_count += 1
        scope, uid = location
        message = self._message(scope, uid)
        self.state.messages[scope].remove(message)
        target = self.state.messages.setdefault(folder, [])
        message.uid = max((item.uid or 0 for item in target), default=0) + 1
        target.append(message)
        return True

    def trash_folder(self):
        return next((name for name in self.state.messages if name.lower() == "trash"), None)

    def to_trash(self, locations):
        if not self.state.source_trash_enabled:
            from emailsync.errors import PermanentError

            raise PermanentError("Source has no Trash folder; message was not deleted")
        for scope, uid in list(locations):
            if scope.lower() == "trash":
                continue
            message = self._message(scope, uid)
            if self.gmail:
                message.targets = ["@trash"]
            else:
                self.state.messages[scope].remove(message)
                trash = self.state.messages.setdefault("Trash", [])
                message.uid = max((item.uid or 0 for item in trash), default=0) + 1
                trash.append(message)
        return len(locations)


class FakeDest:
    index_mode = "lazy"

    def __init__(self, state, endpoint=None, options=None):
        self.state = state
        self.options = options
        self.cache = None
        self.header_fetch_count = 0
        self.state.dest_instances.append(self)

    def connect(self):
        return self

    def reconnect(self):
        self.state.dest_reconnects += 1
        return self

    def close(self):
        pass

    def resolve(self, target, create=True):
        if target.startswith("@") and self.options and self.options.two_way:
            target = {
                "@inbox": "INBOX",
                "@trash": "Trash",
                "@sent": "Sent",
                "@drafts": "Drafts",
                "@junk": "Junk",
                "@archive": "Archive",
            }.get(target, target)
        if create:
            self.state.destination.setdefault(target, [])
        return target, target in self.state.destination

    def index_folder(self, name, index):
        if index.is_indexed(name):
            return
        with self.state.lock:
            messages = self.state.destination_rows(name)
            current = [(str(uid), key, self.state.dest_flags.get((name, key), ())) for uid, key in messages]
            if self.cache is None:
                self.header_fetch_count += len(current)
                cached = {
                    uid: {"match_key": key, "data": {"flags": list(flags)}} for uid, key, flags in current
                }
            else:
                previous = self.cache.folder(name)
                old_items = self.cache.items(name)
                rebuild = self.cache.needs_full_rebuild(name) or previous is None
                current_uids = {uid for uid, _key, _flags in current}
                if rebuild:
                    self.header_fetch_count += len(current)
                    cached = {
                        uid: {"match_key": key, "data": {"flags": list(flags)}} for uid, key, flags in current
                    }
                else:
                    new_uids = current_uids - set(old_items)
                    self.header_fetch_count += len(new_uids)
                    cached = {uid: old_items.get(uid, {}).copy() for uid, _key, _flags in current}
                    for uid, key, flags in current:
                        if uid in new_uids:
                            cached[uid] = {"match_key": key, "data": {"flags": list(flags)}}
                        else:
                            cached[uid]["data"] = {"flags": list(flags)}
                    self.cache.commit(
                        name,
                        uidvalidity=1,
                        highestmodseq=None,
                        items=[(uid, cached[uid]["match_key"], cached[uid]["data"]) for uid in current_uids],
                        deleted=set(old_items) - current_uids,
                    )
                if rebuild:
                    self.cache.commit(
                        name,
                        uidvalidity=1,
                        highestmodseq=None,
                        items=[(uid, cached[uid]["match_key"], cached[uid]["data"]) for uid in current_uids],
                        replace=True,
                    )
                    self.cache.mark_rebuilt(name)
            for uid, _key, flags in current:
                key = cached[uid]["match_key"]
                index.add(name, key)
                if self.options is None or self.options.sync_flags_labels or self.options.two_way:
                    index.add_ref(
                        key,
                        f"{name}:1:{uid}",
                        [name],
                        flags,
                    )
            index.mark_indexed(name)

    def index_all(self, index):
        for name in self.state.destination:
            self.index_folder(name, index)

    def upload(self, raw, folders, flags, internaldate, key, index, done: dict[str, str] | None = None):
        done = done if done is not None else {}
        with self.state.lock:
            self.state.upload_count += 1
            if self.state.append_errors:
                raise self.state.append_errors.pop(0)
            refs = []
            remaining = self.state.upload_fail_after.get(key)
            if remaining is not None:
                if remaining <= 0:
                    self.state.upload_fail_after.pop(key, None)
                    from emailsync.errors import PermanentError

                    raise PermanentError("injected upload failure")
                self.state.upload_fail_after[key] = remaining - 1
            if not self.state.drop_uploads:
                for folder in folders:
                    if folder in done:
                        refs.append(done[folder])
                        continue
                    errors = self.state.append_errors_by_folder.get(folder)
                    if errors:
                        raise errors.pop(0)
                    messages = self.state.destination.setdefault(folder, [])
                    self.state.destination_rows(folder)
                    messages.append(key)
                    uid = self.state.destination_rows(folder)[-1][0]
                    self.state.dest_flags[(folder, key)] = normalize_flags(flags)
                    self.state.destination_raw[key] = raw
                    self.state.raw_keys[raw] = key
                    ref = f"{folder}:1:{uid}"
                    done[folder] = ref
                    refs.append(ref)
                    if self.state.expunge_after_upload:
                        messages.pop()
                        self.state.destination_rows(folder)
                        self.state.dest_flags.pop((folder, key), None)
                        self.state.destination_raw.pop(key, None)
        return ";".join(refs) or "fake-ref"

    def _key_for_ref(self, ref):
        folder, _validity, uid = ref.rsplit(":", 2)
        key = next(key for item_uid, key in self.state.destination_rows(folder) if item_uid == int(uid))
        return folder, int(uid), key

    def fetch_raw(self, ref):
        _folder, _uid, key = self._key_for_ref(ref)
        return self.state.destination_raw[key]

    def fetch_internaldate(self, _ref):
        return None

    def apply_state(self, changes, retry):
        errors = {}
        unsupported_flags = defaultdict(set)
        with self.state.lock:
            self.state.apply_state_count += 1
            for change in changes:
                remaining = self.state.apply_failures.get(change.source_key, 0)
                if remaining:
                    self.state.apply_failures[change.source_key] = remaining - 1
                    errors[change.source_key] = "injected state update failure"
                    continue
                for copy, add, remove in change.flag_ops:
                    unsupported = set(add | remove) & self.state.unsupported_destination_flags
                    unsupported_flags[change.source_key].update(unsupported)
                    add = set(add) - unsupported
                    remove = set(remove) - unsupported
                    for folder in copy.folders:
                        _ref_folder, _uid, key = self._key_for_ref(copy.ref)
                        flags = set(self.state.dest_flags.get((folder, key), copy.flags))
                        flags.update(add)
                        flags.difference_update(remove)
                        self.state.dest_flags[(folder, key)] = frozenset(flags)
                source_copy = next(
                    (
                        copy
                        for copy in change.copies
                        if not (copy.folders and copy.folders <= set(change.remove_folders))
                    ),
                    change.copies[0] if change.copies else None,
                )
                if change.add_folders and source_copy:
                    source_folder, _uid, key = self._key_for_ref(source_copy.ref)
                    flags = self.state.dest_flags.get((source_folder, key), source_copy.flags)
                    for folder in change.add_folders:
                        if folder not in self.state.destination:
                            errors[change.source_key] = f"destination folder {folder!r} does not exist"
                            break
                        self.state.destination[folder].append(key)
                        self.state.dest_flags[(folder, key)] = flags
                for copy in change.copies:
                    for folder in change.remove_folders:
                        if folder not in copy.folders:
                            continue
                        _ref_folder, _uid, key = self._key_for_ref(copy.ref)
                        try:
                            self.state.destination[folder].remove(key)
                        except (KeyError, ValueError):
                            pass
                        if key not in self.state.destination.get(folder, []):
                            self.state.dest_flags.pop((folder, key), None)
        return StateApplyResult(errors, unsupported_flags)

    def to_trash(self, copies):
        trash = self.resolve("@trash", create=True)[0]
        with self.state.lock:
            for copy_ref in copies:
                folder, _uid, key = self._key_for_ref(copy_ref.ref)
                if folder == trash:
                    continue
                try:
                    self.state.destination[folder].remove(key)
                except (KeyError, ValueError):
                    continue
                self.state.destination.setdefault(trash, []).append(key)
                self.state.dest_flags[(trash, key)] = self.state.dest_flags.get((folder, key), copy_ref.flags)
                self.state.dest_flags.pop((folder, key), None)
        return len(copies)

    @property
    def can_remove(self):
        return self.state.can_remove


def factories(state):
    return (
        lambda endpoint, options: FakeSource(state, endpoint, options),
        lambda endpoint, options: FakeDest(state, endpoint, options),
    )

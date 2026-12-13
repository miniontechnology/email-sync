"""Read Google Takeout mbox files as a one-way mail source."""

import datetime as dt
import email
import email.policy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
import threading
import weakref
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from emailsync.errors import FatalError, PermanentError, TransientError
from emailsync.mail.fingerprint import summary_from_headers
from emailsync.mail.folders import gmail_real_targets

MBOX_FILE_SUFFIXES = (".mbox", ".zip", ".tgz", ".tar.gz")

_BUFFER_SIZE = 1024 * 1024
_HEADER_LIMIT = 256 * 1024
_INDEX_FORMAT_VERSION = 2
_SEPARATOR_RE = re.compile(
    rb"^From \S+ +(Mon|Tue|Wed|Thu|Fri|Sat|Sun) "
    rb"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
    rb"+\d{1,2} \d{2}:\d{2}:\d{2}( [+-]\d{4})? \d{4}\r?$"
)
_PART_RE = re.compile(r"^(.*)_([0-9]+)$")
_SYSTEM_LABELS = {
    "inbox": "\\Inbox",
    "sent": "\\Sent",
    "draft": "\\Draft",
    "drafts": "\\Draft",
    "spam": "\\Spam",
    "trash": "\\Trash",
    "starred": "\\Starred",
    "important": "\\Important",
}
_IGNORED_LABELS = {"unread", "opened", "archived"}

_LOCK_GUARD = threading.Lock()
_ARCHIVE_LOCKS: dict[str, threading.Lock] = {}
_INDEX_LOCKS: dict[str, threading.Lock] = {}
_PARSED_GROUP_GUARD = threading.Lock()
_PARSED_GROUP_CACHE: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_PATH_PARSED_GROUP_CACHE: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_PARSED_GROUP_BUILD_LOCKS = {}


@dataclass(frozen=True, slots=True)
class _MboxRecord:
    seq: int
    segments: tuple[tuple[str, int, int], ...]
    size: int
    match_key: str
    subject: str
    labels: tuple[str, ...]
    internaldate: str | None
    trim_length: int
    ends_at_eof: bool


@dataclass(frozen=True, slots=True)
class _MboxGroup:
    validity: int
    messages: Mapping[int, _MboxRecord]


@dataclass(frozen=True, slots=True, weakref_slot=True)
class _ParsedGroupsHolder:
    groups: Mapping[str, _MboxGroup]
    file_stats: Mapping[str, tuple[int, int, int]]


def _parsed_group_lock(key: tuple) -> threading.Lock:
    with _PARSED_GROUP_GUARD:
        return _PARSED_GROUP_BUILD_LOCKS.setdefault(key, threading.Lock())


def _content_key(path: Path) -> str:
    resolved = path.expanduser().resolve()
    stat = resolved.stat()
    material = json.dumps([str(resolved), stat.st_size, stat.st_mtime_ns], separators=(",", ":")).encode()
    return hashlib.sha256(material).hexdigest()[:16]


def archive_key(path: str | Path) -> str:
    return _content_key(Path(path))


def mbox_fingerprint(path: str | Path) -> str:
    return _content_key(Path(path))


def _stat_identity(stat_result) -> tuple[int, int, int]:
    return stat_result.st_size, stat_result.st_mtime_ns, stat_result.st_ino


def extract_directory(work_dir: str | Path, key: str) -> Path:
    return Path(work_dir) / "extract" / key


def _safe_extract_directory(work_dir: Path, key: str) -> Path | None:
    work_root = work_dir.resolve()
    extract_root = work_dir / "extract"
    if extract_root.is_symlink():
        return None
    try:
        resolved_extract_root = extract_root.resolve()
        if resolved_extract_root.parent != work_root:
            return None
        directory = extract_root / key
        if directory.is_symlink():
            return None
        if directory.exists() and directory.resolve().parent != resolved_extract_root:
            return None
        if directory.exists() and not directory.is_dir():
            return None
    except (OSError, RuntimeError):
        return None
    return directory


def _safe_index_directory(work_dir: Path) -> Path | None:
    work_root = work_dir.resolve()
    index_root = work_dir / "index"
    if index_root.is_symlink():
        return None
    try:
        if index_root.resolve().parent != work_root or (index_root.exists() and not index_root.is_dir()):
            return None
    except (OSError, RuntimeError):
        return None
    return index_root


def archive_lock_for(key: str) -> threading.Lock:
    with _LOCK_GUARD:
        return _ARCHIVE_LOCKS.setdefault(key, threading.Lock())


def index_lock_for(fingerprint: str) -> threading.Lock:
    with _LOCK_GUARD:
        return _INDEX_LOCKS.setdefault(fingerprint, threading.Lock())


def _is_mbox_name(name: str) -> bool:
    return name.lower().endswith(".mbox")


def _decode_label_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _split_labels(value: str) -> list[str]:
    labels = []
    current = []
    quoted = False
    escaped = False
    for char in value:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\" and quoted:
            current.append(char)
            escaped = True
            continue
        if char == '"':
            quoted = not quoted
            current.append(char)
            continue
        if char == "," and not quoted:
            label = "".join(current).strip()
            if label:
                labels.append(label)
            current = []
            continue
        current.append(char)
    label = "".join(current).strip()
    if label:
        labels.append(label)
    return labels


def translate_labels(labels: list[str]) -> list[str]:
    translated = []
    seen = set()
    for raw in labels:
        label = raw.strip().strip('"').strip()
        lowered = label.casefold()
        if lowered == "chat" or lowered in _IGNORED_LABELS or lowered.startswith(("category ", "category:")):
            continue
        translated_label = _SYSTEM_LABELS.get(lowered.lstrip("\\"), label)
        identity = (
            translated_label.casefold() if translated_label in _SYSTEM_LABELS.values() else translated_label
        )
        if identity not in seen:
            seen.add(identity)
            translated.append(translated_label)
    return translated


def _has_label(labels: list[str], name: str) -> bool:
    return any(label.casefold() == name.casefold() for label in labels)


def _is_chat(labels: list[str]) -> bool:
    return any(label.casefold() == "chat" for label in labels)


def _parse_datetime(value: str | bytes | None) -> dt.datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, bytes):
            value = value.decode("ascii", "replace")
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    return parsed.replace(tzinfo=dt.UTC) if parsed.tzinfo is None else parsed


def _separator_datetime(line: bytes) -> dt.datetime | None:
    without_newline = line[:-1] if line.endswith(b"\n") else line
    without_newline = without_newline.removesuffix(b"\r")
    match = re.match(rb"^From \S+ +(.*)$", without_newline)
    if not match:
        return None
    value = match.group(1).decode("ascii", "replace")
    for date_format in ("%a %b %d %H:%M:%S %z %Y", "%a %b %d %H:%M:%S %Y"):
        try:
            parsed = dt.datetime.strptime(value, date_format)
        except ValueError:
            continue
        return parsed.replace(tzinfo=dt.UTC) if parsed.tzinfo is None else parsed
    return _parse_datetime(value)


def _headers_for_message(header_bytes: bytes, separator: bytes) -> tuple[dict, list[str], dt.datetime | None]:
    summary = summary_from_headers(header_bytes)
    message = email.message_from_bytes(header_bytes, policy=email.policy.compat32)
    labels = _split_labels(_decode_label_header(message.get("X-Gmail-Labels")))
    internaldate = _separator_datetime(separator) or _parse_datetime(message.get("Date"))
    return summary, labels, internaldate


def _safe_member_name(member_name: str, used: set[str]) -> str:
    normalized = member_name.replace("\\", "/")
    basename = PurePosixPath(normalized).name
    if not basename or basename in (".", ".."):
        basename = "Takeout.mbox"
    stem, suffix = basename[:-5] or "Takeout", basename[-5:]
    candidate = basename
    number = 2
    while candidate.casefold() in used:
        candidate = f"{stem} ({number}){suffix}"
        number += 1
    used.add(candidate.casefold())
    return candidate


def _valid_marker_files(directory: Path) -> list[Path] | None:
    marker = directory / "complete.json"
    if directory.is_symlink() or marker.is_symlink():
        return None
    try:
        root = directory.resolve()
        if root.parent != directory.parent.resolve():
            return None
        files = json.loads(marker.read_text(encoding="utf-8")).get("files")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(files, list):
        return None
    paths = []
    for name in files:
        if not isinstance(name, str) or Path(name).name != name or not _is_mbox_name(name):
            return None
        path = directory / name
        try:
            if path.is_symlink() or path.resolve().parent != root or not path.is_file():
                return None
        except (OSError, RuntimeError):
            return None
        paths.append(path.resolve())
    return paths


class MboxSource:
    def __init__(self, endpoint, options, work_dir=None):
        from emailsync.mail.source import Scope

        self.endpoint = endpoint
        self.options = options
        self.work_dir = Path(work_dir) if work_dir is not None else None
        if self.work_dir is None:
            from emailsync.config import load_settings

            self.work_dir = load_settings().data_dir / "takeout"
        self.cache = None
        self.gmail = False
        self.on_status = None
        self.on_log = None
        self._scope_type = Scope
        self._prepared = False
        self._files: list[Path] = []
        self._groups_holder: _ParsedGroupsHolder | None = None
        self._groups: Mapping[str, _MboxGroup] = MappingProxyType({})
        self._handles = {}
        self._handles_lock = threading.RLock()
        self._since = dt.date.fromisoformat(options.since) if options.since else None
        self._chat_logged = False

    def connect(self) -> None:
        if self._prepared:
            return
        files = self._input_files(prepare=True)
        if not files:
            raise PermanentError("No .mbox files found in the Takeout input.")
        resolved_files = tuple(path.resolve() for path in files)
        work_dir_key = str(self.work_dir.resolve())
        path_key = (work_dir_key, tuple(str(path) for path in resolved_files))
        with _parsed_group_lock(("paths", path_key)):
            with _PARSED_GROUP_GUARD:
                holder = _PATH_PARSED_GROUP_CACHE.get(path_key)
            if holder is None:
                file_fingerprints = tuple((str(path), mbox_fingerprint(path)) for path in resolved_files)
                cache_key = (work_dir_key, file_fingerprints)
                with _parsed_group_lock(("fingerprints", cache_key)):
                    with _PARSED_GROUP_GUARD:
                        holder = _PARSED_GROUP_CACHE.get(cache_key)
                    if holder is None:
                        index_root = _safe_index_directory(self.work_dir)
                        if index_root is None:
                            raise PermanentError("Unsafe Takeout index directory")
                        index_root.mkdir(parents=True, exist_ok=True)
                        indexed = []
                        for path, (_resolved, fingerprint) in zip(
                            resolved_files, file_fingerprints, strict=True
                        ):
                            index_path = index_root / f"{fingerprint}.db"
                            records, leading, file_stat = self._load_or_build_index(
                                path, fingerprint, index_path
                            )
                            indexed.append(
                                {
                                    "path": path,
                                    "fingerprint": fingerprint,
                                    "records": records,
                                    "leading": leading,
                                    "file_stat": file_stat,
                                }
                            )
                        file_stats = MappingProxyType(
                            {str(item["path"]): item["file_stat"] for item in indexed}
                        )
                        holder = _ParsedGroupsHolder(
                            MappingProxyType(self._build_groups(indexed)), file_stats
                        )
                        with _PARSED_GROUP_GUARD:
                            existing = _PARSED_GROUP_CACHE.get(cache_key)
                            if existing is None:
                                _PARSED_GROUP_CACHE[cache_key] = holder
                            else:
                                holder = existing
                    with _PARSED_GROUP_GUARD:
                        _PATH_PARSED_GROUP_CACHE[path_key] = holder
            self._files = files
            self._groups_holder = holder
            self._groups = holder.groups
            self._prepared = True

    def close(self) -> None:
        with self._handles_lock:
            for handle in self._handles.values():
                try:
                    handle.close()
                except OSError:
                    pass
            self._handles.clear()
        self._groups_holder = None
        self._groups = MappingProxyType({})

    def reconnect(self) -> None:
        return None

    def ensure_scope(self, _scope) -> None:
        return None

    def folders(self) -> list:
        return []

    def trash_folder(self):
        return None

    def has_message(self, *_args):
        return None

    def _status(self, message: str) -> None:
        if self.on_status:
            self.on_status(message)

    def _log(self, message: str, level: str = "info") -> None:
        if self.on_log:
            self.on_log(message, level)

    def _input_files(self, prepare: bool) -> list[Path] | None:
        files = []
        for name in self.endpoint.files or []:
            path = Path(name).expanduser()
            if not path.is_file():
                if prepare:
                    raise PermanentError(f"Takeout file not found: {name}")
                return None
            path = path.resolve()
            lowered = path.name.lower()
            if lowered.endswith(".mbox"):
                files.append(path)
                continue
            if not lowered.endswith((".zip", ".tgz", ".tar.gz")):
                if prepare:
                    raise PermanentError(f"Unsupported Takeout file type: {path.name}")
                return None
            key = archive_key(path)
            directory = _safe_extract_directory(self.work_dir, key)
            if directory is None:
                if prepare:
                    raise PermanentError(f"Unsafe Takeout extraction directory for {path.name}")
                return None
            if prepare:
                files.extend(self._extract_archive(path, key, directory))
            else:
                extracted = _valid_marker_files(directory)
                if extracted is None:
                    return None
                files.extend(extracted)
        unique = []
        seen = set()
        for path in files:
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                unique.append(resolved)
        return unique

    def _extract_archive(self, archive: Path, key: str, directory: Path) -> list[Path]:
        lock = archive_lock_for(key)
        with lock:
            extract_root = directory.parent
            if extract_root.is_symlink():
                raise PermanentError(f"Unsafe Takeout extraction directory for {archive.name}")
            extract_root.mkdir(parents=True, exist_ok=True)
            if directory.is_symlink():
                raise PermanentError(f"Unsafe Takeout extraction directory for {archive.name}")
            current = _valid_marker_files(directory)
            if current is not None:
                return current
            directory.mkdir(parents=True, exist_ok=True)
            marker = directory / "complete.json"
            if marker.exists() and not marker.is_file():
                raise PermanentError(f"Unsafe completion marker in Takeout extraction for {archive.name}")
            marker.unlink(missing_ok=True)
            marker_partial = directory / "complete.json.partial"
            if marker_partial.is_symlink():
                raise PermanentError(f"Unsafe partial marker in Takeout extraction for {archive.name}")
            if marker_partial.exists() and not marker_partial.is_file():
                raise PermanentError(f"Unsafe partial marker in Takeout extraction for {archive.name}")
            marker_partial.unlink(missing_ok=True)
            used = set()
            extracted = []
            try:
                if archive.name.lower().endswith(".zip"):
                    with zipfile.ZipFile(archive) as source:
                        members = [
                            (item.filename, item.file_size, lambda item=item: source.open(item))
                            for item in source.infolist()
                            if not item.is_dir() and _is_mbox_name(item.filename)
                        ]
                        for member_name, size, open_member in members:
                            extracted.append(
                                self._extract_member(directory, archive, member_name, size, open_member, used)
                            )
                else:
                    with tarfile.open(archive, "r:gz") as source:
                        members = [
                            (item.name, item.size, lambda item=item: source.extractfile(item))
                            for item in source.getmembers()
                            if item.isfile() and _is_mbox_name(item.name)
                        ]
                        for member_name, size, open_member in members:
                            extracted.append(
                                self._extract_member(directory, archive, member_name, size, open_member, used)
                            )
            except PermanentError:
                raise
            except Exception as exc:
                raise PermanentError(f"Could not unpack Takeout archive {archive.name}: {exc}") from exc
            names = [path.name for path in extracted]
            temporary = marker_partial
            try:
                with temporary.open("w", encoding="utf-8") as output:
                    json.dump({"files": names}, output)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, marker)
            except OSError as exc:
                raise PermanentError(
                    f"Could not write Takeout completion marker for {archive.name}: {exc}"
                ) from exc
            return extracted

    def _extract_member(self, directory, archive, member_name, size, open_member, used):
        member_name = str(member_name)
        if self.on_status:
            self._status(f"Unpacking {archive.name}")
        free = shutil.disk_usage(directory).free
        if free < size:
            raise PermanentError(
                f"Not enough free disk space to unpack {member_name}: "
                f"needs {size / 1_000_000_000:.2f} GB, {free / 1_000_000_000:.2f} GB free"
            )
        name = _safe_member_name(member_name, used)
        destination = directory / name
        partial = directory / f"{name}.partial"
        if destination.is_symlink() or partial.is_symlink():
            raise PermanentError(f"Unsafe Takeout archive member path {member_name}")
        if partial.exists() and not partial.is_file():
            raise PermanentError(f"Unsafe Takeout archive member path {member_name}")
        partial.unlink(missing_ok=True)
        stream = open_member()
        if stream is None:
            raise PermanentError(f"Could not read Takeout archive member {member_name}")
        written = 0
        try:
            with stream, partial.open("wb") as output:
                while chunk := stream.read(_BUFFER_SIZE):
                    output.write(chunk)
                    written += len(chunk)
                output.flush()
                os.fsync(output.fileno())
        except PermanentError:
            raise
        except Exception as exc:
            raise PermanentError(f"Could not unpack Takeout archive member {member_name}: {exc}") from exc
        if written != size:
            raise PermanentError(
                f"Takeout archive member {member_name} was truncated: expected {size} bytes, read {written}"
            )
        os.replace(partial, destination)
        return destination.resolve()

    def _scan_mbox(self, path: Path, write_record):
        leading_length = 0
        leading_trim = 0
        leading_last_line = None
        count = 0
        current_start = None
        current_separator = b""
        header = bytearray()
        header_done = False
        last_line = None
        initial_stat = path.stat()
        with path.open("rb", buffering=_BUFFER_SIZE) as source:
            while True:
                line_start = source.tell()
                line = source.readline()
                if not line:
                    break
                line_end = source.tell()
                candidate = line[:-1] if line.endswith(b"\n") else line
                is_separator = line.startswith(b"From ") and _SEPARATOR_RE.fullmatch(candidate) is not None
                if is_separator:
                    if current_start is None:
                        leading_length = line_start
                        leading_trim = len(leading_last_line) if leading_last_line in (b"\n", b"\r\n") else 0
                    else:
                        count += 1
                        write_record(
                            self._record(
                                path,
                                count,
                                current_start,
                                line_start,
                                last_line,
                                current_separator,
                                bytes(header),
                                ends_at_eof=False,
                            )
                        )
                    current_start = line_end
                    current_separator = line
                    header = bytearray()
                    header_done = False
                    last_line = None
                    continue
                if current_start is None:
                    leading_last_line = line
                    continue
                if current_start is not None:
                    if not header_done:
                        if line in (b"\n", b"\r\n"):
                            header_done = True
                        elif len(header) < _HEADER_LIMIT:
                            header.extend(line[: _HEADER_LIMIT - len(header)])
                    last_line = line
            if current_start is not None:
                count += 1
                write_record(
                    self._record(
                        path,
                        count,
                        current_start,
                        source.tell(),
                        last_line,
                        current_separator,
                        bytes(header),
                        ends_at_eof=True,
                    )
                )
            elif not leading_length:
                leading_length = source.tell()
                leading_trim = len(leading_last_line) if leading_last_line in (b"\n", b"\r\n") else 0
        final_stat = path.stat()
        if _stat_identity(initial_stat) != _stat_identity(final_stat):
            raise TransientError(f"Takeout file changed while it was being indexed: {path.name}")
        return (0, leading_length, leading_trim), count, _stat_identity(final_stat)

    @staticmethod
    def _record(path, sequence, start, boundary, last_line, separator, header, ends_at_eof):
        summary, labels, internaldate = _headers_for_message(header, separator)
        return _MboxRecord(
            seq=sequence,
            segments=((str(path.resolve()), start, boundary),),
            size=max(0, boundary - start),
            match_key=summary["key"],
            subject=summary["subject"],
            labels=tuple(labels),
            internaldate=internaldate.isoformat() if internaldate else None,
            trim_length=len(last_line) if last_line in (b"\n", b"\r\n") else 0,
            ends_at_eof=ends_at_eof,
        )

    def _load_or_build_index(self, path: Path, fingerprint: str, index_path: Path):
        lock = index_lock_for(fingerprint)
        with lock:
            if index_path.is_symlink():
                index_path.unlink(missing_ok=True)
            if index_path.exists() and not index_path.is_file():
                raise PermanentError(f"Unsafe Takeout index path {index_path.name}")
            if index_path.is_file():
                try:
                    records, leading, file_stat = self._read_index(index_path, fingerprint)
                    if file_stat == _stat_identity(path.stat()):
                        return records, leading, file_stat
                except (OSError, sqlite3.DatabaseError, ValueError, TypeError, KeyError):
                    pass
                index_path.unlink(missing_ok=True)
            index_path.parent.mkdir(parents=True, exist_ok=True)
            partial = index_path.with_name(index_path.name + ".partial")
            if partial.is_symlink():
                partial.unlink(missing_ok=True)
            if partial.exists() and not partial.is_file():
                raise PermanentError(f"Unsafe partial Takeout index {partial.name}")
            partial.unlink(missing_ok=True)
            if self.on_status:
                self._status(f"Indexing {path.name}")
            connection = sqlite3.connect(partial)
            batch = []
            insert_sql = "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"

            def write_record(record):
                batch.append(
                    (
                        record.seq,
                        json.dumps([list(segment) for segment in record.segments]),
                        record.size,
                        record.match_key,
                        record.subject,
                        json.dumps(record.labels, ensure_ascii=False),
                        record.internaldate,
                        record.trim_length,
                        int(record.ends_at_eof),
                    )
                )
                if len(batch) >= 1000:
                    connection.executemany(insert_sql, batch)
                    batch.clear()

            try:
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute(
                    "CREATE TABLE messages ("
                    "seq INTEGER PRIMARY KEY, segments TEXT NOT NULL, size INTEGER NOT NULL, "
                    "match_key TEXT NOT NULL, subject TEXT NOT NULL, labels TEXT NOT NULL, "
                    "internaldate TEXT, trim_length INTEGER NOT NULL, ends_at_eof INTEGER NOT NULL)"
                )
                connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                leading, count, file_stat = self._scan_mbox(path, write_record)
                if batch:
                    connection.executemany(insert_sql, batch)
                if file_stat != _stat_identity(path.stat()):
                    raise TransientError(f"Takeout file changed while it was being indexed: {path.name}")
                connection.executemany(
                    "INSERT INTO metadata VALUES (?, ?)",
                    (
                        ("leading_offset", str(leading[0])),
                        ("leading_length", str(leading[1])),
                        ("leading_trim", str(leading[2])),
                        ("fingerprint", fingerprint),
                        ("format_version", str(_INDEX_FORMAT_VERSION)),
                        ("file_stat_size", str(file_stat[0])),
                        ("file_stat_mtime_ns", str(file_stat[1])),
                        ("file_stat_inode", str(file_stat[2])),
                    ),
                )
                connection.commit()
            finally:
                connection.close()
            if file_stat != _stat_identity(path.stat()):
                raise TransientError(f"Takeout file changed while it was being indexed: {path.name}")
            os.replace(partial, index_path)
            if self.on_status:
                self._status(f"Indexing {path.name} ({count} messages)")
            return self._read_index(index_path, fingerprint)

    @staticmethod
    def _read_index(index_path: Path, fingerprint: str | None = None):
        uri = f"{index_path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            records = []
            for row in connection.execute(
                "SELECT seq, segments, size, match_key, subject, labels, internaldate, "
                "trim_length, ends_at_eof "
                "FROM messages ORDER BY seq"
            ):
                segments = tuple(
                    (str(filename), int(start), int(end)) for filename, start, end in json.loads(row[1])
                )
                records.append(
                    _MboxRecord(
                        seq=int(row[0]),
                        segments=segments,
                        size=int(row[2]),
                        match_key=row[3],
                        subject=row[4],
                        labels=tuple(json.loads(row[5])),
                        internaldate=row[6],
                        trim_length=int(row[7]),
                        ends_at_eof=bool(row[8]),
                    )
                )
            metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        finally:
            connection.close()
        if fingerprint is not None and metadata.get("fingerprint") != fingerprint:
            raise ValueError("Mbox index fingerprint does not match its path")
        if metadata.get("format_version") != str(_INDEX_FORMAT_VERSION):
            raise ValueError("Mbox index format version does not match")
        leading = (
            int(metadata["leading_offset"]),
            int(metadata["leading_length"]),
            int(metadata["leading_trim"]),
        )
        file_stat = (
            int(metadata["file_stat_size"]),
            int(metadata["file_stat_mtime_ns"]),
            int(metadata["file_stat_inode"]),
        )
        return records, leading, file_stat

    def _build_groups(self, indexed: list[dict]) -> dict[str, _MboxGroup]:
        grouped = {}
        for item in indexed:
            path = item["path"]
            match = _PART_RE.match(path.stem)
            name = match.group(1) if match else path.stem
            number = int(match.group(2)) if match else 0
            grouped.setdefault(name, []).append((number, path.name.casefold(), item))

        result = {}
        for name, parts in grouped.items():
            parts.sort(key=lambda part: (part[0], part[1]))
            messages = {}
            validity_fingerprints = []
            next_uid = 1
            last_uid = None
            for part_number, (_number, _sort_name, item) in enumerate(parts):
                path = item["path"]
                validity_fingerprints.append(item["fingerprint"])
                leading_offset, leading_length, leading_trim = item["leading"]
                has_continuation = leading_length and not self._range_is_whitespace(
                    path, leading_offset, leading_length
                )
                if part_number and last_uid is not None and not has_continuation:
                    messages[last_uid] = self._trim_record(messages[last_uid])
                if has_continuation:
                    if part_number == 0:
                        self._log(
                            f"{leading_length} bytes before the first message in {path.name} were skipped",
                            "warning",
                        )
                    elif last_uid is not None:
                        previous = messages[last_uid]
                        continued = replace(
                            previous,
                            segments=previous.segments
                            + ((str(path), leading_offset, leading_offset + leading_length),),
                            size=previous.size + leading_length,
                            trim_length=leading_trim,
                            ends_at_eof=not item["records"],
                        )
                        messages[last_uid] = (
                            continued if not item["records"] else self._trim_record(continued)
                        )
                    else:
                        self._log(
                            f"{leading_length} bytes before the first message in {path.name} were skipped",
                            "warning",
                        )
                for record in item["records"]:
                    messages[next_uid] = record if record.ends_at_eof else self._trim_record(record)
                    last_uid = next_uid
                    next_uid += 1
            if last_uid is not None:
                messages[last_uid] = self._trim_record(messages[last_uid])
            if not messages and any(
                item["leading"][1]
                and not self._range_is_whitespace(item["path"], item["leading"][0], item["leading"][1])
                for _number, _sort_name, item in parts
            ):
                raise PermanentError(f"{name} doesn't look like an mbox file (no messages found).")
            validity = int(
                hashlib.sha256(json.dumps(sorted(validity_fingerprints)).encode()).hexdigest()[:8],
                16,
            )
            result[name] = _MboxGroup(validity, MappingProxyType(messages))
        return result

    @staticmethod
    def _trim_record(record: _MboxRecord) -> _MboxRecord:
        trim_length = min(record.trim_length, record.segments[-1][2] - record.segments[-1][1])
        if not trim_length:
            return replace(record, trim_length=0, ends_at_eof=False)
        filename, start, end = record.segments[-1]
        segments = record.segments[:-1] + ((filename, start, end - trim_length),)
        return replace(
            record,
            segments=segments,
            size=max(0, record.size - trim_length),
            trim_length=0,
            ends_at_eof=False,
        )

    @staticmethod
    def _range_is_whitespace(path: Path, start: int, length: int) -> bool:
        with path.open("rb", buffering=_BUFFER_SIZE) as source:
            source.seek(start)
            remaining = length
            while remaining:
                chunk = source.read(min(_BUFFER_SIZE, remaining))
                if not chunk:
                    break
                if chunk.strip():
                    return False
                remaining -= len(chunk)
        return True

    def _log_chat_count(self) -> None:
        if self._chat_logged:
            return
        count = sum(
            1
            for group in self._groups.values()
            for message in group.messages.values()
            if _is_chat(message.labels)
        )
        self._log(f"Skipped {count} Google Chat message(s) from Takeout mbox")
        self._chat_logged = True

    def scopes(self):
        if not self._prepared:
            self.connect()
        self._log_chat_count()
        return [self._scope_type(name=name, gmail_labels=True) for name in self._groups]

    def open_scope(self, scope):
        if not self._prepared:
            self.connect()
        group = self._groups.get(scope.name)
        if group is None:
            raise PermanentError(f"Unknown Takeout mbox scope: {scope.name}")
        uids = []
        for uid, message in group.messages.items():
            labels = translate_labels(message.labels)
            if _is_chat(message.labels):
                continue
            if _has_label(labels, "\\Trash"):
                if not self.options.include_trash:
                    continue
            elif _has_label(labels, "\\Spam") and not self.options.include_spam:
                continue
            internaldate = self._internaldate(message)
            if self._since and internaldate and internaldate.date() < self._since:
                continue
            uids.append(uid)
        return group.validity, uids

    @staticmethod
    def _internaldate(message):
        value = message.internaldate
        return dt.datetime.fromisoformat(value) if value else None

    def _message_state(self, message):
        raw_labels = message.labels
        labels = translate_labels(raw_labels)
        if _has_label(labels, "\\Trash"):
            targets = [self.options.folder_map.get("\\Trash") or "@trash"]
            archived = False
        elif _has_label(labels, "\\Spam"):
            targets = [self.options.folder_map.get("\\Spam") or "@junk"]
            archived = False
        else:
            targets, _starred = gmail_real_targets(labels, self.options)
            archived = not targets and bool(self.options.archive_target)
            if archived:
                targets = [self.options.archive_target]
        flags = []
        if not _has_label(raw_labels, "Unread"):
            flags.append("\\Seen")
        if _has_label(labels, "\\Draft"):
            flags.append("\\Draft")
        if _has_label(labels, "\\Starred") and not any(f.casefold() == "\\flagged" for f in flags):
            flags.append("\\Flagged")
        return labels, tuple(flags), targets, archived

    def fetch_meta(self, scope, uids):
        group = self._groups[scope.name]
        result = {}
        from emailsync.mail.source import MessageMeta

        for uid in uids:
            message = group.messages.get(uid)
            if message is None:
                continue
            labels, flags, targets, archived = self._message_state(message)
            result[uid] = MessageMeta(
                uid=uid,
                key=message.match_key,
                targets=targets,
                flags=flags,
                internaldate=self._internaldate(message),
                size=message.size,
                subject=message.subject,
                extra={"labels": labels},
                archived=archived,
            )
        return result

    def fetch_state(self, scope, uids):
        group = self._groups[scope.name]
        result = {}
        from emailsync.mail.source import SourceState

        for uid in uids:
            message = group.messages.get(uid)
            if message is None:
                continue
            _labels, flags, targets, archived = self._message_state(message)
            result[uid] = SourceState(flags, targets, archived)
        return result

    def fetch_bodies(self, scope, uids):
        group = self._groups[scope.name]
        result = {}
        for uid in uids:
            message = group.messages.get(uid)
            if message is None:
                continue
            chunks = []
            for filename, start, end in message.segments:
                path = Path(filename)
                with self._handles_lock:
                    handle = self._handles.get(path)
                    if handle is None or handle.closed:
                        try:
                            handle = path.open("rb", buffering=_BUFFER_SIZE)
                        except OSError as exc:
                            raise FatalError(
                                f"Takeout file {path.name} changed during the import; run the job again."
                            ) from exc
                        self._handles[path] = handle
                    expected_stat = self._groups_holder.file_stats.get(str(path))
                    try:
                        actual_stat = _stat_identity(os.fstat(handle.fileno()))
                    except OSError as exc:
                        self._handles.pop(path, None)
                        handle.close()
                        raise FatalError(
                            f"Takeout file {path.name} changed during the import; run the job again."
                        ) from exc
                    if actual_stat != expected_stat:
                        self._handles.pop(path, None)
                        handle.close()
                        raise FatalError(
                            f"Takeout file {path.name} changed during the import; run the job again."
                        )
                    handle.seek(start)
                    chunks.append(handle.read(end - start))
            result[uid] = re.sub(rb"\r?\n", b"\r\n", b"".join(chunks))
        return result

    def labels(self):
        index_root = _safe_index_directory(self.work_dir)
        if index_root is None:
            return None
        if self._prepared:
            files = self._files
            indexed = [
                (
                    path,
                    index_root / f"{mbox_fingerprint(path)}.db",
                )
                for path in files
            ]
        else:
            files = self._input_files(prepare=False)
            if files is None:
                return None
            indexed = [
                (
                    path,
                    index_root / f"{mbox_fingerprint(path)}.db",
                )
                for path in files
            ]
        counts = {}
        for _path, index_path in indexed:
            if not index_path.is_file():
                return None
            try:
                records, _leading, _file_stat = self._read_index(index_path, mbox_fingerprint(_path))
                if _file_stat != _stat_identity(_path.stat()):
                    return None
            except (OSError, sqlite3.DatabaseError, ValueError, TypeError, KeyError):
                return None
            for record in records:
                for label in translate_labels(record.labels):
                    counts[label] = counts.get(label, 0) + 1
        return counts

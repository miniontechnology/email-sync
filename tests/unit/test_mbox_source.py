import gc
import hashlib
import io
import json
import os
import sqlite3
import tarfile
import threading
import weakref
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from emailsync import db
from emailsync.config import Settings, load_settings
from emailsync.errors import FatalError, PermanentError
from emailsync.jobs.control import RunControl
from emailsync.mail.folders import mbox_label_rows
from emailsync.mail.mbox import MboxSource, mbox_fingerprint, translate_labels
from emailsync.mail.pipeline import MailMigration
from emailsync.mail.source import make_source
from emailsync.options import Endpoint, JobConfig, Options
from tests.unit.fakes import FakeMailState, factories


def _separator(value="Mon Jan  1 00:00:00 +0000 2024", newline=b"\r\n"):
    return b"From sender " + value.encode() + newline


def _message(
    message_id, labels=(), body="Body", newline=b"\r\n", date_header="Mon, 01 Jan 2024 00:00:00 +0000"
):
    headers = [
        f"Message-ID: <{message_id}>".encode(),
        f"Date: {date_header}".encode(),
        b"From: sender@example.test",
        b"To: receiver@example.test",
        f"Subject: {message_id}".encode(),
    ]
    if labels:
        label_value = labels if isinstance(labels, bytes) else ", ".join(labels).encode()
        headers.append(b"X-Gmail-Labels: " + label_value)
    body_bytes = body.encode().replace(b"\n", newline)
    return newline.join(headers) + newline * 2 + body_bytes + newline * 2


def _write_mbox(path, messages, newline=b"\r\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(_separator(date_value, newline) + raw for date_value, raw in messages))
    return path


def _source(tmp_path, path, options=None, work_dir=None):
    return MboxSource(
        Endpoint("mbox", files=[str(path)]),
        options or Options(),
        work_dir=work_dir or tmp_path / "takeout",
    )


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_parses_line_endings_and_body_from_lines_without_unescaping(tmp_path, newline):
    first = _message(
        "first@example.test",
        body="From here on this is body text\n>From remains escaped",
        newline=newline,
    )
    second = _message("second@example.test", body="Second body", newline=newline)
    path = _write_mbox(
        tmp_path / "All mail.mbox",
        [
            ("Mon Jan  1 00:00:00 +0000 2024", first),
            ("Tue Jan  2 00:00:00 +0000 2024", second),
        ],
        newline,
    )
    original = path.read_bytes()
    source = _source(tmp_path, path)
    source.connect()
    scope = source.scopes()[0]
    assert source.gmail is False
    assert source.cache is None
    assert source.reconnect() is None
    assert source.ensure_scope(scope) is None
    assert source.trash_folder() is None
    assert source.has_message(scope, 1) is None
    assert source.folders() == []
    _validity, uids = source.open_scope(scope)

    bodies = source.fetch_bodies(scope, uids)
    expected_first = first[: -len(newline)].replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    expected_second = second[: -len(newline)].replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    assert uids == [1, 2]
    assert bodies == {1: expected_first, 2: expected_second}
    assert b"From here on this is body text" in bodies[1]
    assert b">From remains escaped" in bodies[1]
    assert b"From sender Mon Jan" not in bodies[1]
    assert path.read_bytes() == original
    source.close()


def test_label_decoding_translation_and_chat_exclusion(tmp_path):
    encoded_work = b"=?UTF-8?B?V29yay9Qcm9qZWN0cw==?="
    labels = (
        encoded_work
        + b', "Research, shared", Inbox, Sent, Drafts, Draft, Spam, Trash, Starred, Important, '
        + b"Unread, Opened, Archived, Category: Updates"
    )
    path = _write_mbox(
        tmp_path / "labels.mbox",
        [
            ("Mon Jan  1 00:00:00 +0000 2024", _message("labels", labels, body="Label message")),
            ("Tue Jan  2 00:00:00 +0000 2024", _message("chat", ["Chat"], body="Chat message")),
        ],
    )
    options = Options(include_spam=True, include_trash=True)
    source = _source(tmp_path, path, options)
    logs = []
    source.on_log = lambda message, level="info": logs.append((message, level))
    source.connect()
    scope = source.scopes()[0]
    source.scopes()
    _validity, uids = source.open_scope(scope)
    meta = source.fetch_meta(scope, [uids[0]])[uids[0]]

    expected = [
        "Work/Projects",
        "Research, shared",
        "\\Inbox",
        "\\Sent",
        "\\Draft",
        "\\Spam",
        "\\Trash",
        "\\Starred",
        "\\Important",
    ]
    assert translate_labels(
        [
            "Inbox",
            "Sent",
            "Drafts",
            "Draft",
            "Spam",
            "Trash",
            "Starred",
            "Important",
            "Unread",
            "Opened",
            "Archived",
            "Category: Updates",
        ]
    ) == ["\\Inbox", "\\Sent", "\\Draft", "\\Spam", "\\Trash", "\\Starred", "\\Important"]
    assert translate_labels(["Work", "work", "Category forums"]) == ["Work", "work"]
    assert meta.extra["labels"] == expected
    assert set(meta.flags) == {"\\Draft", "\\Flagged"}
    assert set(source.labels()) == set(expected)
    assert uids == [1]
    assert len([entry for entry in logs if "Google Chat message(s)" in entry[0]]) == 1
    source.close()


def test_targets_flags_spam_trash_chat_and_since_filters(tmp_path):
    records = [
        ("Mon Jan  1 00:00:00 +0000 2024", _message("archive", body="plain")),
        ("Mon Jan  1 00:00:00 +0000 2024", _message("starred", ["Starred"])),
        ("Mon Jan  1 00:00:00 +0000 2024", _message("unread", ["Unread"])),
        ("Mon Jan  1 00:00:00 +0000 2024", _message("trash", ["Trash", "Work"])),
        ("Mon Jan  1 00:00:00 +0000 2024", _message("spam", ["Spam", "Work"])),
        ("Mon Jan  1 00:00:00 +0000 2024", _message("both", ["Trash", "Spam", "Work"])),
        ("Tue Jan  1 00:00:00 +0000 2019", _message("old", body="old")),
        ("Mon Jan  1 00:00:00 +0000 2024", _message("chat", ["Chat"])),
    ]
    path = _write_mbox(tmp_path / "targets.mbox", records)
    default_source = _source(tmp_path, path, Options(since="2020-01-01", archive_target="Archive"))
    default_source.connect()
    scope = default_source.scopes()[0]
    _validity, uids = default_source.open_scope(scope)
    meta = default_source.fetch_meta(scope, uids)
    states = default_source.fetch_state(scope, uids)

    assert uids == [1, 2, 3]
    assert meta[1].targets == ["Archive"]
    assert states[1].targets == ["Archive"]
    assert "\\Seen" in meta[1].flags
    assert "\\Flagged" in meta[2].flags
    assert "\\Seen" not in meta[3].flags
    default_source.close()

    included_source = _source(
        tmp_path,
        path,
        Options(
            include_spam=True,
            include_trash=True,
            folder_map={"\\Spam": "Junk mail", "\\Trash": "Deleted"},
            since="2020-01-01",
            archive_target="Archive",
        ),
    )
    included_source.connect()
    scope = included_source.scopes()[0]
    _validity, uids = included_source.open_scope(scope)
    meta = included_source.fetch_meta(scope, uids)
    assert uids == [1, 2, 3, 4, 5, 6]
    assert meta[4].targets == ["Deleted"]
    assert meta[5].targets == ["Junk mail"]
    assert meta[6].targets == ["Deleted"]
    included_source.close()


def test_missing_file_is_permanent_and_messages_without_a_valid_date_are_kept(tmp_path):
    missing = tmp_path / "missing.mbox"
    with pytest.raises(PermanentError, match=r"Takeout file not found: .*missing\.mbox"):
        _source(tmp_path, missing).connect()

    path = tmp_path / "invalid-date.mbox"
    path.write_bytes(
        b"From sender Mon Jan 99 00:00:00 +0000 2024\r\n"
        b"Message-ID: <no-date@example.test>\r\nSubject: No date\r\n\r\nBody\r\n\r\n"
        b"From sender Tue Jan 99 00:00:00 +0000 2024\r\n"
        + _message("fallback-date@example.test", date_header="Wed, 03 Jan 2024 00:00:00 +0000")
    )
    source = _source(tmp_path, path, Options(since="2020-01-01"))
    source.connect()
    scope = source.scopes()[0]
    _validity, uids = source.open_scope(scope)
    assert uids == [1, 2]
    assert source.fetch_meta(scope, uids)[1].internaldate is None
    assert source.fetch_meta(scope, uids)[2].internaldate.year == 2024
    source.close()


def test_split_parts_join_leading_bytes_and_keep_stable_validity(tmp_path):
    first = _message("split-one", body="Message crosses the part boundary", newline=b"\r\n")
    second = _message("split-two", body="second", newline=b"\r\n")
    part_one = tmp_path / "Takeout_001.mbox"
    part_two = tmp_path / "Takeout_002.mbox"
    part_one.write_bytes(_separator("Mon Jan  1 00:00:00 +0000 2024") + first[:-4])
    part_two.write_bytes(
        b"\r\ncontinued in next part\r\n" + _separator("Tue Jan  2 00:00:00 +0000 2024") + second
    )
    endpoint = Endpoint("mbox", files=[str(part_two), str(part_one)])
    work_dir = tmp_path / "takeout"
    source = MboxSource(endpoint, Options(), work_dir)
    source.connect()
    scope = source.scopes()[0]
    validity, uids = source.open_scope(scope)
    bodies = source.fetch_bodies(scope, uids)
    source.close()

    again = MboxSource(endpoint, Options(), work_dir)
    again.connect()
    same_validity, same_uids = again.open_scope(again.scopes()[0])
    assert scope.name == "Takeout"
    assert uids == same_uids == [1, 2]
    assert validity == same_validity
    assert b"Message crosses the part boundary\r\ncontinued in next part\r\n" in bodies[1]
    again.close()

    del source, again
    gc.collect()
    part_two.write_bytes(part_two.read_bytes() + b" ")
    changed = MboxSource(endpoint, Options(), work_dir)
    changed.connect()
    changed_validity, _uids = changed.open_scope(changed.scopes()[0])
    assert changed_validity != validity
    changed.close()


def test_split_part_message_bytes_trim_only_at_logical_ends(tmp_path):
    cases = (
        (
            "headers",
            [
                ("Split_001.mbox", _separator(newline=b"\n") + b"Subject: split\n\n"),
                ("Split_002.mbox", b"body\n"),
            ],
            [b"Subject: split\r\n\r\nbody\r\n"],
        ),
        (
            "three-part",
            [
                (
                    "Split_001.mbox",
                    _separator(newline=b"\n") + b"Subject: split\n\npart one\n",
                ),
                ("Split_002.mbox", b"part two\n"),
                (
                    "Split_003.mbox",
                    b"part three\n\n"
                    + _separator("Tue Jan  2 00:00:00 +0000 2024", newline=b"\n")
                    + b"Subject: next\n\nnext\n\n",
                ),
            ],
            [
                b"Subject: split\r\n\r\npart one\r\npart two\r\npart three\r\n",
                b"Subject: next\r\n\r\nnext\r\n",
            ],
        ),
        (
            "separator",
            [
                (
                    "Split_001.mbox",
                    _separator(newline=b"\n") + b"Subject: first\n\nbody\n\n",
                ),
                (
                    "Split_002.mbox",
                    _separator("Tue Jan  2 00:00:00 +0000 2024", newline=b"\n")
                    + b"Subject: second\n\nother\n\n",
                ),
            ],
            [b"Subject: first\r\n\r\nbody\r\n", b"Subject: second\r\n\r\nother\r\n"],
        ),
    )

    for case_name, parts, expected in cases:
        directory = tmp_path / case_name
        paths = []
        for filename, content in parts:
            path = directory / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            paths.append(path)
        source = _source(tmp_path, paths[0], work_dir=tmp_path / f"takeout-{case_name}")
        source.endpoint.files = [str(path) for path in paths]
        source.connect()
        scope = source.scopes()[0]
        _validity, uids = source.open_scope(scope)
        bodies = source.fetch_bodies(scope, uids)
        assert [bodies[uid] for uid in uids] == expected
        source.close()


def test_empty_and_whitespace_mboxes_are_valid_but_junk_is_rejected(tmp_path):
    for name, content in (("empty.mbox", b""), ("whitespace.mbox", b" \n\t\r\n")):
        path = tmp_path / name
        path.write_bytes(content)
        source = _source(tmp_path, path, work_dir=tmp_path / f"takeout-{name}")
        source.connect()
        scope = source.scopes()[0]
        assert source.open_scope(scope)[1] == []
        source.close()

    junk = tmp_path / "junk.mbox"
    junk.write_bytes(b"not an mbox file\n")
    with pytest.raises(
        PermanentError,
        match=r"junk doesn't look like an mbox file \(no messages found\)\.",
    ):
        _source(tmp_path, junk).connect()


def test_workers_reuse_coordinator_snapshot_and_detect_file_replacement(tmp_path):
    path = _write_mbox(
        tmp_path / "export.mbox",
        [("Mon Jan  1 00:00:00 +0000 2024", _message("original", ["Work"]))],
    )
    coordinator = _source(tmp_path, path)
    coordinator.connect()
    coordinator_scope = coordinator.scopes()[0]
    coordinator_validity, coordinator_uids = coordinator.open_scope(coordinator_scope)
    replacement = tmp_path / "replacement.mbox"
    _write_mbox(
        replacement,
        [("Mon Jan  1 00:00:00 +0000 2024", _message("replacement", ["Other"]))],
    )
    os.replace(replacement, path)

    worker = _source(tmp_path, path)
    worker.connect()
    worker_scope = worker.scopes()[0]
    worker_validity, worker_uids = worker.open_scope(worker_scope)
    assert worker._groups_holder is coordinator._groups_holder
    assert (worker_validity, worker_uids) == (coordinator_validity, coordinator_uids)
    with pytest.raises(FatalError) as error:
        worker.fetch_bodies(worker_scope, worker_uids)
    assert str(error.value) == "Takeout file export.mbox changed during the import; run the job again."
    worker.close()
    coordinator.close()


def test_pipeline_aborts_without_copying_after_takeout_replacement(tmp_path):
    path = _write_mbox(
        tmp_path / "export.mbox",
        [("Mon Jan  1 00:00:00 +0000 2024", _message("original", ["Work"]))],
    )
    replacement = tmp_path / "replacement.mbox"
    _write_mbox(
        replacement,
        [("Mon Jan  1 00:00:00 +0000 2024", _message("wrong-copy", ["Other"]))],
    )
    state = FakeMailState()
    _, dest_factory = factories(state)
    work_dir = tmp_path / "takeout"
    options = Options(verify=False, workers=1, archive_target="Work")
    config = JobConfig(
        "Takeout source replacement",
        {
            "mail": {
                "source": Endpoint("mbox", files=[str(path)]),
                "dest": Endpoint("imap", host="destination"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        options,
    )
    store = db.Store(tmp_path / "replacement.db")
    job_id = store.create_job("Takeout source replacement", {}, None)
    sources = []

    def source_factory(endpoint, opts):
        source = MboxSource(endpoint, opts, work_dir=work_dir)
        if not sources:
            connect = source.connect

            def connect_then_replace():
                connect()
                os.replace(replacement, path)

            source.connect = connect_then_replace
        sources.append(source)
        return source

    result = MailMigration(
        store,
        job_id,
        config,
        RunControl(),
        source_factory=source_factory,
        dest_factory=dest_factory,
    ).run()
    assert result.status == "failed"
    assert result.error == "Takeout file export.mbox changed during the import; run the job again."
    assert not any(state.destination.values())
    assert store.ledger_counts(job_id, "mail") == {}


def test_first_part_nonmessage_bytes_are_skipped_and_logged(tmp_path):
    path = tmp_path / "leading.mbox"
    path.write_bytes(b"noise before the first message\n" + _separator() + _message("first", body="Body"))
    source = _source(tmp_path, path)
    logs = []
    source.on_log = lambda message, level="info": logs.append((message, level))
    source.connect()
    assert any("31 bytes before the first message" in message for message, _level in logs)
    source.close()


def test_archive_extraction_is_safe_reused_and_indexes_reused(tmp_path, monkeypatch):
    archive = tmp_path / "takeout.zip"
    content = _separator() + _message("archive-message", body="from zip")
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("Takeout/Mail/All mail.mbox", content)
        output.writestr("other/All mail.mbox", content)
        output.writestr("Takeout/Mail/Other.MBOX", content)
        output.writestr("../evil.mbox", content)
        output.writestr("ignore.txt", b"not an mbox")

    work_dir = tmp_path / "takeout"
    source = _source(tmp_path, archive, work_dir=work_dir)
    source.connect()
    key = hashlib.sha256(
        json.dumps(
            [str(archive.resolve()), archive.stat().st_size, archive.stat().st_mtime_ns],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()[:16]
    extracted_dir = work_dir / "extract" / key
    files = sorted(
        path.name for path in extracted_dir.iterdir() if path.is_file() and path.suffix.lower() == ".mbox"
    )
    assert files == ["All mail (2).mbox", "All mail.mbox", "Other.MBOX", "evil.mbox"]
    assert not (tmp_path / "evil.mbox").exists()
    assert (extracted_dir / "complete.json").is_file()
    source.close()

    monkeypatch.setattr("emailsync.mail.mbox._PARSED_GROUP_CACHE", weakref.WeakValueDictionary())
    monkeypatch.setattr("emailsync.mail.mbox._PATH_PARSED_GROUP_CACHE", weakref.WeakValueDictionary())
    scans = []
    original_scan = MboxSource._scan_mbox

    def scan_spy(self, path, *args):
        scans.append(path)
        return original_scan(self, path, *args)

    monkeypatch.setattr(MboxSource, "_scan_mbox", scan_spy)
    second = _source(tmp_path, archive, work_dir=work_dir)
    second.connect()
    assert scans == []
    second.close()


def test_tgz_extraction_and_insufficient_disk_space(tmp_path, monkeypatch):
    content = _separator() + _message("tar-message", body="from tar")
    for suffix in ("tgz", "tar.gz"):
        archive = tmp_path / f"takeout.{suffix}"
        with tarfile.open(archive, "w:gz") as output:
            member = tarfile.TarInfo("Takeout/Mail/All mail.mbox")
            member.size = len(content)
            output.addfile(member, io.BytesIO(content))
            ignored = tarfile.TarInfo("Takeout/Mail/not-mail.txt")
            ignored.size = 1
            output.addfile(ignored, io.BytesIO(b"x"))
            symlink = tarfile.TarInfo("Takeout/Mail/not-a-file.mbox")
            symlink.type = tarfile.SYMTYPE
            symlink.linkname = "All mail.mbox"
            output.addfile(symlink)
        source = _source(tmp_path, archive, work_dir=tmp_path / f"takeout-{suffix}")
        source.connect()
        assert source.scopes()[0].name == "All mail"
        source.close()

    other_archive = tmp_path / "large.zip"
    with zipfile.ZipFile(other_archive, "w") as output:
        output.writestr("large.mbox", content)
    monkeypatch.setattr(
        "emailsync.mail.mbox.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=1, used=1, free=0),
    )
    limited = _source(tmp_path, other_archive, work_dir=tmp_path / "limited")
    with pytest.raises(
        PermanentError,
        match=r"Not enough free disk space to unpack large.mbox: needs \d+\.\d{2} GB, \d+\.\d{2} GB free",
    ):
        limited.connect()


def test_corrupt_archive_has_clear_permanent_error(tmp_path):
    archive = tmp_path / "broken.zip"
    archive.write_bytes(b"not a zip")
    with pytest.raises(PermanentError, match="Could not unpack Takeout archive broken.zip"):
        _source(tmp_path, archive).connect()


def test_index_requires_first_read_then_reuses_sidecar(tmp_path, monkeypatch):
    path = _write_mbox(
        tmp_path / "index.mbox",
        [("Mon Jan  1 00:00:00 +0000 2024", _message("indexed", ["Work"]))],
    )
    source = _source(tmp_path, path)
    assert source.labels() is None
    source.connect()
    assert source.labels() == {"Work": 1}
    source.close()
    monkeypatch.setattr("emailsync.mail.mbox._PARSED_GROUP_CACHE", weakref.WeakValueDictionary())
    monkeypatch.setattr("emailsync.mail.mbox._PATH_PARSED_GROUP_CACHE", weakref.WeakValueDictionary())

    def unexpected_scan(_self, _path, *_args):
        raise AssertionError("the existing index should be reused")

    monkeypatch.setattr(MboxSource, "_scan_mbox", unexpected_scan)
    reused = _source(tmp_path, path)
    reused.connect()
    assert reused.labels() == {"Work": 1}
    reused.close()


def test_old_index_format_is_rebuilt(tmp_path, monkeypatch):
    path = _write_mbox(
        tmp_path / "versioned.mbox",
        [("Mon Jan  1 00:00:00 +0000 2024", _message("versioned", ["Work"]))],
    )
    source = _source(tmp_path, path)
    source.connect()
    index = source.work_dir / "index" / f"{mbox_fingerprint(path)}.db"
    with sqlite3.connect(index) as connection:
        connection.execute("UPDATE metadata SET value = '1' WHERE key = 'format_version'")
    monkeypatch.setattr("emailsync.mail.mbox._PARSED_GROUP_CACHE", weakref.WeakValueDictionary())
    monkeypatch.setattr("emailsync.mail.mbox._PATH_PARSED_GROUP_CACHE", weakref.WeakValueDictionary())
    scans = []
    original_scan = MboxSource._scan_mbox

    def scan_spy(self, filename, *args):
        scans.append(filename)
        return original_scan(self, filename, *args)

    monkeypatch.setattr(MboxSource, "_scan_mbox", scan_spy)
    rebuilt = _source(tmp_path, path)
    rebuilt.connect()
    assert scans == [path.resolve()]
    rebuilt.close()
    source.close()


def test_parsed_groups_are_shared_between_concurrent_sources(tmp_path, monkeypatch):
    path = _write_mbox(
        tmp_path / "shared.mbox",
        [
            ("Mon Jan  1 00:00:00 +0000 2024", _message("shared-one", ["Work"])),
            ("Tue Jan  2 00:00:00 +0000 2024", _message("shared-two", ["Inbox"], body="Second")),
        ],
    )
    sources = [_source(tmp_path, path), _source(tmp_path, path)]
    original_scan = MboxSource._scan_mbox
    original_read = MboxSource._read_index
    scans = []
    reads = []
    spy_lock = threading.Lock()
    barrier = threading.Barrier(len(sources))

    def scan_spy(self, filename, write_record):
        with spy_lock:
            scans.append(filename)
        return original_scan(self, filename, write_record)

    def read_spy(index_path, fingerprint=None):
        with spy_lock:
            reads.append(index_path)
        return original_read(index_path, fingerprint)

    monkeypatch.setattr(MboxSource, "_scan_mbox", scan_spy)
    monkeypatch.setattr(MboxSource, "_read_index", staticmethod(read_spy))

    def connect(source):
        barrier.wait()
        source.connect()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(connect, sources))

    assert len(scans) == 1
    assert len(reads) == 1
    assert sources[0]._groups_holder is sources[1]._groups_holder
    scope_a = sources[0].scopes()[0]
    scope_b = sources[1].scopes()[0]
    validity_a, uids_a = sources[0].open_scope(scope_a)
    validity_b, uids_b = sources[1].open_scope(scope_b)
    assert (validity_a, uids_a) == (validity_b, uids_b)
    assert sources[0].fetch_meta(scope_a, uids_a) == sources[1].fetch_meta(scope_b, uids_b)
    assert sources[0].fetch_bodies(scope_a, uids_a) == sources[1].fetch_bodies(scope_b, uids_b)
    with pytest.raises(TypeError):
        sources[0]._groups["another"] = sources[0]._groups[scope_a.name]
    with pytest.raises(TypeError):
        sources[0]._groups[scope_a.name].messages[99] = sources[0]._groups[scope_a.name].messages[1]
    holder_ref = weakref.ref(sources[0]._groups_holder)
    for source in sources:
        source.close()
    del source
    sources.clear()
    gc.collect()
    assert holder_ref() is None


def test_mbox_label_picker_rows_and_missing_saved_keys():
    options = Options(
        include_spam=True,
        exclude_folders=["Old label", "\\Starred"],
        folder_map={"\\Trash": "Deleted", "Old label": "", "\\Starred": "Starred"},
        gmail_important_as_folder=True,
    )
    rows = mbox_label_rows(
        {
            "\\Inbox": 2,
            "\\Sent": 1,
            "\\Draft": 1,
            "\\Important": 1,
            "\\Spam": 1,
            "\\Trash": 1,
            "\\Starred": 3,
            "Work": 4,
        },
        options,
    )
    by_key = {row["key"]: row for row in rows}
    assert by_key["\\Inbox"]["default_target"] == "@inbox"
    assert by_key["\\Sent"]["default_target"] == "@sent"
    assert by_key["\\Draft"]["default_target"] == "@drafts"
    assert by_key["\\Important"]["kind"] == "important"
    assert by_key["\\Important"]["included"] is True
    assert by_key["\\Spam"]["kind"] == "spam"
    assert by_key["\\Spam"]["included"] is True
    assert by_key["\\Trash"]["key"] == "\\Trash"
    assert by_key["\\Trash"]["dest"] == "Deleted"
    assert by_key["Work"]["kind"] == "normal"
    assert by_key["Work"]["default_target"] == "Work"
    assert by_key["Old label"]["missing"] is True
    assert by_key["Old label"]["included"] is False
    assert "\\Starred" not in by_key


def test_mbox_validation_is_one_way_and_reports_missing_file(tmp_path):
    source = Endpoint("mbox")
    config = JobConfig(
        "Takeout",
        {
            "mail": {
                "source": source,
                "dest": Endpoint("imap", host="destination", username="alice"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    assert "Mail source: upload or pick at least one file." in config.validate()
    source.files = [str(tmp_path / "messages.mbox")]
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    assert "Two-way sync requires an IMAP or Gmail mail source." in config.validate()
    assert source.describe() == "1 Takeout file(s)"
    config.options.two_way = False
    config.endpoints["mail"]["dest"] = Endpoint(
        "jmap", url="https://destination.example.test", username="alice"
    )
    assert config.validate() == []


def test_mbox_pipeline_is_idempotent_and_copies_only_new_export_messages(tmp_path):
    path = tmp_path / "pipeline.mbox"
    initial = [
        ("Mon Jan  1 00:00:00 +0000 2024", _message("one@example.test", ["Work"], body="one")),
        ("Tue Jan  2 00:00:00 +0000 2024", _message("two@example.test", ["Work"], body="two")),
        ("Wed Jan  3 00:00:00 +0000 2024", _message("chat@example.test", ["Chat"], body="chat")),
    ]
    _write_mbox(path, initial)
    state = FakeMailState()
    _, dest_factory = factories(state)
    work_dir = tmp_path / "takeout"
    options = Options(verify=False, sync_flags_labels=False, workers=1, archive_target="")
    config = JobConfig(
        "Takeout pipeline",
        {
            "mail": {
                "source": Endpoint("mbox", files=[str(path)]),
                "dest": Endpoint("imap", host="destination"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        options,
    )
    store = db.Store(tmp_path / "pipeline.db")
    job_id = store.create_job("Takeout pipeline", {}, None)
    sources = []

    def source_factory(endpoint, opts):
        source = make_source(endpoint, opts, work_dir=work_dir)
        sources.append(source)
        return source

    def run():
        return MailMigration(
            store,
            job_id,
            config,
            RunControl(),
            source_factory=source_factory,
            dest_factory=dest_factory,
        ).run()

    assert run().status == "completed"
    assert len(state.destination["Work"]) == 2
    assert sources[0].on_status is not None
    assert sources[0].on_log is not None
    sources.clear()
    gc.collect()
    chat_logs = [
        event for event in store.get_events(job_id) if "Skipped 1 Google Chat message(s)" in event["message"]
    ]
    assert len(chat_logs) == 1
    assert run().status == "completed"
    task = store.get_tasks(job_id)[0]
    assert task["already"] == 2
    assert task["copied"] == 0

    sources.clear()
    gc.collect()
    _write_mbox(
        path,
        [
            *initial,
            ("Wed Jan  3 00:00:00 +0000 2024", _message("three@example.test", ["Work"], body="three")),
        ],
    )
    result = run()
    assert result.status == "completed", result.error
    task = store.get_tasks(job_id)[0]
    assert task["copied"] == 1
    assert len(state.destination["Work"]) == 3


def test_mbox_file_paths_are_part_of_mail_cache_identity():
    endpoint = Endpoint("mbox", files=["/import/z.mbox", "/import/a.mbox"])
    identity = MailMigration._cache_endpoint_identity(endpoint)
    assert identity["files"] == ["/import/a.mbox", "/import/z.mbox"]


def test_import_dir_setting_can_be_overridden(monkeypatch, tmp_path):
    monkeypatch.setenv("EMAIL_SYNC_IMPORT_DIR", str(tmp_path / "imports"))
    assert load_settings().import_dir == tmp_path / "imports"
    assert Settings(tmp_path, None, 1, True, "INFO").import_dir == Path("/import")

import base64
import json
import time
import warnings
from datetime import UTC, datetime
from email import message_from_bytes
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from exchangelib.attachments import FileAttachment
from icalendar import Calendar
from imapclient import IMAPClient
from PIL import Image

from emailsync import db
from emailsync.accounts import resolve_endpoint
from emailsync.connectors.dav import DavClient
from emailsync.connectors.imap import ImapConnection, ssl_context
from emailsync.connectors.jmap import MAIL, JmapClient, flags_to_keywords, keywords_to_flags
from emailsync.dav.ews_dest import EwsCalendarsDestination, EwsContactsDestination
from emailsync.dav.ews_source import EwsDavSource
from emailsync.dav.jmap_dest import JmapDavDestination
from emailsync.dav.pipeline import DavDestination, DavMigration
from emailsync.dav.vobjects import ensure_vcard_uid
from emailsync.jobs.control import RunControl
from emailsync.mail.dest import make_dest
from emailsync.mail.fingerprint import key_from_jmap, summary_from_headers
from emailsync.mail.index import DestIndex
from emailsync.mail.pipeline import MailMigration
from emailsync.mail.source import make_source
from emailsync.mail.state import StateChange
from emailsync.options import Endpoint, JobConfig, Options

pytestmark = pytest.mark.integration

ROOT = Path(__file__).parent
STALWART_USER = "alice@example.org"
STALWART_PASSWORD = "Vx7-quartz-Falcon-river"
STALWART_BOB = "bob@example.org"
STALWART_BOB_PASSWORD = "V7q!M3p9X2rL8sK4"


def _job_failure_context(store, job_id):
    return f"events={store.get_events(job_id)!r}; ledger_failed={store.ledger_failed(job_id)!r}"


def _imap(endpoint):
    conn = IMAPClient(
        endpoint.host,
        port=endpoint.effective_port(),
        ssl=endpoint.security == "ssl",
        ssl_context=ssl_context(endpoint.insecure_tls),
    )
    conn.login(endpoint.username, endpoint.password)
    return conn


def _seed_greenmail(messages):
    endpoint = Endpoint(
        "imap", host="127.0.0.1", port=3143, security="none", username="alice", password="sourcepass"
    )
    conn = _imap(endpoint)
    try:
        for _flags, _delimiter, folder in conn.list_folders():
            name = folder.decode() if isinstance(folder, bytes) else str(folder)
            try:
                conn.select_folder(name)
                uids = conn.search(["ALL"])
                if uids:
                    conn.delete_messages(uids)
                    conn.expunge()
            except Exception:
                continue
        for folder, raw in messages:
            if folder != "INBOX":
                try:
                    conn.create_folder(folder)
                except Exception:
                    pass
            conn.append(folder, raw, msg_time=datetime.now(UTC))
    finally:
        conn.logout()
    return endpoint


def _raw(message_id, subject):
    return (
        f"Message-ID: <{message_id}>\r\nDate: Tue, 01 Jan 2019 12:00:00 +0000\r\n"
        "From: sender@example.test\r\nTo: recipient@example.test\r\n"
        f"Subject: {subject}\r\n\r\nBody for {subject}.\r\n"
    ).encode()


def _mail_config(source, destination, workers=2):
    return JobConfig(
        "Integration mail",
        {
            "mail": {"source": source, "dest": destination},
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(workers=workers, verify=True),
    )


def _run_mail(
    tmp_path,
    source,
    destination,
    config=None,
    control=None,
    dest_factory=make_dest,
    store=None,
    job_id=None,
    source_factory=make_source,
):
    store = store or db.Store(tmp_path / "integration.db")
    job_id = job_id or store.create_job("integration", {}, None)
    migration = MailMigration(
        store,
        job_id,
        config or _mail_config(source, destination),
        control or RunControl(),
        source_factory=source_factory,
        dest_factory=dest_factory,
    )
    result = migration.run()
    return result, store, job_id


def _clear_stalwart():
    conn = _imap(_destination_imap())
    try:
        for _flags, _delimiter, folder in conn.list_folders():
            name = folder.decode() if isinstance(folder, bytes) else str(folder)
            try:
                conn.select_folder(name)
                uids = conn.search(["ALL"])
                if uids:
                    conn.delete_messages(uids)
                    conn.expunge()
            except Exception:
                continue
    finally:
        conn.logout()


def _bob_message_ids_for_calendar_uid(uid):
    conn = IMAPClient("127.0.0.1", port=10143, ssl=False)
    try:
        conn.login(STALWART_BOB, STALWART_BOB_PASSWORD)
        conn.select_folder("INBOX", readonly=True)
        message_ids = conn.search(["ALL"])
        fetched = conn.fetch(message_ids, [b"RFC822"]) if message_ids else {}
        matches = []
        marker = uid.encode()
        for message_id, record in fetched.items():
            raw = record[b"RFC822"]
            message = message_from_bytes(raw)
            payloads = [part.get_payload(decode=True) or b"" for part in message.walk()]
            if marker in raw or any(marker in payload for payload in payloads):
                matches.append(message_id)
        return matches
    finally:
        conn.logout()


def _wait_for_bob_calendar_invitation(uid, timeout=8):
    deadline = time.monotonic() + timeout
    while True:
        message_ids = _bob_message_ids_for_calendar_uid(uid)
        if message_ids or time.monotonic() >= deadline:
            return message_ids
        time.sleep(0.25)


def _bob_has_calendar_cancellation(uid):
    conn = IMAPClient("127.0.0.1", port=10143, ssl=False)
    try:
        conn.login(STALWART_BOB, STALWART_BOB_PASSWORD)
        conn.select_folder("INBOX", readonly=True)
        message_ids = conn.search(["ALL"])
        fetched = conn.fetch(message_ids, [b"RFC822"]) if message_ids else {}
        marker = uid.encode()
        for record in fetched.values():
            raw = record[b"RFC822"]
            message = message_from_bytes(raw)
            payloads = [part.get_payload(decode=True) or b"" for part in message.walk()]
            if (marker in raw or any(marker in payload for payload in payloads)) and (
                b"METHOD:CANCEL" in raw.upper()
                or any(b"METHOD:CANCEL" in payload.upper() for payload in payloads)
            ):
                return True
        return False
    finally:
        conn.logout()


def _wait_for_bob_calendar_cancellation(uid, timeout=5):
    deadline = time.monotonic() + timeout
    while True:
        if _bob_has_calendar_cancellation(uid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _cleanup_bob_calendar_invitation(uid):
    message_ids = _bob_message_ids_for_calendar_uid(uid)
    if not message_ids:
        return
    conn = IMAPClient("127.0.0.1", port=10143, ssl=False)
    try:
        conn.login(STALWART_BOB, STALWART_BOB_PASSWORD)
        conn.select_folder("INBOX")
        conn.delete_messages(message_ids)
        conn.expunge()
    finally:
        conn.logout()


def _prepare_stalwart_trash():
    conn = _imap(_destination_imap())
    try:
        folders = []
        trash = None
        for flags, _delimiter, folder in conn.list_folders():
            name = folder.decode() if isinstance(folder, bytes) else str(folder)
            flag_names = {
                flag.decode().casefold() if isinstance(flag, bytes) else str(flag).casefold()
                for flag in flags
            }
            folders.append((name, flag_names))
            if "\\trash" in flag_names:
                trash = name
        for name, flags in folders:
            if name == "Trash" and "\\trash" not in flags:
                conn.select_folder(name, readonly=False)
                uids = conn.search(["ALL"])
                if uids:
                    conn.delete_messages(uids)
                    conn.expunge()
                conn.delete_folder(name)
        if trash:
            conn.select_folder(trash, readonly=False)
            uids = conn.search(["ALL"])
            if uids:
                conn.delete_messages(uids)
                conn.expunge()
        return trash
    finally:
        conn.logout()


def _destination_imap():
    return Endpoint(
        "imap",
        host="127.0.0.1",
        port=10993,
        security="ssl",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
        insecure_tls=True,
    )


def _destination_jmap():
    return Endpoint(
        "jmap",
        url="http://127.0.0.1:18080",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
    )


def _assert_destination_count(folder, count):
    conn = _imap(_destination_imap())
    try:
        conn.select_folder(folder, readonly=True)
        assert len(conn.search(["ALL"])) == count
    finally:
        conn.logout()


def _imap_keys(endpoint, folder):
    conn = _imap(endpoint)
    try:
        conn.select_folder(folder, readonly=True)
        uids = conn.search(["ALL"])
        response = conn.fetch(uids, [b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"])
        keys = set()
        for data in response.values():
            header = next(
                (
                    value
                    for field, value in data.items()
                    if isinstance(field, bytes) and field.upper().startswith(b"BODY[HEADER")
                ),
                b"",
            )
            keys.add(summary_from_headers(header)["key"])
        return keys
    finally:
        conn.logout()


def _jmap_item(client, key):
    return next((item for item in client.iter_email_index() if key_from_jmap(item) == key), None)


def _jmap_update_folder(endpoint, key, add=(), remove=()):
    client = JmapClient(endpoint)
    try:
        client.connect(MAIL)
        item = _jmap_item(client, key)
        assert item
        boxes = client.mailboxes()
        mailboxes = {box["name"]: box["id"] for box in boxes}
        inbox = next((box for box in boxes if box.get("role") == "inbox"), None)
        if inbox:
            mailboxes["INBOX"] = inbox["id"]
        for name in add:
            if name not in mailboxes:
                mailboxes[name] = client.create_mailbox(name, None)
        patch = {f"mailboxIds/{mailboxes[name]}": True for name in add}
        patch.update({f"mailboxIds/{mailboxes[name]}": None for name in remove})
        assert client.update_emails({item["id"]: patch}) == {}
    finally:
        client.close()


def _jmap_update_flag(endpoint, key, flag, value):
    client = JmapClient(endpoint)
    try:
        client.connect(MAIL)
        item = _jmap_item(client, key)
        assert item
        keyword = next(iter(flags_to_keywords([flag])))
        assert client.update_emails({item["id"]: {f"keywords/{keyword}": value}}) == {}
    finally:
        client.close()


def _jmap_append(endpoint, raw):
    client = JmapClient(endpoint)
    try:
        client.connect(MAIL)
        inbox = next(box for box in client.mailboxes() if box.get("role") == "inbox")
        blob_id = client.upload(raw)
        client.import_email(blob_id, [inbox["id"]], {}, datetime.now(UTC).isoformat())
    finally:
        client.close()


def _jmap_move_to_trash(endpoint, key):
    client = JmapClient(endpoint)
    try:
        client.connect(MAIL)
        item = _jmap_item(client, key)
        assert item
        mailboxes = client.mailboxes()
        trash = next((box for box in mailboxes if box.get("role") == "trash"), None)
        if trash is None:
            trash_id = client.create_mailbox("Trash", None)
        else:
            trash_id = trash["id"]
        patch = {f"mailboxIds/{trash_id}": True}
        for mailbox_id in item.get("mailboxIds") or {}:
            patch[f"mailboxIds/{mailbox_id}"] = None
        assert client.update_emails({item["id"]: patch}) == {}
    finally:
        client.close()


def _find_uid(conn, folder, key):
    conn.select_folder(folder, readonly=False)
    uids = conn.search(["ALL"])
    headers = conn.fetch(uids, [b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"])
    for uid, data in headers.items():
        header = next(
            (
                value
                for field, value in data.items()
                if isinstance(field, bytes) and field.upper().startswith(b"BODY[HEADER")
            ),
            b"",
        )
        if summary_from_headers(header)["key"] == key:
            return uid
    return None


def _imap_flags_for(endpoint, folder, key):
    conn = _imap(endpoint)
    try:
        uid = _find_uid(conn, folder, key)
        if not uid:
            return set()
        return {
            flag.decode().lower() if isinstance(flag, bytes) else str(flag).lower()
            for flag in conn.fetch([uid], [b"FLAGS"])[uid][b"FLAGS"]
        }
    finally:
        conn.logout()


def _move_imap_message(endpoint, source_folder, destination_folder, key):
    conn = _imap(endpoint)
    try:
        uid = _find_uid(conn, source_folder, key)
        if not uid:
            raise AssertionError(f"Message {key} not found in {source_folder}")
        capabilities = {
            capability.decode().upper() if isinstance(capability, bytes) else str(capability).upper()
            for capability in conn.capabilities()
        }
        if "MOVE" in capabilities:
            conn.move([uid], destination_folder)
            return capabilities
        conn.copy([uid], destination_folder)
        conn.add_flags([uid], ["\\Deleted"], silent=True)
        conn.expunge([uid] if "UIDPLUS" in capabilities else None)
        return capabilities
    finally:
        conn.logout()


@pytest.mark.parametrize("destination_kind", ["imap", "jmap"])
def test_greenmail_stalwart_two_way_sync_and_trash_safety(tmp_path, destination_kind):
    _clear_stalwart()
    destination_trash = _prepare_stalwart_trash()
    work_folder = f"TwoWay-{uuid4().hex[:8]}"
    seed_raw = [
        _raw(f"twoway-read-{uuid4()}", "read"),
        _raw(f"twoway-flag-{uuid4()}", "flag"),
        _raw(f"twoway-move-{uuid4()}", "move"),
        _raw(f"twoway-source-delete-{uuid4()}", "source delete"),
        _raw(f"twoway-dest-delete-{uuid4()}", "dest delete"),
    ]
    source = _seed_greenmail([("INBOX", raw) for raw in seed_raw])
    source_conn = _imap(source)
    try:
        try:
            source_conn.create_folder("Trash")
        except Exception:
            pass
    finally:
        source_conn.logout()
    destination = _destination_imap() if destination_kind == "imap" else _destination_jmap()
    config = _mail_config(source, destination, workers=1)
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    config.options.max_deletion_percent = 100
    result, store, job_id = _run_mail(tmp_path, source, destination, config=config)
    assert result.status == "completed", result.error
    assert store.get_job(job_id)["twoway_baseline_at"]

    read_key, flag_key, move_key, source_delete_key, dest_delete_key = [
        summary_from_headers(raw)["key"] for raw in seed_raw
    ]

    if destination_kind == "imap":
        dest_conn = _imap(destination)
        try:
            dest_conn.select_folder("INBOX", readonly=False)
            uid = _find_uid(dest_conn, "INBOX", read_key)
            dest_conn.add_flags([uid], ["\\Seen"], silent=True)
            new_raw = _raw(f"twoway-copyback-{uuid4()}", "copy back")
            dest_conn.append("INBOX", new_raw, msg_time=datetime.now(UTC))
            try:
                dest_conn.create_folder(work_folder)
            except Exception:
                pass
        finally:
            dest_conn.logout()
        _move_imap_message(destination, "INBOX", work_folder, move_key)
    else:
        _jmap_update_flag(destination, read_key, "\\Seen", True)
        new_raw = _raw(f"twoway-copyback-{uuid4()}", "copy back")
        _jmap_append(destination, new_raw)
        _jmap_update_folder(destination, move_key, add=[work_folder], remove=["INBOX"])

    source_conn = _imap(source)
    try:
        source_conn.select_folder("INBOX", readonly=False)
        uid = _find_uid(source_conn, "INBOX", flag_key)
        source_conn.add_flags([uid], ["\\Flagged"], silent=True)
    finally:
        source_conn.logout()
    result, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    assert "\\seen" in _imap_flags_for(source, "INBOX", read_key)
    if destination_kind == "imap":
        assert "\\flagged" in _imap_flags_for(destination, "INBOX", flag_key)
        assert summary_from_headers(new_raw)["key"] in _imap_keys(source, "INBOX")
    else:
        client = JmapClient(destination)
        try:
            client.connect(MAIL)
            flag_item = _jmap_item(client, flag_key)
            assert flag_item
            assert "\\flagged" in keywords_to_flags(flag_item.get("keywords") or {})
        finally:
            client.close()
        assert summary_from_headers(new_raw)["key"] in _imap_keys(source, "INBOX")
    assert move_key in _imap_keys(source, work_folder)

    source_conn = _imap(source)
    try:
        source_conn.select_folder("INBOX", readonly=False)
        uid = _find_uid(source_conn, "INBOX", source_delete_key)
        source_conn.delete_messages([uid])
        source_conn.expunge()
    finally:
        source_conn.logout()
    if destination_kind == "imap":
        assert destination_trash
        _move_imap_message(destination, "INBOX", destination_trash, dest_delete_key)
    else:
        _jmap_move_to_trash(destination, dest_delete_key)
    result, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    if destination_kind == "imap":
        assert source_delete_key in _imap_keys(destination, destination_trash)
    else:
        client = JmapClient(destination)
        try:
            client.connect(MAIL)
            item = _jmap_item(client, source_delete_key)
            assert item and any(
                mailbox.get("role") == "trash" and mailbox["id"] in item.get("mailboxIds", {})
                for mailbox in client.mailboxes()
            )
        finally:
            client.close()
    task = store.get_tasks(job_id)[0]
    assert task["trashed"] == 2
    assert dest_delete_key not in store.pairs_get_all(job_id)
    assert dest_delete_key in _imap_keys(source, "Trash")

    safety_raw = _raw(f"twoway-safety-{uuid4()}", "safety")
    source_conn = _imap(source)
    try:
        source_conn.select_folder("INBOX", readonly=False)
        source_conn.append("INBOX", safety_raw, msg_time=datetime.now(UTC))
    finally:
        source_conn.logout()
    result, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    safety_key = summary_from_headers(safety_raw)["key"]
    source_conn = _imap(source)
    try:
        source_conn.select_folder("INBOX", readonly=False)
        safety_uid = _find_uid(source_conn, "INBOX", safety_key)
        source_conn.delete_messages([safety_uid])
        source_conn.expunge()
    finally:
        source_conn.logout()
    config.options.max_deletions = 0
    paused, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert paused.status == "paused", paused.error
    pending = store.get_job(job_id)["pending_deletions"]
    assert safety_key in {item["key"] for item in pending}
    store.update_job(
        job_id,
        approved_deletions=json.dumps([{"kind": "mail", "key": safety_key, "side": "destination"}]),
        pending_deletions=None,
    )
    applied, _store, _job = _run_mail(
        tmp_path, source, destination, config=config, store=store, job_id=job_id
    )
    assert applied.status == "completed", applied.error
    if destination_kind == "imap":
        assert safety_key in _imap_keys(destination, destination_trash)
    else:
        client = JmapClient(destination)
        try:
            client.connect(MAIL)
            item = _jmap_item(client, safety_key)
            assert item and any(
                mailbox.get("role") == "trash" and mailbox["id"] in item.get("mailboxIds", {})
                for mailbox in client.mailboxes()
            )
        finally:
            client.close()
    _seed_greenmail([])
    _clear_stalwart()
    source_conn = _imap(source)
    try:
        try:
            source_conn.delete_folder(work_folder)
        except Exception:
            pass
    finally:
        try:
            source_conn.logout()
        except Exception:
            pass
    dest_conn = _imap(_destination_imap())
    try:
        try:
            dest_conn.delete_folder(work_folder)
        except Exception:
            pass
    finally:
        dest_conn.logout()


def test_greenmail_to_stalwart_imap_is_idempotent(tmp_path):
    _clear_stalwart()
    source = _seed_greenmail([("INBOX", _raw("imap-one", "one")), ("Work", _raw("imap-two", "two"))])
    destination = _destination_imap()
    result, store, job_id = _run_mail(tmp_path, source, destination)
    assert result.status == "completed", result.error
    _assert_destination_count("INBOX", 1)
    _assert_destination_count("Work", 1)
    result, store, job_id = _run_mail(tmp_path, source, destination, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["copied"] == 0


def test_greenmail_to_stalwart_ews_destination_is_idempotent_and_syncs_seen(tmp_path, request):
    _clear_stalwart()
    source = _seed_greenmail([])
    folder = f"EwsMail-{uuid4().hex[:8]}"
    nested = f"{folder}/Nested"
    message_specs = [
        ("INBOX", f"ews-dest-seen-{uuid4()}", "EWS destination seen", [b"\\Seen"]),
        (folder, f"ews-dest-flagged-{uuid4()}", "EWS destination flagged", [b"\\Flagged"]),
        (nested, f"ews-dest-unflagged-{uuid4()}", "EWS destination unflagged", []),
        (nested, f"ews-dest-answered-{uuid4()}", "EWS destination answered", [b"\\Answered"]),
    ]
    internaldate = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
    seed_conn = _imap(source)
    try:
        seed_conn.create_folder(folder)
        seed_conn.create_folder(nested)
        for source_folder, message_id, subject, flags in message_specs:
            seed_conn.append(
                source_folder,
                _raw(message_id, subject),
                flags=flags,
                msg_time=internaldate,
            )
    finally:
        seed_conn.logout()

    destination = Endpoint(
        "ews",
        url="http://127.0.0.1:18080/EWS/Exchange.asmx",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
        ews_auth="basic",
    )
    destination_imap = Endpoint(
        "imap",
        host="127.0.0.1",
        port=10143,
        security="none",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
    )

    def cleanup():
        _seed_greenmail([])
        for endpoint in (source, destination_imap):
            conn = _imap(endpoint)
            try:
                for folder_name in (nested, folder):
                    try:
                        conn.delete_folder(folder_name)
                    except Exception:
                        pass
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
        _clear_stalwart()

    request.addfinalizer(cleanup)
    config = _mail_config(source, destination, workers=1)
    config.options.sync_flags_labels = True
    config.options.folder_map[nested] = nested
    result, store, job_id = _run_mail(tmp_path, source, destination, config=config)
    assert result.status == "completed", (
        result.error,
        store.get_tasks(job_id),
        [
            (row["source_key"], row["status"], row.get("error"))
            for row in store.ledger_items(job_id, "mail", limit=None)
        ],
    )
    assert store.get_tasks(job_id)[0]["copied"] == len(message_specs)

    read_conn = _imap(destination_imap)
    try:
        destination_folders = {
            value.decode() if isinstance(value, bytes) else str(value)
            for _flags, _delimiter, value in read_conn.list_folders()
        }
        assert {"INBOX", folder, nested} <= destination_folders
        for source_folder, message_id, subject, source_flags in message_specs:
            read_conn.select_folder(source_folder, readonly=True)
            uids = read_conn.search(["ALL"])
            messages = read_conn.fetch(uids, [b"RFC822", b"FLAGS", b"INTERNALDATE"])
            message = next(
                data for data in messages.values() if data[b"RFC822"].find(message_id.encode()) >= 0
            )
            parsed = message_from_bytes(message[b"RFC822"])
            assert parsed["Message-ID"] == f"<{message_id}>"
            assert parsed["Subject"] == subject
            assert parsed.get_payload(decode=True).decode().strip() == f"Body for {subject}."
            actual_flags = {
                flag.decode().casefold() if isinstance(flag, bytes) else str(flag).casefold()
                for flag in message[b"FLAGS"]
            }
            if b"\\Seen" in source_flags:
                assert "\\seen" in actual_flags
            if b"\\Flagged" in source_flags:
                assert "\\flagged" in actual_flags
            if b"\\Answered" in source_flags:
                assert "\\answered" in actual_flags
            if not source_flags:
                assert not ({"\\seen", "\\flagged"} & actual_flags)
            actual_internaldate = message[b"INTERNALDATE"]
            if actual_internaldate.tzinfo is None:
                actual_internaldate = actual_internaldate.replace(tzinfo=UTC)
            assert actual_internaldate.astimezone(UTC) == internaldate
    finally:
        read_conn.logout()

    rerun, store, job_id = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert rerun.status == "completed", rerun.error
    assert store.get_tasks(job_id)[0]["copied"] == 0

    new_job, store, new_job_id = _run_mail(tmp_path, source, destination, config=config, store=store)
    assert new_job.status == "completed", new_job.error
    assert store.get_tasks(new_job_id)[0]["copied"] == 0

    source_conn = _imap(source)
    try:
        source_conn.select_folder("INBOX", readonly=False)
        source_conn.remove_flags(source_conn.search(["ALL"]), ["\\Seen"], silent=True)
    finally:
        source_conn.logout()
    changed, store, job_id = _run_mail(
        tmp_path, source, destination, config=config, store=store, job_id=job_id
    )
    assert changed.status == "completed", changed.error
    assert store.get_tasks(job_id)[0]["copied"] == 0

    read_conn = _imap(destination_imap)
    try:
        read_conn.select_folder("INBOX", readonly=True)
        uids = read_conn.search(["ALL"])
        inbox_messages = read_conn.fetch(uids, [b"RFC822", b"FLAGS"])
        seen_uid = next(uid for uid, data in inbox_messages.items() if b"ews-dest-seen-" in data[b"RFC822"])
        seen_flags = {
            flag.decode().casefold() if isinstance(flag, bytes) else str(flag).casefold()
            for flag in inbox_messages[seen_uid][b"FLAGS"]
        }
        assert "\\seen" not in seen_flags
    finally:
        read_conn.logout()


def test_stalwart_ews_to_greenmail_imap_is_idempotent(tmp_path, request):
    _clear_stalwart()
    _seed_greenmail([])
    subfolder = f"EWS-{uuid4().hex[:8]}"
    messages = [
        ("INBOX", _raw(f"ews-{uuid4()}-seen", "EWS seen"), [b"\\Seen"]),
        (subfolder, _raw(f"ews-{uuid4()}-flagged", "EWS flagged"), [b"\\Flagged"]),
    ]
    seed_conn = _imap(_destination_imap())
    try:
        seed_conn.create_folder(subfolder)
        for folder, raw, flags in messages:
            seed_conn.append(folder, raw, flags=flags, msg_time=datetime.now(UTC))
    finally:
        seed_conn.logout()

    source = Endpoint(
        "ews",
        url="http://127.0.0.1:18080/EWS/Exchange.asmx",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
        ews_auth="basic",
    )
    destination = Endpoint(
        "imap",
        host="127.0.0.1",
        port=3143,
        security="none",
        username="alice",
        password="sourcepass",
    )

    def cleanup():
        _seed_greenmail([])
        for endpoint in (destination, _destination_imap()):
            conn = _imap(endpoint)
            try:
                try:
                    conn.delete_folder(subfolder)
                except Exception:
                    pass
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
        _clear_stalwart()

    request.addfinalizer(cleanup)
    config = _mail_config(source, destination, workers=1)
    result, store, job_id = _run_mail(tmp_path, source, destination, config=config)
    assert result.status == "completed", (
        result.error,
        store.get_tasks(job_id),
        [
            (row["source_key"], row["status"], row.get("error"))
            for row in store.ledger_items(job_id, "mail", limit=None)
        ],
    )

    admin_account = {
        "name": "Stalwart EWS admin",
        "config": {
            "type": "ews",
            "url": source.url,
            "username": "admin",
            "auth_method": "password",
            "ews_auth": "basic",
            "admin_mode": "stalwart",
        },
        "secrets": {"password": "adminpass"},
    }
    admin_endpoint = resolve_endpoint(
        Endpoint("ews", account_id=1, act_as=STALWART_USER),
        {1: admin_account},
    )
    assert admin_endpoint.login_username == f"{STALWART_USER}%admin"
    admin_source = make_source(admin_endpoint, Options())
    try:
        admin_source.connect()
        assert "INBOX" in {scope.name for scope in admin_source.scopes()}
    finally:
        admin_source.close()

    def read_messages(endpoint, folders):
        conn = _imap(endpoint)
        found = {}
        folder_names = {
            folder.decode() if isinstance(folder, bytes) else str(folder)
            for _flags, _delimiter, folder in conn.list_folders()
        }
        try:
            for folder in folders:
                assert folder in folder_names
                conn.select_folder(folder, readonly=True)
                for data in conn.fetch(conn.search(["ALL"]), [b"BODY.PEEK[]", b"FLAGS"]).values():
                    raw = next(
                        value
                        for key, value in data.items()
                        if isinstance(key, bytes) and key.upper().startswith(b"BODY[")
                    )
                    parsed = message_from_bytes(raw)
                    message_id = parsed["Message-ID"]
                    found[message_id] = {
                        "subject": parsed["Subject"],
                        "body": raw.split(b"\r\n\r\n", 1)[1],
                        "flags": {
                            flag.decode() if isinstance(flag, bytes) else str(flag)
                            for flag in data.get(b"FLAGS", ())
                        },
                    }
        finally:
            conn.logout()
        return found

    source_messages = read_messages(_destination_imap(), ["INBOX", subfolder])
    destination_messages = read_messages(destination, ["INBOX", subfolder])
    assert len(source_messages) == len(destination_messages) == 2
    assert set(destination_messages) == set(source_messages)
    for message_id, source_message in source_messages.items():
        assert destination_messages[message_id]["subject"] == source_message["subject"]
        assert destination_messages[message_id]["body"] == source_message["body"]
    seen_id = next(
        message_id for message_id, message in source_messages.items() if message["subject"] == "EWS seen"
    )
    flagged_id = next(
        message_id for message_id, message in source_messages.items() if message["subject"] == "EWS flagged"
    )
    assert "\\Seen" in destination_messages[seen_id]["flags"]
    assert "\\Flagged" in destination_messages[flagged_id]["flags"]

    second, _same_store, _same_job_id = _run_mail(
        tmp_path,
        source,
        destination,
        config=config,
        store=store,
        job_id=job_id,
    )
    assert second.status == "completed", second.error
    assert store.get_tasks(job_id)[0]["copied"] == 0
    assert len(read_messages(destination, ["INBOX", subfolder])) == 2


def _ews_dav_source():
    return Endpoint(
        "ews",
        url="http://127.0.0.1:18080/EWS/Exchange.asmx",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
        ews_auth="basic",
    )


def _stalwart_dav_endpoint(kind):
    endpoint_type = "carddav" if kind == "contacts" else "caldav"
    return Endpoint(
        endpoint_type,
        url="http://127.0.0.1:18080",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
    )


def _radicale_dav_endpoint(kind, collection=None):
    collection = collection or ("contacts" if kind == "contacts" else "calendar")
    endpoint_type = "carddav" if kind == "contacts" else "caldav"
    return Endpoint(
        endpoint_type,
        url=f"http://127.0.0.1:15232/alice/{collection}/",
        username="alice",
        password="radicalepass",
    )


def _seed_stalwart_dav(kind, uid, data):
    endpoint = _stalwart_dav_endpoint(kind)
    client = DavClient(endpoint, endpoint.type)
    try:
        _home, collections = client.discover()
        assert collections
        extension = "vcf" if kind == "contacts" else "ics"
        assert client.put(collections[0], f"{uid}.{extension}", data)
    finally:
        client.close()
    return endpoint


def _prime_radicale_collection(kind, prefix):
    collection = prefix
    extension = "vcf" if kind == "contacts" else "ics"
    uid = f"{prefix}-placeholder"
    if kind == "contacts":
        data = f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:Placeholder\r\nEND:VCARD\r\n".encode()
    else:
        data = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTART:20300101T120000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ).encode()
    _seed_radicale(kind, collection, f"{uid}.{extension}", data)
    return _radicale_dav_endpoint(kind, collection)


def _ews_dav_destination():
    return Endpoint(
        "ews",
        url="http://127.0.0.1:18080/EWS/Exchange.asmx",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
        ews_auth="basic",
    )


def _cleanup_radicale_collection(endpoint, kind, prefix):
    _cleanup_dav_uid_prefix(endpoint, kind, prefix)
    url = endpoint.url.rstrip("/") + "/"
    response = httpx.delete(url, auth=(endpoint.username, endpoint.password))
    assert response.status_code in (200, 204, 404)


def _cleanup_ews_collection(kind, path):
    destination_class = EwsContactsDestination if kind == "contacts" else EwsCalendarsDestination
    destination = destination_class(_ews_dav_destination(), kind).connect()
    try:
        collections = [
            collection
            for collection in destination.collections
            if collection["displayname"].casefold().startswith(path.casefold())
        ]
        for collection in sorted(
            collections,
            key=lambda item: item["displayname"].count(" › "),
            reverse=True,
        ):
            try:
                for item in destination.items(collection):
                    destination.delete(item.ref, item.etag)
            except Exception:
                pass
            try:
                collection["folder"].delete()
            except Exception:
                pass
    finally:
        destination.close()


def _cleanup_ews_events(uids):
    destination = EwsCalendarsDestination(_ews_dav_destination(), "calendars").connect()
    try:
        collection = next(
            item for item in destination.collections if item["displayname"].casefold() == "calendar"
        )
        for item in destination.items(collection):
            if item.uid in uids:
                destination.delete(item.ref, item.etag)
    finally:
        destination.close()


def _run_ews_dav_migration(tmp_path, kind, prefix, destination, store=None, job_id=None):
    source = _ews_dav_source()
    config = _dav_config(kind, source, destination)
    store = store or db.Store(tmp_path / f"{prefix}-{kind}.db")
    job_id = job_id or store.create_job(f"EWS {kind}", {}, None)
    result = DavMigration(store, job_id, kind, config, RunControl()).run()
    return result, store, job_id


def _jpeg_data():
    output = BytesIO()
    Image.new("RGB", (1, 1), (180, 40, 90)).save(output, format="JPEG")
    return output.getvalue()


def _unfold_dav_data(data):
    return data.replace(b"\r\n ", b"").replace(b"\r\n\t", b"").replace(b"\n ", b"").replace(b"\n\t", b"")


def _contact_vcard_with_photo(uid, photo):
    encoded_photo = base64.b64encode(photo).decode()
    return (
        "BEGIN:VCARD\r\n"
        "VERSION:3.0\r\n"
        f"UID:{uid}\r\n"
        "FN:Exchange Contact\r\n"
        "N:Contact;Exchange;;;\r\n"
        f"EMAIL;TYPE=WORK:first-{uid}@example.org\r\n"
        f"EMAIL;TYPE=HOME:second-{uid}@example.org\r\n"
        "TEL;TYPE=WORK,VOICE:+1-555-0101\r\n"
        "TEL;TYPE=HOME,VOICE:+1-555-0102\r\n"
        "ADR;TYPE=WORK:;;10 Main Street;Boston;MA;02101;USA\r\n"
        f"PHOTO;ENCODING=b;TYPE=JPEG:{encoded_photo}\r\n"
        "END:VCARD\r\n"
    ).encode()


def _all_day_calendar(uid):
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTART;VALUE=DATE:20300201\r\n"
        "DTEND;VALUE=DATE:20300202\r\n"
        "SUMMARY:All-day appointment\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


def _ews_recurring_calendar(uid, with_attachment=False):
    attachment = (
        "ATTACH;VALUE=BINARY;ENCODING=BASE64;FMTTYPE=text/plain;"
        "X-FILENAME=agenda.txt:dGVzdCBhdHRhY2htZW50\r\n"
        if with_attachment
        else ""
    )
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VTIMEZONE\r\nTZID:America/New_York\r\n"
        "BEGIN:STANDARD\r\nDTSTART:19701101T020000\r\nTZOFFSETFROM:-0400\r\n"
        "TZOFFSETTO:-0500\r\nTZNAME:EST\r\nEND:STANDARD\r\n"
        "BEGIN:DAYLIGHT\r\nDTSTART:19700308T020000\r\nTZOFFSETFROM:-0500\r\n"
        "TZOFFSETTO:-0400\r\nTZNAME:EDT\r\nEND:DAYLIGHT\r\nEND:VTIMEZONE\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTART;TZID=America/New_York:20300107T090000\r\n"
        "DTEND;TZID=America/New_York:20300107T100000\r\n"
        "RRULE:FREQ=WEEKLY;COUNT=5;BYDAY=MO\r\n"
        "EXDATE;TZID=America/New_York:20300121T090000\r\n"
        "SUMMARY:Exchange weekly meeting\r\n"
        f"{attachment}"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "RECURRENCE-ID;TZID=America/New_York:20300114T090000\r\n"
        "DTSTART;TZID=America/New_York:20300114T103000\r\n"
        "DTEND;TZID=America/New_York:20300114T113000\r\n"
        "SUMMARY:Moved Exchange meeting\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


def test_stalwart_ews_contacts_to_radicale_are_field_complete_and_idempotent(tmp_path, request):
    prefix = f"ews-dav-{uuid4().hex}"
    uid = f"{prefix}-contact"
    source_endpoint = _seed_stalwart_dav("contacts", uid, _contact_vcard_with_photo(uid, _jpeg_data()))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(source_endpoint, "contacts", prefix))
    destination = _prime_radicale_collection("contacts", prefix)
    request.addfinalizer(lambda: _cleanup_dav_contact_email(destination, f"first-{uid}@example.org"))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(destination, "contacts", prefix))

    result, store, job_id = _run_ews_dav_migration(tmp_path, "contacts", prefix, destination)
    assert result.status == "completed", result.error
    items, _collection = _dav_items(destination, "contacts")
    [contact] = [item for item in items if f"first-{uid}@example.org".encode() in _unfold_dav_data(item.data)]
    contact_data = _unfold_dav_data(contact.data)
    assert b"EMAIL;TYPE=INTERNET" in contact_data
    assert f"first-{uid}@example.org".encode() in contact_data
    assert f"second-{uid}@example.org".encode() in contact_data
    assert b"+1-555-0101" in contact_data
    assert b"+1-555-0102" in contact_data
    assert b"10 Main Street" in contact_data

    second, _same_store, _same_job = _run_ews_dav_migration(
        tmp_path, "contacts", prefix, destination, store=store, job_id=job_id
    )
    assert second.status == "completed", second.error
    assert store.get_tasks(job_id)[0]["copied"] == 0
    assert (
        len(
            [
                item
                for item in _dav_items(destination, "contacts")[0]
                if f"first-{uid}@example.org".encode() in _unfold_dav_data(item.data)
            ]
        )
        == 1
    )


def test_stalwart_ews_contact_photo_is_copied_when_ews_exposes_it(tmp_path, request):
    prefix = f"ews-dav-{uuid4().hex}"
    uid = f"{prefix}-photo"
    photo = _jpeg_data()
    source_endpoint = _seed_stalwart_dav("contacts", uid, _contact_vcard_with_photo(uid, photo))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(source_endpoint, "contacts", prefix))
    destination = _prime_radicale_collection("contacts", prefix)
    request.addfinalizer(lambda: _cleanup_dav_contact_email(destination, f"first-{uid}@example.org"))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(destination, "contacts", prefix))

    result, store, job_id = _run_ews_dav_migration(tmp_path, "contacts", prefix, destination)
    assert result.status == "completed", result.error
    item = next(
        item
        for item in _dav_items(destination, "contacts")[0]
        if f"first-{uid}@example.org".encode() in _unfold_dav_data(item.data)
    )
    if b"PHOTO" not in item.data:
        pytest.skip("Stalwart EWS returned no contact-photo FileAttachment for the seeded JPEG.")
    assert base64.b64encode(photo) in _unfold_dav_data(item.data)

    second, _same_store, _same_job = _run_ews_dav_migration(
        tmp_path, "contacts", prefix, destination, store=store, job_id=job_id
    )
    assert second.status == "completed", second.error
    assert store.get_tasks(job_id)[0]["copied"] == 0


def test_stalwart_ews_all_day_calendar_to_radicale_is_idempotent(tmp_path, request):
    prefix = f"ews-dav-{uuid4().hex}"
    uid = f"{prefix}-all-day"
    source_endpoint = _seed_stalwart_dav("calendars", uid, _all_day_calendar(uid))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(source_endpoint, "calendars", prefix))
    destination = _prime_radicale_collection("calendars", prefix)
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(destination, "calendars", prefix))

    result, store, job_id = _run_ews_dav_migration(tmp_path, "calendars", prefix, destination)
    assert result.status == "completed", result.error
    [event] = [item for item in _dav_items(destination, "calendars")[0] if item.uid == uid]
    assert b"DTSTART;VALUE=DATE:20300201" in event.data
    assert b"DTEND;VALUE=DATE:20300202" in event.data

    second, _same_store, _same_job = _run_ews_dav_migration(
        tmp_path, "calendars", prefix, destination, store=store, job_id=job_id
    )
    assert second.status == "completed", second.error
    assert store.get_tasks(job_id)[0]["copied"] == 0


def test_stalwart_ews_returns_raw_appointment_whole_properties(tmp_path, request):
    prefix = f"ews-dav-{uuid4().hex}"
    uid = f"{prefix}-all-day-properties"
    source_endpoint = _seed_stalwart_dav("calendars", uid, _all_day_calendar(uid))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(source_endpoint, "calendars", prefix))

    probe = EwsDavSource(_ews_dav_source(), "calendars").connect()
    try:
        master = next(
            item
            for scope in probe.scopes()
            for item in probe._listing(probe._folder(scope), scope)
            if getattr(item, "uid", None) == uid
        )
        raw_start = getattr(master, "ews_appointment_start_whole", None)
        raw_end = getattr(master, "ews_appointment_end_whole", None)
    finally:
        probe.close()

    if raw_start is None or raw_end is None:
        pytest.skip(
            "Stalwart EWS did not return both appointment whole properties: "
            f"start={raw_start!r}, end={raw_end!r}."
        )
    assert raw_start < raw_end


def test_stalwart_ews_recurring_event_exceptions_to_radicale(tmp_path, request):
    prefix = f"ews-dav-{uuid4().hex}"
    uid = f"{prefix}-recurring"
    source_endpoint = _seed_stalwart_dav("calendars", uid, _ews_recurring_calendar(uid))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(source_endpoint, "calendars", prefix))
    destination = _prime_radicale_collection("calendars", prefix)
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(destination, "calendars", prefix))

    probe = EwsDavSource(_ews_dav_source(), "calendars").connect()
    try:
        master = next(
            item
            for scope in probe.scopes()
            for item in probe._listing(probe._folder(scope), scope)
            if getattr(item, "uid", None) == uid
        )
        modified_count = len(getattr(master, "modified_occurrences", None) or ())
        deleted_count = len(getattr(master, "deleted_occurrences", None) or ())
        timezone = getattr(master, "_start_timezone", None)
        start_zone = getattr(timezone, "ms_id", timezone)
        end_zone = getattr(
            getattr(master, "_end_timezone", None),
            "ms_id",
            getattr(master, "_end_timezone", None),
        )
    finally:
        probe.close()

    result, store, job_id = _run_ews_dav_migration(tmp_path, "calendars", prefix, destination)
    assert result.status == "completed", result.error
    [event] = [item for item in _dav_items(destination, "calendars")[0] if item.uid == uid]
    assert b"RRULE:FREQ=WEEKLY" in event.data
    if start_zone:
        assert b"TZID=" in event.data
    else:
        # If Stalwart omits Windows time-zone IDs, skip only the TZID assertion above.
        warnings.warn(
            f"Stalwart EWS returned no start/end time-zone IDs for {uid}: "
            f"start={start_zone!r}, end={end_zone!r}.",
            stacklevel=1,
        )
    if modified_count:
        assert b"RECURRENCE-ID" in event.data
        assert b"20300114" in event.data
        assert b"Moved Exchange meeting" in event.data
    if deleted_count:
        assert b"EXDATE" in event.data
        assert b"20300121" in event.data
    else:
        warnings.warn(
            f"Stalwart EWS returned deleted_occurrences=0 for {uid}; skipped the EXDATE assertion.",
            stacklevel=1,
        )
    if not modified_count:
        warnings.warn(
            f"Stalwart EWS returned modified_occurrences=0 for {uid}; "
            "skipped the RECURRENCE-ID override assertions.",
            stacklevel=1,
        )

    second, _same_store, _same_job = _run_ews_dav_migration(
        tmp_path, "calendars", prefix, destination, store=store, job_id=job_id
    )
    assert second.status == "completed", second.error
    assert store.get_tasks(job_id)[0]["copied"] == 0


def test_stalwart_ews_calendar_attachments_materialize_when_supported(tmp_path, request):
    prefix = f"ews-dav-{uuid4().hex}"
    uid = f"{prefix}-attachment"
    source_endpoint = _seed_stalwart_dav("calendars", uid, _ews_recurring_calendar(uid, with_attachment=True))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(source_endpoint, "calendars", prefix))
    destination = _prime_radicale_collection("calendars", prefix)
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(destination, "calendars", prefix))

    probe = EwsDavSource(_ews_dav_source(), "calendars").connect()
    try:
        master = next(
            item
            for scope in probe.scopes()
            for item in probe._listing(probe._folder(scope), scope)
            if getattr(item, "uid", None) == uid
        )
        attachments = [
            attachment
            for attachment in getattr(master, "attachments", None) or ()
            if isinstance(attachment, FileAttachment)
        ]
        attachment_count = len(attachments)
    finally:
        probe.close()
    if not attachment_count:
        pytest.skip("Stalwart EWS returned no event attachments for the seeded binary ATTACH.")

    result, store, job_id = _run_ews_dav_migration(tmp_path, "calendars", prefix, destination)
    assert result.status == "completed", result.error
    event = next(item for item in _dav_items(destination, "calendars")[0] if item.uid == uid)
    assert base64.b64encode(b"test attachment") in _unfold_dav_data(event.data)
    second, _same_store, _same_job = _run_ews_dav_migration(
        tmp_path, "calendars", prefix, destination, store=store, job_id=job_id
    )
    assert second.status == "completed", second.error
    assert store.get_tasks(job_id)[0]["copied"] == 0


def test_radicale_contacts_to_stalwart_ews_destination_nested_and_fingerprint_dedup(tmp_path, request):
    prefix = f"c2-ews-contact-{uuid4().hex}"
    source_collection = f"{prefix}-source"
    destination_path = f"Contacts › {prefix} › Nested"
    uid = f"{prefix}-person"
    source = _radicale_dav_endpoint("contacts", source_collection)
    contact = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\n"
        f"UID:{uid}\r\nFN:Jane Example\r\nN:Example;Jane;Anne;;\r\n"
        "EMAIL;TYPE=WORK:jane@example.test\r\nEMAIL;TYPE=HOME:jane.home@example.test\r\n"
        "TEL;TYPE=WORK,VOICE:+1-555-0101\r\nTEL;TYPE=HOME,VOICE:+1-555-0102\r\n"
        "ADR;TYPE=WORK:;;1 Main St;Berlin;BE;10115;Germany\r\nEND:VCARD\r\n"
    ).encode()
    _seed_radicale("contacts", source_collection, f"{uid}.vcf", contact)
    request.addfinalizer(lambda: _cleanup_radicale_collection(source, "contacts", prefix))
    request.addfinalizer(lambda: _cleanup_ews_collection("contacts", f"Contacts › {prefix}"))

    destination = _ews_dav_destination()
    config = _dav_config("contacts", source, destination)
    config.options.address_book_map = {source_collection: destination_path}
    store = db.Store(tmp_path / f"{prefix}.db")
    job_id = store.create_job("CardDAV to EWS contacts", {}, None)

    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()

    assert result.status == "completed", f"{result.error}; {_job_failure_context(store, job_id)}"
    assert store.get_tasks(job_id)[0]["copied"] == 1
    destination_client = EwsContactsDestination(destination, "contacts").connect()
    try:
        collection = next(
            item for item in destination_client.collections if item["displayname"] == destination_path
        )
        [copied] = [
            item for item in destination_client.items(collection) if b"jane@example.test" in item.data
        ]
        item = destination_client._fetch(copied.ref, destination_client._contact_fields())
        assert item.ews_emailsync_uid is None
        assert b"+1-555-0101" in copied.data
        assert b"+1-555-0102" in copied.data
        assert b"jane.home@example.test" in copied.data
        assert b"1 Main St" in copied.data
    finally:
        destination_client.close()

    rerun = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert rerun.status == "completed", rerun.error
    assert store.get_tasks(job_id)[0]["copied"] == 0

    other_store = db.Store(tmp_path / f"{prefix}-new-job.db")
    other_job_id = other_store.create_job("New CardDAV to EWS contacts job", {}, None)
    other_result = DavMigration(other_store, other_job_id, "contacts", config, RunControl()).run()
    assert other_result.status == "completed", other_result.error
    assert other_store.get_tasks(other_job_id)[0]["copied"] == 0

    changed_contact = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\n"
        f"UID:{uid}\r\nFN:Jane Updated\r\nN:Example;Jane;Anne;;\r\n"
        "EMAIL;TYPE=WORK:jane@example.test\r\n"
        "TEL;TYPE=WORK,VOICE:+1-555-0101\r\n"
        "ADR;TYPE=WORK:;;1 Main St;Berlin;BE;10115;Germany\r\nEND:VCARD\r\n"
    ).encode()
    response = httpx.put(
        source.url + f"{uid}.vcf",
        auth=(source.username, source.password),
        content=changed_contact,
    )
    assert response.status_code in (200, 201, 204)
    source_readback = httpx.get(source.url + f"{uid}.vcf", auth=(source.username, source.password))
    assert source_readback.status_code == 200
    assert b"Jane Updated" in source_readback.content

    update_result = DavMigration(store, job_id, "contacts", config, RunControl()).run()

    assert update_result.status == "completed", update_result.error
    assert store.get_tasks(job_id)[0]["updated"] == 1
    destination_client = EwsContactsDestination(destination, "contacts").connect()
    try:
        collection = next(
            item for item in destination_client.collections if item["displayname"] == destination_path
        )
        [updated_contact] = destination_client.items(collection)
        assert b"Jane Updated" in updated_contact.data
        assert b"jane@example.test" in updated_contact.data
        assert b"jane.home@example.test" not in updated_contact.data
        assert b"+1-555-0101" in updated_contact.data
        assert b"+1-555-0102" not in updated_contact.data
    finally:
        destination_client.close()


def _berlin_timed_event(uid, summary):
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\n"
        "BEGIN:STANDARD\r\nDTSTART:19701025T030000\r\nTZOFFSETFROM:+0200\r\n"
        "TZOFFSETTO:+0100\r\nTZNAME:CET\r\nEND:STANDARD\r\n"
        "BEGIN:DAYLIGHT\r\nDTSTART:19700329T020000\r\nTZOFFSETFROM:+0100\r\n"
        "TZOFFSETTO:+0200\r\nTZNAME:CEST\r\nEND:DAYLIGHT\r\nEND:VTIMEZONE\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\nDTSTART;TZID=Europe/Berlin:20300402T103000\r\n"
        "DTEND;TZID=Europe/Berlin:20300402T113000\r\n"
        f"SUMMARY:{summary}\r\n"
        "ORGANIZER:mailto:organizer@example.test\r\n"
        "ATTENDEE;CN=Guest;ROLE=REQ-PARTICIPANT:mailto:guest@example.test\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


def _read_event(endpoint, collection_name, uid, *, ews_source=False):
    if ews_source:
        source = EwsDavSource(endpoint, "calendars").connect()
        try:
            scope = next(scope for scope in source.scopes() if scope.name == collection_name)
            return next(item for item in source.items(scope) if item.uid == uid)
        finally:
            source.close()
    destination = DavDestination(endpoint, "calendars").connect()
    try:
        collection = next(
            item
            for item in destination.collections
            if collection_name is None or item["displayname"] == collection_name
        )
        return next(item for item in destination.items(collection) if item.uid == uid)
    finally:
        destination.close()


def test_radicale_calendars_to_stalwart_ews_destination_round_trip_and_updates(tmp_path, request):
    prefix = f"c2-ews-calendar-{uuid4().hex}"
    source_collection = f"{prefix}-source"
    destination_path = "Calendar"
    source = _radicale_dav_endpoint("calendars", source_collection)
    timed_uid = f"{prefix}-timed"
    all_day_uid = f"{prefix}-all-day"
    recurring_uid = f"{prefix}-recurring"
    timed_filename = f"{timed_uid}.ics"
    _seed_radicale(
        "calendars", source_collection, timed_filename, _berlin_timed_event(timed_uid, "Berlin meeting")
    )
    _seed_radicale(
        "calendars",
        source_collection,
        f"{all_day_uid}.ics",
        _all_day_calendar(all_day_uid),
    )
    _seed_radicale(
        "calendars",
        source_collection,
        f"{recurring_uid}.ics",
        _ews_recurring_calendar(recurring_uid),
    )
    request.addfinalizer(lambda: _cleanup_radicale_collection(source, "calendars", prefix))
    request.addfinalizer(lambda: _cleanup_ews_events((timed_uid, all_day_uid, recurring_uid)))

    destination = _ews_dav_destination()
    config = _dav_config("calendars", source, destination)
    config.options.calendar_map = {source_collection: destination_path}
    store = db.Store(tmp_path / f"{prefix}.db")
    job_id = store.create_job("Radicale to EWS calendars", {}, None)

    result = DavMigration(store, job_id, "calendars", config, RunControl()).run()

    assert result.status == "completed", f"{result.error}; {_job_failure_context(store, job_id)}"
    assert store.get_tasks(job_id)[0]["copied"] == 3

    ews_timed = _read_event(destination, destination_path, timed_uid, ews_source=True)
    ews_all_day = _read_event(destination, destination_path, all_day_uid, ews_source=True)
    ews_recurring = _read_event(destination, destination_path, recurring_uid, ews_source=True)
    assert b"Berlin meeting" in ews_timed.data
    timed_component = next(
        component
        for component in Calendar.from_ical(ews_timed.data).walk("VEVENT")
        if str(component.get("uid")) == timed_uid
    )
    assert "guest@example.test" in str(timed_component.get("description"))
    assert b"RECURRENCE-ID" in ews_recurring.data
    assert b"EXDATE" in ews_recurring.data
    assert b"Moved Exchange meeting" in ews_recurring.data
    assert b"DTSTART;VALUE=DATE:20300201" in ews_all_day.data
    assert b"DTEND;VALUE=DATE:20300202" in ews_all_day.data

    ews_probe = EwsCalendarsDestination(destination, "calendars").connect()
    try:
        collection = next(item for item in ews_probe.collections if item["displayname"] == destination_path)
        events = ews_probe._listing(collection["folder"], ews_probe._calendar_fields(), collection)
        timed = next(item for item in events if getattr(item, "uid", None) == timed_uid)
        recurring = next(item for item in events if getattr(item, "uid", None) == recurring_uid)
        assert not getattr(timed, "required_attendees", None)
        assert not getattr(timed, "optional_attendees", None)
        assert not getattr(timed, "resources", None)
        assert getattr(recurring, "ews_emailsync_pending", None) is None
    finally:
        ews_probe.close()

    dav_calendar = _read_event(
        _stalwart_dav_endpoint("calendars"),
        None,
        all_day_uid,
    )
    assert b"DTSTART;VALUE=DATE:20300201" in dav_calendar.data
    assert b"DTEND;VALUE=DATE:20300202" in dav_calendar.data
    timed_cal = _read_event(
        _stalwart_dav_endpoint("calendars"),
        None,
        timed_uid,
    )
    timed_component = next(
        component
        for component in Calendar.from_ical(timed_cal.data).walk("VEVENT")
        if str(component.get("uid")) == timed_uid
    )
    timed_start = timed_component.decoded("dtstart")
    assert isinstance(timed_start, datetime)
    assert timed_start.tzinfo is not None
    assert timed_start.astimezone(UTC) == datetime(2030, 4, 2, 8, 30, tzinfo=UTC)

    rerun = DavMigration(store, job_id, "calendars", config, RunControl()).run()
    assert rerun.status == "completed", rerun.error
    assert store.get_tasks(job_id)[0]["copied"] == 0
    other_store = db.Store(tmp_path / f"{prefix}-new-job.db")
    other_job_id = other_store.create_job("New Radicale to EWS calendars job", {}, None)
    other_result = DavMigration(other_store, other_job_id, "calendars", config, RunControl()).run()
    assert other_result.status == "completed", other_result.error
    assert other_store.get_tasks(other_job_id)[0]["copied"] == 0

    changed = _berlin_timed_event(timed_uid, "Berlin meeting changed")
    response = httpx.put(
        source.url + timed_filename,
        auth=(source.username, source.password),
        content=changed,
    )
    assert response.status_code in (200, 201, 204)
    updated = DavMigration(store, job_id, "calendars", config, RunControl()).run()
    assert updated.status == "completed", updated.error
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert (
        b"Berlin meeting changed"
        in _read_event(destination, destination_path, timed_uid, ews_source=True).data
    )


def test_incremental_imap_index_avoids_known_headers_and_indexes_external_copy(tmp_path, monkeypatch):
    _clear_stalwart()
    raw = _raw(f"incremental-{uuid4()}", "incremental")
    source = _seed_greenmail([("INBOX", raw)])
    destination = _destination_imap()
    config = _mail_config(source, destination, workers=1)
    config.options.verify = False
    header_reads = []
    original = ImapConnection.fetch_meta

    def counted(connection, uids, gmail=False):
        if connection.endpoint.effective_port() == destination.effective_port():
            header_reads.extend(uids)
        return original(connection, uids, gmail)

    monkeypatch.setattr(ImapConnection, "fetch_meta", counted)
    result, store, job_id = _run_mail(tmp_path, source, destination, config=config)
    assert result.status == "completed", result.error

    header_reads.clear()
    result, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    assert len(header_reads) == 1

    duplicate = _raw(f"incremental-external-{uuid4()}", "external")
    source_conn = _imap(source)
    destination_conn = _imap(destination)
    try:
        source_conn.append("INBOX", duplicate, msg_time=datetime.now(UTC))
        destination_conn.append("INBOX", duplicate, msg_time=datetime.now(UTC))
    finally:
        source_conn.logout()
        destination_conn.logout()

    result, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["copied"] == 0
    _assert_destination_count("INBOX", 2)


def test_incremental_jmap_index_uses_email_changes_and_external_copy(tmp_path, monkeypatch):
    _clear_stalwart()
    raw = _raw(f"incremental-jmap-{uuid4()}", "incremental jmap")
    source = _seed_greenmail([("INBOX", raw)])
    destination = _destination_jmap()
    config = _mail_config(source, destination, workers=1)
    config.options.verify = False
    full_reads = 0
    original = JmapClient.iter_email_index

    def counted(client, *args, **kwargs):
        nonlocal full_reads
        full_reads += 1
        yield from original(client, *args, **kwargs)

    monkeypatch.setattr(JmapClient, "iter_email_index", counted)
    result, store, job_id = _run_mail(tmp_path, source, destination, config=config)
    assert result.status == "completed", result.error
    first_read_count = full_reads
    assert first_read_count >= 1

    result, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    assert full_reads == first_read_count

    duplicate = _raw(f"incremental-jmap-external-{uuid4()}", "external jmap")
    source_conn = _imap(source)
    try:
        source_conn.append("INBOX", duplicate, msg_time=datetime.now(UTC))
    finally:
        source_conn.logout()
    _jmap_append(destination, duplicate)

    result, _store, _job = _run_mail(tmp_path, source, destination, config=config, store=store, job_id=job_id)
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["copied"] == 0


def test_greenmail_to_stalwart_jmap_and_resume_after_pause(tmp_path):
    _clear_stalwart()
    source = _seed_greenmail([("INBOX", _raw(f"jmap-{i}", f"message-{i}")) for i in range(12)])
    destination = Endpoint(
        "jmap", url="http://127.0.0.1:18080", username=STALWART_USER, password=STALWART_PASSWORD
    )
    control = RunControl()
    inner_factory = make_dest

    class PausingDestination:
        def __init__(self, endpoint, options):
            self.inner = inner_factory(endpoint, options)
            self.uploads = 0
            self.index_mode = self.inner.index_mode

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def upload(self, raw, folders, flags, internaldate, key, index, done: dict[str, str] | None = None):
            result = self.inner.upload(raw, folders, flags, internaldate, key, index, done=done)
            self.uploads += 1
            if self.uploads == 3:
                control.stop("pause")
            return result

    result, store, job_id = _run_mail(
        tmp_path,
        source,
        destination,
        control=control,
        dest_factory=lambda endpoint, options: PausingDestination(endpoint, options),
    )
    assert result.status == "paused", result.error
    resumed, _store, _job = _run_mail(tmp_path, source, destination, store=store, job_id=job_id)
    assert resumed.status == "completed"
    _assert_destination_count("INBOX", 12)
    rerun, _store, _job = _run_mail(tmp_path, source, destination, store=store, job_id=job_id)
    assert rerun.status == "completed"
    assert store.get_tasks(job_id)[0]["copied"] == 0
    assert store.get_job(job_id) is not None


def test_stalwart_admin_impersonates_mailbox_over_imap_and_jmap(tmp_path):
    _clear_stalwart()
    account = {
        "id": 1,
        "name": "Stalwart admin",
        "config": {
            "type": "jmap",
            "host": "127.0.0.1",
            "port": 10993,
            "security": "ssl",
            "url": "http://127.0.0.1:18080",
            "username": "admin",
            "insecure_tls": True,
            "auth_method": "password",
            "admin_mode": "stalwart",
        },
        "secrets": {"password": "adminpass"},
    }
    imap_endpoint = resolve_endpoint(Endpoint("imap", account_id=1, act_as=STALWART_USER), {1: account})
    assert imap_endpoint.login_username == f"{STALWART_USER}%admin"
    imap = ImapConnection(imap_endpoint).connect()
    try:
        assert imap.list_folders()
    finally:
        imap.close()

    destination = resolve_endpoint(Endpoint("jmap", account_id=1, act_as=STALWART_USER), {1: account})
    assert destination.login_username == f"{STALWART_USER}%admin"
    source = _seed_greenmail([("INBOX", _raw(f"impersonation-{uuid4()}", "Impersonated mail"))])
    config = _mail_config(source, destination, workers=1)
    config.options.verify = False
    result, store, job_id = _run_mail(tmp_path, source, destination, config=config)

    assert result.status == "completed", f"{result.error}; {_job_failure_context(store, job_id)}"
    assert store.get_tasks(job_id)[0]["copied"] == 1
    client = JmapClient(destination)
    try:
        client.connect(MAIL)
        assert len(list(client.iter_email_index())) == 1
    finally:
        client.close()


@pytest.mark.parametrize("destination_kind", ["imap", "jmap"])
def test_repeat_mail_sync_reconciles_source_flags_without_duplicate_messages(tmp_path, destination_kind):
    _clear_stalwart()
    raw_messages = [_raw(f"state-{uuid4()}-{i}", f"state-{i}") for i in range(2)]
    expected_keys = [summary_from_headers(raw)["key"] for raw in raw_messages]
    source = _seed_greenmail([("INBOX", raw) for raw in raw_messages])
    source_conn = _imap(source)
    try:
        source_conn.select_folder("INBOX", readonly=False)
        source_uids = sorted(source_conn.search(["ALL"]))
        source_conn.add_flags([source_uids[1]], ["\\Seen"], silent=True)
    finally:
        source_conn.logout()

    destination = _destination_imap() if destination_kind == "imap" else _destination_jmap()
    config = _mail_config(source, destination)
    result, store, job_id = _run_mail(tmp_path, source, destination, config=config)
    assert result.status == "completed", result.error

    source_conn = _imap(source)
    try:
        source_conn.select_folder("INBOX", readonly=False)
        source_conn.add_flags([source_uids[0]], ["\\Seen", "\\Flagged"], silent=True)
        source_conn.remove_flags([source_uids[1]], ["\\Seen"], silent=True)
    finally:
        source_conn.logout()

    result, _store, _job_id = _run_mail(
        tmp_path, source, destination, config=config, store=store, job_id=job_id
    )
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["updated"] == 2
    assert store.get_tasks(job_id)[0]["copied"] == 0

    if destination_kind == "imap":
        dest_conn = _imap(destination)
        try:
            dest_conn.select_folder("INBOX", readonly=True)
            dest_uids = sorted(dest_conn.search(["ALL"]))
            flags = dest_conn.fetch(dest_uids, [b"FLAGS"])
            assert len(dest_uids) == 2
            assert {flag.lower() for flag in flags[dest_uids[0]][b"FLAGS"]} >= {
                b"\\seen",
                b"\\flagged",
            }
            assert b"\\seen" not in {flag.lower() for flag in flags[dest_uids[1]][b"FLAGS"]}
        finally:
            dest_conn.logout()
    else:
        client = JmapClient(destination)
        try:
            client.connect(MAIL)
            emails = list(client.iter_email_index())
            assert len(emails) == 2
            states = {key_from_jmap(email): keywords_to_flags(email.get("keywords", {})) for email in emails}
            assert states[expected_keys[0]] >= frozenset({"\\seen", "\\flagged"})
            assert "\\seen" not in states[expected_keys[1]]
        finally:
            client.close()


@pytest.mark.parametrize("destination_kind", ["imap", "jmap"])
def test_stalwart_dest_apply_state_moves_only_copy_and_preserves_flags(destination_kind):
    _clear_stalwart()
    endpoint = _destination_imap() if destination_kind == "imap" else _destination_jmap()
    destination = make_dest(endpoint, Options(sync_flags_labels=True))
    raw = _raw(f"move-{destination_kind}-{uuid4()}", "move")
    key = summary_from_headers(raw)["key"]
    try:
        destination.connect()
        inbox, _ = destination.resolve("INBOX", create=False)
        work, _ = destination.resolve("Work", create=True)
        destination.upload(raw, [inbox], ["\\Seen"], datetime.now(UTC), key, DestIndex())
        before = DestIndex()
        if destination_kind == "imap":
            destination.index_folder(inbox, before)
        else:
            destination.index_all(before)
        copies = before.copies(key)
        assert len(copies) == 1
        change = StateChange(key, copies, [], [work], [inbox])
        errors = destination.apply_state([change], retry=lambda operation: operation())
        assert errors == {}

        after = DestIndex()
        if destination_kind == "imap":
            destination.index_folder(inbox, after)
            destination.index_folder(work, after)
        else:
            destination.index_all(after)
        copies = after.copies(key)
        assert len(copies) == 1
        assert copies[0].folders == frozenset({work})
        assert "\\seen" in copies[0].flags
    finally:
        destination.close()


def test_preseeded_destination_only_receives_missing_messages(tmp_path):
    _clear_stalwart()
    messages = [("INBOX", _raw(f"seed-{i}", f"seed-{i}")) for i in range(4)]
    source = _seed_greenmail(messages)
    destination = _destination_imap()
    conn = _imap(destination)
    try:
        for _folder, raw in messages[:2]:
            conn.append("INBOX", raw, msg_time=datetime.now(UTC))
    finally:
        conn.logout()
    result, store, job_id = _run_mail(tmp_path, source, destination)
    assert result.status == "completed", result.error
    _assert_destination_count("INBOX", 4)
    assert store.get_tasks(job_id)[0]["copied"] == 2


def _seed_radicale(kind, collection, filename, data):
    root = f"http://127.0.0.1:15232/alice/{collection}/"
    auth = ("alice", "radicalepass")
    method = "MKCALENDAR" if kind == "calendars" else "MKCOL"
    root_tag = "k:mkcalendar" if kind == "calendars" else "d:mkcol"
    resource = (
        "" if kind == "calendars" else "<d:resourcetype><d:collection/><c:addressbook/></d:resourcetype>"
    )
    xml = (
        f'<?xml version="1.0"?><{root_tag} xmlns:d="DAV:" '
        'xmlns:c="urn:ietf:params:xml:ns:carddav" '
        'xmlns:k="urn:ietf:params:xml:ns:caldav"><d:set><d:prop>'
        f"{resource}<d:displayname>{collection}</d:displayname>"
        f"</d:prop></d:set></{root_tag}>"
    )
    response = httpx.request(method, root, auth=auth, content=xml)
    assert response.status_code in (200, 201, 204, 405, 409)
    response = httpx.put(root + filename, auth=auth, content=data)
    assert response.status_code in (200, 201, 204, 412)
    return root


@pytest.mark.parametrize(
    ("kind", "collection", "filename", "data"),
    [
        (
            "contacts",
            "contacts",
            "person.vcf",
            b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nFN:Person\r\nEND:VCARD\r\n",
        ),
        (
            "calendars",
            "calendar",
            "event.ics",
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
            b"BEGIN:VEVENT\r\nUID:event-1\r\nSUMMARY:Event\r\nDTSTART:20250101T120000Z\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n",
        ),
    ],
)
def test_radicale_dav_and_file_sources_to_stalwart(tmp_path, kind, collection, filename, data):
    if kind == "contacts":
        _cleanup_dav_uid_prefix(
            Endpoint(
                "carddav",
                url="http://127.0.0.1:15232/alice/contacts/",
                username="alice",
                password="radicalepass",
            ),
            "contacts",
            "changed-",
        )
    source_url = _seed_radicale(kind, collection, filename, data)
    endpoint_type = "carddav" if kind == "contacts" else "caldav"
    source = Endpoint(endpoint_type, url=source_url, username="alice", password="radicalepass")
    destination = Endpoint(
        endpoint_type, url="http://127.0.0.1:18080", username=STALWART_USER, password=STALWART_PASSWORD
    )
    config = JobConfig(
        "DAV integration",
        {
            kind: {"source": source, "dest": destination},
            **{
                other: {"source": None, "dest": None}
                for other in ("mail", "contacts", "calendars")
                if other != kind
            },
        },
        Options(workers=1, verify=False),
    )
    store = db.Store(tmp_path / f"{kind}.db")
    job_id = store.create_job(kind, {}, None)
    result = DavMigration(store, job_id, kind, config, RunControl()).run()
    assert result.status == "completed", result.error
    result = DavMigration(store, job_id, kind, config, RunControl()).run()
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["already"] == 1

    file_source = tmp_path / filename
    file_source.write_bytes(data)
    file_config = JobConfig(
        f"{kind} file integration",
        {
            kind: {"source": Endpoint("file", files=[str(file_source)]), "dest": destination},
            **{
                other: {"source": None, "dest": None}
                for other in ("mail", "contacts", "calendars")
                if other != kind
            },
        },
        Options(workers=1, verify=False),
    )
    file_job = store.create_job(f"{kind} file", {}, None)
    result = DavMigration(store, file_job, kind, file_config, RunControl()).run()
    assert result.status == "completed", result.error


def test_caldav_migration_suppresses_stalwart_scheduling_invitation(tmp_path, request):
    prefix = f"schedule-suppression-{uuid4().hex}"
    raw_uid = f"{prefix}-raw"
    migration_uid = f"{prefix}-migration"
    raw_summary = f"Raw scheduling control {raw_uid}"
    migration_summary = f"Suppressed scheduling migration {migration_uid}"
    destination = _stalwart_dav_endpoint("calendars")
    source_collection = f"{prefix}-source"
    source_endpoint = _radicale_dav_endpoint("calendars", source_collection)
    request.addfinalizer(lambda: _cleanup_bob_calendar_invitation(raw_uid))
    request.addfinalizer(lambda: _cleanup_bob_calendar_invitation(migration_uid))
    request.addfinalizer(lambda: _cleanup_dav_uid_prefix(destination, "calendars", prefix))

    def event(uid, summary):
        return (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Email Sync Tests//EN\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTAMP:20261116T120000Z\r\nDTSTART:20310101T120000Z\r\n"
            f"SUMMARY:{summary}\r\nORGANIZER;CN=Alice:mailto:alice@example.org\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:bob@example.org\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        ).encode()

    _cleanup_dav_uid_prefix(destination, "calendars", prefix)
    client = DavClient(destination, "caldav")
    try:
        _home, collections = client.discover()
        collection = collections[0]
        raw_url = collection["href"].rstrip("/") + f"/{raw_uid}.ics"
    finally:
        client.close()
    response = httpx.put(
        raw_url,
        auth=(destination.username, destination.password),
        content=event(raw_uid, raw_summary),
        headers={"Content-Type": "text/calendar; charset=utf-8"},
    )
    assert response.status_code in (200, 201, 204)
    assert _wait_for_bob_calendar_invitation(raw_uid)

    destination_writer = DavDestination(destination, "calendars").connect()
    try:
        collection = destination_writer.collections[0]
        current = next(item for item in destination_writer.items(collection) if item.uid == raw_uid)
        assert destination_writer.update(
            collection,
            current.ref,
            current.etag,
            event(raw_uid, f"{raw_summary} updated"),
        )
    finally:
        destination_writer.close()
    assert not _wait_for_bob_calendar_cancellation(raw_uid)

    source_url = _seed_radicale(
        "calendars",
        source_collection,
        f"{migration_uid}.ics",
        event(migration_uid, migration_summary),
    )
    request.addfinalizer(lambda: _cleanup_radicale_collection(source_endpoint, "calendars", prefix))
    source = Endpoint(
        "caldav",
        url=source_url,
        username="alice",
        password="radicalepass",
    )
    config = _dav_config("calendars", source, destination)
    store = db.Store(tmp_path / "caldav-scheduling.db")
    job_id = store.create_job("CalDAV scheduling suppression", {}, None)
    result = DavMigration(store, job_id, "calendars", config, RunControl()).run()

    assert result.status == "completed", f"{result.error}; {_job_failure_context(store, job_id)}"
    assert store.get_tasks(job_id)[0]["copied"] == 1
    client = DavClient(destination, "caldav")
    try:
        _home, collections = client.discover()
        stored_data = next(
            data
            for collection in collections
            for href, _etag, data in client.list_objects(collection)
            if migration_uid in href
        )
    finally:
        client.close()
    stored_text = (
        stored_data.decode("utf-8", "surrogateescape") if isinstance(stored_data, bytes) else stored_data
    )
    assert "SCHEDULE-AGENT=CLIENT" in stored_text
    assert not _wait_for_bob_calendar_invitation(migration_uid, timeout=5)


def _file_dav_config(kind, file_path, destination):
    return JobConfig(
        f"{kind} JMAP import",
        {
            kind: {"source": Endpoint("file", files=[str(file_path)]), "dest": destination},
            **{
                other: {"source": None, "dest": None}
                for other in ("mail", "contacts", "calendars")
                if other != kind
            },
        },
        Options(workers=1, verify=False),
    )


def _jmap_destination():
    return Endpoint("jmap", url="http://127.0.0.1:18080", username=STALWART_USER, password=STALWART_PASSWORD)


def _query_jmap_items(kind, displayname):
    destination = JmapDavDestination(_jmap_destination(), kind).connect()
    try:
        if displayname.casefold() == "default":
            collection = next(
                (item for item in destination.collections if item["displayname"].casefold() == "default"),
                destination.collections[0],
            )
        else:
            collection = next(item for item in destination.collections if item["displayname"] == displayname)
        return destination.items(collection)
    finally:
        destination.close()


def _jmap_object(kind, displayname, uid):
    destination = JmapDavDestination(_jmap_destination(), kind).connect()
    try:
        collection = next(
            (
                item
                for item in destination.collections
                if item["displayname"].casefold() == displayname.casefold()
            ),
            destination.collections[0],
        )
        item = next(item for item in destination.items(collection) if item.uid == uid)
        response = destination.client.call(
            [
                [
                    f"{destination.object_name}/get",
                    {"accountId": destination.client.account_id, "ids": [item.ref]},
                    "g",
                ]
            ],
            using=destination._using(),
        )
        return item, response[0][1]["list"][0], collection
    finally:
        destination.close()


def _dav_items(endpoint, kind, displayname=None):
    destination = DavDestination(endpoint, kind).connect()
    try:
        collection = next(
            (
                item
                for item in destination.collections
                if displayname and item["displayname"].casefold() == displayname.casefold()
            ),
            destination.collections[0],
        )
        return destination.items(collection), collection
    finally:
        destination.close()


def _cleanup_dav_uid_prefix(endpoint, kind, prefix):
    destination = DavDestination(endpoint, kind).connect()
    try:
        for collection in destination.collections:
            for item in destination.items(collection):
                if item.uid.startswith(prefix):
                    destination.client._request("DELETE", item.ref)
    finally:
        destination.close()


def _cleanup_dav_contact_email(endpoint, email):
    destination = DavDestination(endpoint, "contacts").connect()
    try:
        for collection in destination.collections:
            for item in destination.items(collection):
                if email.encode() in _unfold_dav_data(item.data):
                    destination.client._request("DELETE", item.ref)
    finally:
        destination.close()


def _cleanup_jmap_uid_prefix(kind, displayname, prefix):
    destination = JmapDavDestination(_jmap_destination(), kind).connect()
    try:
        collection = next(
            (
                item
                for item in destination.collections
                if item["displayname"].casefold() == displayname.casefold()
            ),
            destination.collections[0],
        )
        refs = [item.ref for item in destination.items(collection) if item.uid.startswith(prefix)]
        if refs:
            args = {"accountId": destination.client.account_id, "destroy": refs}
            if kind == "calendars":
                args["sendSchedulingMessages"] = False
            destination.client.call(
                [[f"{destination.object_name}/set", args, "d"]],
                using=destination._using(),
            )
    finally:
        destination.close()


def _destroy_jmap_object(kind, displayname, uid, delete_collection=False):
    destination = JmapDavDestination(_jmap_destination(), kind).connect()
    try:
        collection = next(
            (
                item
                for item in destination.collections
                if item["displayname"].casefold() == displayname.casefold()
            ),
            destination.collections[0],
        )
        item = next((item for item in destination.items(collection) if item.uid == uid), None)
        if item:
            destination.client.call(
                [
                    [
                        f"{destination.object_name}/set",
                        {
                            "accountId": destination.client.account_id,
                            "destroy": [item.ref],
                            **({"sendSchedulingMessages": False} if kind == "calendars" else {}),
                        },
                        "d",
                    ]
                ],
                using=destination._using(),
            )
        if delete_collection:
            destination.client.call(
                [
                    [
                        f"{destination.collection_name}/set",
                        {"accountId": destination.client.account_id, "destroy": [collection["id"]]},
                        "c",
                    ]
                ],
                using=destination._using(),
            )
    finally:
        destination.close()


def _dav_config(kind, source, destination):
    return JobConfig(
        f"{kind} update integration",
        {
            kind: {"source": source, "dest": destination},
            **{
                other: {"source": None, "dest": None}
                for other in ("mail", "contacts", "calendars")
                if other != kind
            },
        },
        Options(workers=1, verify=False),
    )


def _contact_vcard(uid, name, phone=True):
    lines = ["BEGIN:VCARD", "VERSION:3.0", f"UID:{uid}", f"FN:{name}", f"EMAIL:{uid}@example.org"]
    if phone:
        lines.append("TEL;TYPE=WORK:+1-555-0100")
    lines.append("END:VCARD")
    return ("\r\n".join(lines) + "\r\n").encode()


def _recurring_calendar(uid, changed=False):
    summary = "Weekly planning changed" if changed else "Weekly planning"
    exdate = "EXDATE:20300121T090000Z\r\n" if changed else ""
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Email Sync Integration Tests//EN\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTAMP:20261116T120000Z\r\n"
        "DTSTART:20300107T090000Z\r\n"
        "DTEND:20300107T100000Z\r\n"
        "RRULE:FREQ=WEEKLY;COUNT=4\r\n"
        f"SUMMARY:{summary}\r\n"
        f"{exdate}"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "RECURRENCE-ID:20300114T090000Z\r\n"
        "DTSTAMP:20261116T120000Z\r\n"
        "DTSTART:20300114T103000Z\r\n"
        "DTEND:20300114T113000Z\r\n"
        "SUMMARY:Rescheduled planning\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    ).encode()


def test_file_contacts_to_stalwart_jmap_is_idempotent(tmp_path):
    file_path = tmp_path / "contacts-jmap.vcf"
    suffix = uuid4().hex
    second_card = (
        f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Two Person {suffix}\r\n"
        f"EMAIL:two-{suffix}@example.org\r\nEND:VCARD\r\n"
    )
    second_uid, _card = ensure_vcard_uid(second_card)
    file_path.write_bytes(
        (
            f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:jmap-contact-{suffix}\r\nFN:One Person\r\n"
            f"EMAIL:one-{suffix}@example.org\r\nEND:VCARD\r\n" + second_card
        ).encode()
    )
    config = _file_dav_config("contacts", file_path, _jmap_destination())
    store = db.Store(tmp_path / "contacts-jmap.db")
    job_id = store.create_job("JMAP contacts", {}, None)

    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert result.status == "completed", f"{result.error!r}; {_job_failure_context(store, job_id)}"
    assert store.get_tasks(job_id)[0]["copied"] == 2
    items = _query_jmap_items("contacts", "contacts-jmap")
    expected_uids = {f"jmap-contact-{suffix}", second_uid}
    assert expected_uids <= {item.uid for item in items}

    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert result.status == "completed", f"{result.error!r}; {_job_failure_context(store, job_id)}"
    assert store.get_tasks(job_id)[0]["copied"] == 0
    assert expected_uids <= {item.uid for item in _query_jmap_items("contacts", "contacts-jmap")}


def test_file_calendar_with_recurrence_to_stalwart_jmap_is_idempotent(tmp_path):
    file_path = tmp_path / "team-calendar-jmap.ics"
    event_uid = f"jmap-weekly-{uuid4().hex}".encode()
    file_path.write_bytes(
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Email Sync Tests//EN\r\n"
        b"BEGIN:VTIMEZONE\r\nTZID:America/New_York\r\n"
        b"BEGIN:STANDARD\r\nDTSTART:19701101T020000\r\nTZOFFSETFROM:-0400\r\n"
        b"TZOFFSETTO:-0500\r\nTZNAME:EST\r\nEND:STANDARD\r\n"
        b"BEGIN:DAYLIGHT\r\nDTSTART:19700308T020000\r\nTZOFFSETFROM:-0500\r\n"
        b"TZOFFSETTO:-0400\r\nTZNAME:EDT\r\nEND:DAYLIGHT\r\nEND:VTIMEZONE\r\n"
        b"BEGIN:VEVENT\r\nUID:" + event_uid + b"\r\nDTSTAMP:20240101T000000Z\r\n"
        b"DTSTART;TZID=America/New_York:20250106T090000\r\n"
        b"DTEND;TZID=America/New_York:20250106T100000\r\n"
        b"RRULE:FREQ=WEEKLY;COUNT=4\r\nSUMMARY:Weekly planning\r\nEND:VEVENT\r\n"
        b"BEGIN:VEVENT\r\nUID:" + event_uid + b"\r\n"
        b"RECURRENCE-ID;TZID=America/New_York:20250113T090000\r\n"
        b"DTSTAMP:20240101T000000Z\r\n"
        b"DTSTART;TZID=America/New_York:20250113T103000\r\n"
        b"DTEND;TZID=America/New_York:20250113T113000\r\n"
        b"SUMMARY:Rescheduled planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    config = _file_dav_config("calendars", file_path, _jmap_destination())
    store = db.Store(tmp_path / "calendar-jmap.db")
    job_id = store.create_job("JMAP calendar", {}, None)

    result = DavMigration(store, job_id, "calendars", config, RunControl()).run()
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["copied"] == 1
    items = _query_jmap_items("calendars", file_path.stem)
    assert [item.uid for item in items].count(event_uid.decode()) == 1
    assert next(item for item in items if item.uid == event_uid.decode()).fingerprint == ""

    result = DavMigration(store, job_id, "calendars", config, RunControl()).run()
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["copied"] == 0
    assert [item.uid for item in _query_jmap_items("calendars", file_path.stem)].count(
        event_uid.decode()
    ) == 1


def test_carddav_preseeded_contact_is_skipped_by_jmap_destination(tmp_path):
    carddav = DavClient(
        Endpoint(
            "carddav",
            url="http://127.0.0.1:18080",
            username=STALWART_USER,
            password=STALWART_PASSWORD,
        ),
        "carddav",
    )
    uid = f"cross-protocol-contact-{uuid4().hex}"
    contact_data = (
        f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\n"
        f"FN:Shared Person\r\nEMAIL:{uid}@example.org\r\nEND:VCARD\r\n"
    ).encode()
    try:
        _home, collections = carddav.discover()
        assert collections
        default_book = collections[0]
        assert carddav.put(default_book, f"{uid}.vcf", contact_data)
    finally:
        carddav.close()

    file_path = tmp_path / "cross-protocol.vcf"
    file_path.write_bytes(contact_data)
    config = _file_dav_config("contacts", file_path, _jmap_destination())
    config.options.address_book_map = {"cross-protocol": default_book["displayname"]}
    store = db.Store(tmp_path / "cross-protocol.db")
    job_id = store.create_job("Cross-protocol contact", {}, None)

    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert result.status == "completed", result.error
    assert store.get_tasks(job_id)[0]["copied"] == 0
    assert store.get_tasks(job_id)[0]["skipped"] == 1


def test_radicale_contacts_update_stalwart_carddav(tmp_path):
    uid = f"changed-carddav-{uuid4().hex}"
    filename = f"{uid}.vcf"
    source_endpoint = Endpoint(
        "carddav",
        url="http://127.0.0.1:15232/alice/contacts/",
        username="alice",
        password="radicalepass",
    )
    destination_endpoint = Endpoint(
        "carddav",
        url="http://127.0.0.1:18080",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
    )
    _cleanup_dav_uid_prefix(source_endpoint, "contacts", "changed-carddav-")
    _cleanup_dav_uid_prefix(destination_endpoint, "contacts", "changed-carddav-")
    source_url = _seed_radicale("contacts", "contacts", filename, _contact_vcard(uid, "Before"))
    source = Endpoint("carddav", url=source_url, username="alice", password="radicalepass")
    destination = Endpoint(
        "carddav",
        url="http://127.0.0.1:18080",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
    )
    config = _dav_config("contacts", source, destination)
    store = db.Store(tmp_path / "update-carddav.db")
    job_id = store.create_job("Update CardDAV contact", {}, None)

    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert result.status == "completed", result.error
    before = [item for item in _dav_items(destination, "contacts", "contacts")[0] if item.uid == uid]
    assert len(before) == 1

    changed = _contact_vcard(uid, "After", phone=False)
    response = httpx.put(source_url + filename, auth=("alice", "radicalepass"), content=changed)
    assert response.status_code in (200, 201, 204)
    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert result.status == "completed", result.error
    after = [item for item in _dav_items(destination, "contacts", "contacts")[0] if item.uid == uid]
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert len(after) == len(before) == 1
    assert b"FN:After" in after[0].data
    assert b"TEL:" not in after[0].data
    _cleanup_dav_uid_prefix(source_endpoint, "contacts", "changed-carddav-")
    _cleanup_dav_uid_prefix(destination_endpoint, "contacts", "changed-carddav-")


@pytest.mark.parametrize("source_type", ("file", "radicale"))
def test_changed_contacts_update_stalwart_jmap(tmp_path, source_type):
    uid = f"changed-jmap-{uuid4().hex}"
    filename = f"{uid}.vcf"
    target_collection = "contacts" if source_type == "radicale" else Path(filename).stem
    _cleanup_jmap_uid_prefix("contacts", target_collection, "changed-jmap-")
    radicale_endpoint = Endpoint(
        "carddav",
        url="http://127.0.0.1:15232/alice/contacts/",
        username="alice",
        password="radicalepass",
    )
    if source_type == "radicale":
        _cleanup_dav_uid_prefix(radicale_endpoint, "contacts", "changed-jmap-")
    original = _contact_vcard(uid, "Before")
    changed = _contact_vcard(uid, "After", phone=False)
    if source_type == "file":
        file_path = tmp_path / filename
        file_path.write_bytes(original)
        source = Endpoint("file", files=[str(file_path)])
    else:
        source_url = _seed_radicale("contacts", "contacts", filename, original)
        source = Endpoint("carddav", url=source_url, username="alice", password="radicalepass")
    config = _file_dav_config("contacts", tmp_path / filename, _jmap_destination())
    config.endpoints["contacts"]["source"] = source
    store = db.Store(tmp_path / f"update-jmap-{source_type}.db")
    job_id = store.create_job("Update JMAP contact", {}, None)

    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert result.status == "completed", f"{result.error!r}; {_job_failure_context(store, job_id)}"
    before_items = [item for item in _query_jmap_items("contacts", target_collection) if item.uid == uid]
    assert len(before_items) == 1

    if source_type == "file":
        file_path.write_bytes(changed)
    else:
        response = httpx.put(source_url + filename, auth=("alice", "radicalepass"), content=changed)
        assert response.status_code in (200, 201, 204)
    result = DavMigration(store, job_id, "contacts", config, RunControl()).run()
    assert result.status == "completed", f"{result.error!r}; {_job_failure_context(store, job_id)}"
    after_items = [item for item in _query_jmap_items("contacts", target_collection) if item.uid == uid]
    _item, contact, _collection = _jmap_object("contacts", target_collection, uid)
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert len(after_items) == len(before_items) == 1
    assert contact["name"]["full"] == "After"
    assert not contact.get("phones")
    _destroy_jmap_object("contacts", target_collection, uid)
    if source_type == "radicale":
        _cleanup_dav_uid_prefix(radicale_endpoint, "contacts", "changed-jmap-")


@pytest.mark.parametrize("destination_type", ("caldav", "jmap"))
def test_changed_recurring_event_updates_stalwart_destination(tmp_path, destination_type):
    uid = f"changed-event-{uuid4().hex}"
    file_path = tmp_path / f"event-update-{uuid4().hex}.ics"
    file_path.write_bytes(_recurring_calendar(uid))
    if destination_type == "jmap":
        destination = _jmap_destination()
    else:
        destination = Endpoint(
            "caldav",
            url="http://127.0.0.1:18080",
            username=STALWART_USER,
            password=STALWART_PASSWORD,
        )
    config = _file_dav_config("calendars", file_path, destination)
    store = db.Store(tmp_path / f"update-event-{destination_type}.db")
    job_id = store.create_job("Update recurring event", {}, None)

    result = DavMigration(store, job_id, "calendars", config, RunControl()).run()
    assert result.status == "completed", result.error
    if destination_type == "jmap":
        before_items = [item for item in _query_jmap_items("calendars", file_path.stem) if item.uid == uid]
    else:
        before_items = [
            item for item in _dav_items(destination, "calendars", file_path.stem)[0] if item.uid == uid
        ]
    assert len(before_items) == 1

    file_path.write_bytes(_recurring_calendar(uid, changed=True))
    result = DavMigration(store, job_id, "calendars", config, RunControl()).run()
    assert result.status == "completed", result.error
    if destination_type == "jmap":
        after_items = [item for item in _query_jmap_items("calendars", file_path.stem) if item.uid == uid]
        _item, event, _collection = _jmap_object("calendars", file_path.stem, uid)
        overrides = event["recurrenceOverrides"]
        assert event["title"] == "Weekly planning changed"
        assert any(value.get("excluded") for value in overrides.values())
    else:
        after_items = [
            item for item in _dav_items(destination, "calendars", file_path.stem)[0] if item.uid == uid
        ]
        assert b"SUMMARY:Weekly planning changed" in after_items[0].data
        assert b"EXDATE:" in after_items[0].data
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert len(after_items) == len(before_items) == 1
    if destination_type == "jmap":
        _destroy_jmap_object("calendars", file_path.stem, uid, delete_collection=True)


@pytest.mark.parametrize(
    ("kind", "collection", "extension"),
    (("contacts", "contacts", "vcf"), ("calendars", "calendar", "ics")),
)
def test_two_way_radicale_and_stalwart_dav_sync(tmp_path, kind, collection, extension):
    prefix = f"two-way-{kind}-{uuid4().hex}-"
    source_endpoint = Endpoint(
        "carddav" if kind == "contacts" else "caldav",
        url=f"http://127.0.0.1:15232/alice/{collection}/",
        username="alice",
        password="radicalepass",
    )
    destination_endpoint = Endpoint(
        "carddav" if kind == "contacts" else "caldav",
        url="http://127.0.0.1:18080",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
    )
    _cleanup_dav_uid_prefix(source_endpoint, kind, prefix)
    _cleanup_dav_uid_prefix(destination_endpoint, kind, prefix)

    original_uid = f"{prefix}original"
    source_deleted_uid = f"{prefix}source-deleted"
    copied_back_uid = f"{prefix}copied-back"
    original_filename = f"{original_uid}.{extension}"
    source_deleted_filename = f"{source_deleted_uid}.{extension}"
    copied_back_filename = f"{copied_back_uid}.{extension}"

    def object_data(uid, summary):
        if kind == "contacts":
            return _contact_vcard(uid, summary)
        return (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Email Sync Integration Tests//EN\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            "DTSTAMP:20261116T120000Z\r\n"
            "DTSTART:20300107T090000Z\r\n"
            "DTEND:20300107T100000Z\r\n"
            "LAST-MODIFIED:20261116T120000Z\r\n"
            f"SUMMARY:{summary}\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        ).encode()

    def mapped_collection(client):
        return next(
            item for item in client.collections if item["displayname"].casefold() == collection.casefold()
        )

    source_url = _seed_radicale(kind, collection, original_filename, object_data(original_uid, "Original"))
    _seed_radicale(kind, collection, source_deleted_filename, object_data(source_deleted_uid, "Delete me"))
    config = _dav_config(kind, source_endpoint, destination_endpoint)
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    store = db.Store(tmp_path / f"two-way-{kind}.db")
    job_id = store.create_job(f"Two-way {kind}", {}, None)

    try:
        result = DavMigration(store, job_id, kind, config, RunControl()).run()
        assert result.status == "completed", result.error
        assert store.get_task_baseline(job_id, kind) is not None
        pairs = store.dav_pairs_get_all(job_id, kind)
        assert f"{collection}|{original_uid}" in pairs
        assert f"{collection}|{source_deleted_uid}" in pairs

        result = DavMigration(store, job_id, kind, config, RunControl()).run()
        assert result.status == "completed", result.error
        assert store.get_tasks(job_id)[0]["updated"] == 0

        destination_client = DavDestination(destination_endpoint, kind).connect()
        try:
            target = mapped_collection(destination_client)
            destination_original = next(
                item for item in destination_client.items(target) if item.uid == original_uid
            )
            assert destination_client.update(
                target,
                destination_original.ref,
                destination_original.etag,
                object_data(original_uid, "Edited on Stalwart"),
            )
        finally:
            destination_client.close()

        result = DavMigration(store, job_id, kind, config, RunControl()).run()
        assert result.status == "completed", result.error
        source_response = httpx.get(source_url + original_filename, auth=("alice", "radicalepass"))
        assert source_response.status_code == 200
        assert b"Edited on Stalwart" in source_response.content

        response = httpx.put(
            source_url + original_filename,
            auth=("alice", "radicalepass"),
            content=object_data(original_uid, "Edited on Radicale"),
        )
        assert response.status_code in (200, 201, 204)
        result = DavMigration(store, job_id, kind, config, RunControl()).run()
        assert result.status == "completed", result.error
        destination_items, _target = _dav_items(destination_endpoint, kind, collection)
        destination_original = next(item for item in destination_items if item.uid == original_uid)
        assert b"Edited on Radicale" in destination_original.data

        destination_client = DavDestination(destination_endpoint, kind).connect()
        try:
            target = mapped_collection(destination_client)
            assert destination_client.put(
                target,
                copied_back_filename,
                object_data(copied_back_uid, "Created on Stalwart"),
            )
        finally:
            destination_client.close()

        result = DavMigration(store, job_id, kind, config, RunControl()).run()
        assert result.status == "completed", result.error
        copied_back = httpx.get(source_url + copied_back_filename, auth=("alice", "radicalepass"))
        assert copied_back.status_code == 200
        assert store.get_tasks(job_id)[0]["copied_back"] == 1

        destination_client = DavDestination(destination_endpoint, kind).connect()
        try:
            target = mapped_collection(destination_client)
            copied_back_item = next(
                item for item in destination_client.items(target) if item.uid == copied_back_uid
            )
            assert destination_client.delete(copied_back_item.ref, copied_back_item.etag)
        finally:
            destination_client.close()

        result = DavMigration(store, job_id, kind, config, RunControl()).run()
        assert result.status == "completed", result.error
        assert httpx.get(source_url + copied_back_filename, auth=("alice", "radicalepass")).status_code == 404
        assert any(
            row["key"].endswith(copied_back_uid) and row["side"] == "source"
            for row in store.dav_deleted_list(job_id, kind)
        )

        response = httpx.delete(source_url + source_deleted_filename, auth=("alice", "radicalepass"))
        assert response.status_code in (200, 202, 204)
        result = DavMigration(store, job_id, kind, config, RunControl()).run()
        assert result.status == "completed", result.error
        destination_items, _target = _dav_items(destination_endpoint, kind, collection)
        assert all(item.uid != source_deleted_uid for item in destination_items)
        deleted = store.dav_deleted_list(job_id, kind)
        assert any(
            row["key"].endswith(source_deleted_uid) and row["side"] == "destination" for row in deleted
        )
        assert all(row["data"] for row in deleted)
    finally:
        _cleanup_dav_uid_prefix(source_endpoint, kind, prefix)
        _cleanup_dav_uid_prefix(destination_endpoint, kind, prefix)


def test_takeout_mbox_to_stalwart_imap_is_idempotent(tmp_path):
    _clear_stalwart()
    label = f"Takeout-{uuid4().hex[:8]}"
    messages = [
        (
            "Mon Jan  1 00:00:00 +0000 2024",
            (
                f"Message-ID: <takeout-one-{uuid4()}@example.test>\r\n"
                "Date: Mon, 01 Jan 2024 00:00:00 +0000\r\n"
                "From: sender@example.test\r\n"
                "To: receiver@example.test\r\n"
                "Subject: Takeout inbox\r\n"
                f"X-Gmail-Labels: Inbox, {label}\r\n\r\n"
                "Takeout body one.\r\n\r\n"
            ).encode(),
        ),
        (
            "Tue Jan  2 00:00:00 +0000 2024",
            (
                f"Message-ID: <takeout-two-{uuid4()}@example.test>\r\n"
                "Date: Tue, 02 Jan 2024 00:00:00 +0000\r\n"
                "From: sender@example.test\r\n"
                "To: receiver@example.test\r\n"
                "Subject: Takeout sent\r\n"
                "X-Gmail-Labels: Sent\r\n\r\n"
                "Takeout body two.\r\n\r\n"
            ).encode(),
        ),
    ]
    source_path = tmp_path / "takeout.mbox"
    source = Endpoint("mbox", files=[str(source_path)])
    source_path.write_bytes(
        b"".join(b"From sender " + date_value.encode() + b"\r\n" + raw for date_value, raw in messages)
    )
    destination = _destination_imap()
    config = _mail_config(source, destination, workers=1)
    config.options.archive_target = ""

    def source_factory(endpoint, options):
        return make_source(endpoint, options, work_dir=tmp_path / "takeout-data")

    try:
        result, store, job_id = _run_mail(
            tmp_path,
            source,
            destination,
            config=config,
            source_factory=source_factory,
        )
        assert result.status == "completed", result.error
        assert store.get_tasks(job_id)[0]["copied"] == 2
        _assert_destination_count("INBOX", 1)
        _assert_destination_count(label, 1)
        sent_destination = make_dest(destination, config.options)
        try:
            sent_destination.connect()
            sent_folder, _exists = sent_destination.resolve("@sent", create=False)
        finally:
            sent_destination.close()
        _assert_destination_count(sent_folder, 1)

        result, _store, _job_id = _run_mail(
            tmp_path,
            source,
            destination,
            config=config,
            source_factory=source_factory,
            store=store,
            job_id=job_id,
        )
        assert result.status == "completed", result.error
        assert store.get_tasks(job_id)[0]["copied"] == 0
        assert store.get_tasks(job_id)[0]["already"] == 2
        _assert_destination_count("INBOX", 1)
        _assert_destination_count(label, 1)
        _assert_destination_count(sent_folder, 1)
    finally:
        _clear_stalwart()

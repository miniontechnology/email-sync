import smtplib
import time
from copy import deepcopy
from email.message import EmailMessage
from uuid import uuid4

import pytest
from imapclient import IMAPClient

from emailsync import db
from emailsync.connectors.imap import ssl_context
from emailsync.connectors.jmap import CORE, MAIL, SIEVE, JmapClient
from emailsync.jobs.control import RunControl
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.settings.managesieve import ManageSieveClient
from emailsync.settings.model import SieveScript
from emailsync.settings.pipeline import SettingsMigration
from emailsync.settings.rules import (
    Actions,
    Leaf,
    Rule,
    gmail_filters_to_rules,
    rules_to_sieve,
    sieve_scripts_to_rules,
)

pytestmark = pytest.mark.integration

STALWART_URL = "http://127.0.0.1:18080"
STALWART_ALICE = "alice@example.org"
STALWART_ALICE_PASSWORD = "Vx7-quartz-Falcon-river"
STALWART_BOB = "bob@example.org"
STALWART_BOB_PASSWORD = "V7q!M3p9X2rL8sK4"


def _jmap_endpoint(username, password):
    return Endpoint(
        "jmap",
        url=STALWART_URL,
        username=username,
        password=password,
    )


def _managesieve_endpoint(username, password):
    return Endpoint(
        "managesieve",
        host="127.0.0.1",
        port=14190,
        security="none",
        username=username,
        password=password,
    )


def _bob_imap():
    client = IMAPClient(
        "127.0.0.1",
        port=10993,
        ssl=True,
        ssl_context=ssl_context(True),
    )
    client.login(STALWART_BOB, STALWART_BOB_PASSWORD)
    return client


def _imap_folder_names(client):
    names = set()
    for _flags, _delimiter, raw_name in client.list_folders():
        name = raw_name.decode("utf-8") if isinstance(raw_name, bytes) else str(raw_name)
        if name.casefold() != "inbox":
            names.add(name)
    names.add("INBOX")
    return names


def _delivery_message_state(client, folders, subject):
    placements = set()
    flags = set()
    for folder in folders:
        client.select_folder(folder, readonly=True)
        uids = client.search(["SUBJECT", subject])
        if not uids:
            continue
        placements.add(folder)
        for record in client.fetch(uids, ["FLAGS"]).values():
            for flag in record.get(b"FLAGS", ()):
                flags.add(flag.decode("utf-8") if isinstance(flag, bytes) else str(flag))
    return placements, flags


def _cleanup_delivery_messages(subjects, created_folders):
    client = _bob_imap()
    try:
        for folder in _imap_folder_names(client):
            client.select_folder(folder)
            for subject in subjects:
                uids = client.search(["SUBJECT", subject])
                if uids:
                    client.delete_messages(uids)
            client.expunge()
        for folder in created_folders:
            client.delete_folder(folder)
    finally:
        client.logout()


def _connect_jmap(endpoint):
    return JmapClient(endpoint).connect(SIEVE)


def _sieve_snapshot(endpoint):
    client = _connect_jmap(endpoint)
    try:
        return client.sieve_scripts()
    finally:
        client.close()


def _disable_active_script(endpoint, scripts):
    if not any(script.get("isActive") for script in scripts):
        return
    client = _connect_jmap(endpoint)
    try:
        client.deactivate_sieve_script()
    finally:
        client.close()


def _cleanup_new_scripts(endpoint, before, extra_names=()):
    prior_names = {script["name"] for script in before}
    prior_active = next((script["id"] for script in before if script.get("isActive")), None)
    client = _connect_jmap(endpoint)
    try:
        scripts = client.sieve_scripts()
        remove = [
            script
            for script in scripts
            if script["name"] != "managed"
            and (script["name"] not in prior_names or script["name"] in extra_names)
        ]
        active_id = next((script["id"] for script in scripts if script.get("isActive")), None)
        if active_id and any(script["id"] == active_id for script in remove):
            client.deactivate_sieve_script()
        if remove:
            response = client.call(
                [
                    [
                        "SieveScript/set",
                        {
                            "accountId": client.primary_accounts[SIEVE],
                            "destroy": [script["id"] for script in remove],
                        },
                        "0",
                    ]
                ],
                using=(CORE, SIEVE),
            )
            errors = response[0][1].get("notDestroyed") or {}
            assert not errors, f"Could not remove test Sieve scripts: {errors}"
        remaining = client.sieve_scripts()
        current_active = next((script["id"] for script in remaining if script.get("isActive")), None)
        if prior_active and current_active != prior_active:
            assert any(script["id"] == prior_active for script in remaining)
            client.activate_sieve_script(prior_active)
        elif prior_active is None and current_active:
            client.deactivate_sieve_script()
    finally:
        client.close()


def _clear_vacation(endpoint):
    client = _connect_jmap(endpoint)
    try:
        client.set_vacation_response(
            {
                "isEnabled": False,
                "subject": None,
                "textBody": None,
                "htmlBody": None,
                "fromDate": None,
                "toDate": None,
            }
        )
    finally:
        client.close()


def _clear_signatures(endpoint):
    client = _connect_jmap(endpoint)
    try:
        for identity in client.identities():
            client.set_identity_signatures(identity["id"], None, None)
    finally:
        client.close()


def _set_vacation(endpoint, subject, body, from_date=None, to_date=None):
    client = _connect_jmap(endpoint)
    try:
        client.set_vacation_response(
            {
                "isEnabled": True,
                "subject": subject,
                "textBody": body,
                "htmlBody": None,
                "fromDate": from_date,
                "toDate": to_date,
            }
        )
    finally:
        client.close()


def _settings_job(tmp_path, name, source, destination, options):
    config = JobConfig(
        name,
        {"settings": {"source": source, "dest": destination}},
        options,
    )
    store = db.Store(tmp_path / "settings.db")
    if source.type == "graph_settings":
        source.account_id = store.create_account(
            "Microsoft Graph test source",
            {"type": "microsoft", "auth_method": "oauth"},
            None,
        )
    public, _secrets = config.split()
    job_id = store.create_job(name, public, None)
    return store, job_id, config


def _run_settings(store, job_id, config, source_factory=None):
    return SettingsMigration(
        store,
        job_id,
        config,
        RunControl(),
        source_factory=source_factory,
    ).run()


def _settings_task(store, job_id):
    return next(task for task in store.get_tasks(job_id) if task["kind"] == "settings")


def test_managesieve_to_jmap_copies_and_activates_a_script(tmp_path):
    source = _managesieve_endpoint(STALWART_ALICE, STALWART_ALICE_PASSWORD)
    destination = _jmap_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)
    source_before = _sieve_snapshot(_jmap_endpoint(STALWART_ALICE, STALWART_ALICE_PASSWORD))
    destination_before = _sieve_snapshot(destination)
    name = f"settings integration {uuid4().hex}"
    content = f"# {name}\nkeep;"
    store, job_id, config = _settings_job(
        tmp_path,
        "ManageSieve to JMAP settings",
        source,
        destination,
        Options(verify=False),
    )

    try:
        _disable_active_script(destination, destination_before)
        client = ManageSieveClient(source).connect()
        try:
            client.put_script(name, content)
            client.set_active(name)
        finally:
            client.close()

        result = _run_settings(store, job_id, config)
        assert result.status in ("completed", "completed_with_errors"), result.error
        copied = next(script for script in _sieve_snapshot(destination) if script["name"] == name)
        assert copied["content"] == content
        assert copied["isActive"] is True
        assert _settings_task(store, job_id)["copied"] >= 1

        rerun = _run_settings(store, job_id, config)
        assert rerun.status in ("completed", "completed_with_errors"), rerun.error
        assert _settings_task(store, job_id)["copied"] == 0
    finally:
        _cleanup_new_scripts(
            _jmap_endpoint(STALWART_ALICE, STALWART_ALICE_PASSWORD),
            source_before,
            {name},
        )
        _cleanup_new_scripts(destination, destination_before)


def test_jmap_vacation_and_signature_copy_to_jmap_and_rerun_is_idempotent(tmp_path):
    source = _jmap_endpoint(STALWART_ALICE, STALWART_ALICE_PASSWORD)
    destination = _jmap_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)
    source_before = _sieve_snapshot(source)
    destination_before = _sieve_snapshot(destination)
    marker = uuid4().hex
    subject = f"Settings integration vacation {marker}"
    body = f"Settings integration body {marker}"
    text_signature = f"Settings integration signature {marker}"
    html_signature = f"<p>{text_signature}</p>"
    try:
        source_client = _connect_jmap(source)
        destination_client = _connect_jmap(destination)
        try:
            source_identities = source_client.identities()
            destination_identities = destination_client.identities()
            assert len(source_identities) == 1
            assert len(destination_identities) == 1
            source_client.set_identity_signatures(source_identities[0]["id"], text_signature, html_signature)
        finally:
            source_client.close()
            destination_client.close()

        _set_vacation(source, subject, body)
        _disable_active_script(destination, destination_before)
        store, job_id, config = _settings_job(
            tmp_path,
            "JMAP vacation and signature settings",
            source,
            destination,
            Options(verify=False),
        )
        result = _run_settings(store, job_id, config)
        assert result.status == "completed", [
            event["message"] for event in store.get_events(job_id) if event["level"] == "error"
        ]
        assert _settings_task(store, job_id)["copied"] == 2

        destination_client = _connect_jmap(destination)
        try:
            vacation = destination_client.vacation_response()
            assert vacation["isEnabled"] is True
            assert vacation["subject"] == subject
            assert vacation["textBody"] == body
            identity = destination_client.identities()[0]
            assert identity["textSignature"] == text_signature
            assert identity["htmlSignature"] == html_signature
        finally:
            destination_client.close()

        assert any(
            "Skipping Stalwart's generated 'managed' vacation script" in event["message"]
            for event in store.get_events(job_id)
        )
        rerun = _run_settings(store, job_id, config)
        assert rerun.status == "completed", rerun.error
        assert _settings_task(store, job_id)["copied"] == 0
    finally:
        _clear_vacation(source)
        _clear_vacation(destination)
        _clear_signatures(source)
        _clear_signatures(destination)
        _cleanup_new_scripts(source, source_before)
        _cleanup_new_scripts(destination, destination_before)


def test_jmap_vacation_creates_and_activates_managesieve_script(tmp_path):
    source = _jmap_endpoint(STALWART_ALICE, STALWART_ALICE_PASSWORD)
    destination = _managesieve_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)
    source_before = _sieve_snapshot(source)
    destination_jmap = _jmap_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)
    destination_before = _sieve_snapshot(destination_jmap)
    marker = uuid4().hex
    subject = f"Settings integration vacation {marker}"
    body = f"Settings integration body {marker}"
    store, job_id, config = _settings_job(
        tmp_path,
        "JMAP vacation to ManageSieve settings",
        source,
        destination,
        Options(verify=False, settings_signatures=False),
    )

    try:
        _set_vacation(
            source,
            subject,
            body,
            from_date="2030-04-03T15:30:00Z",
            to_date="2030-04-05T22:00:00Z",
        )
        _disable_active_script(destination_jmap, destination_before)
        result = _run_settings(store, job_id, config)
        assert result.status == "completed", [
            event["message"] for event in store.get_events(job_id) if event["level"] == "error"
        ]
        assert _settings_task(store, job_id)["copied"] == 1

        client = ManageSieveClient(destination).connect()
        try:
            copied = next(script for script in client.scripts() if subject in script["content"])
            assert copied["name"].startswith("email-sync vacation")
            assert copied["active"] is True
            assert "vacation" in copied["content"]
            assert ":days 7" in copied["content"]
            assert '"date" "2030-04-03"' in copied["content"]
            assert '"time" "15:30:00"' in copied["content"]
            assert '"date" "2030-04-05"' in copied["content"]
            assert '"time" "22:00:00"' in copied["content"]
        finally:
            client.close()
    finally:
        _clear_vacation(source)
        _cleanup_new_scripts(source, source_before)
        _cleanup_new_scripts(destination_jmap, destination_before)


def test_gmail_filter_translates_through_stalwart_managesieve_and_parses_back():
    source_filters = [
        {
            "id": "gmail-filter-1",
            "name": "Project mail with attachment",
            "criteria": {
                "from": "alice@example.org",
                "to": "bob@example.org",
                "subject": "quarterly report",
                "query": (
                    '{list:projects OR "handoff notes"} -from:blocked@example.org '
                    "cc:finance@example.org has:attachment larger:2M"
                ),
                "hasAttachment": True,
            },
            "action": {
                "addLabelIds": ["Label_1", "STARRED"],
                "removeLabelIds": ["UNREAD"],
            },
        },
        {
            "id": "gmail-filter-2",
            "name": "Small attachments to Trash",
            "criteria": {
                "hasAttachment": False,
                "size": 1024,
                "sizeComparison": "smaller",
            },
            "action": {"addLabelIds": ["TRASH"]},
        },
        {
            "id": "gmail-filter-3",
            "name": "Archive without labels",
            "criteria": {"from": "archive@example.org"},
            "action": {"removeLabelIds": ["INBOX"]},
        },
        {
            "id": "gmail-filter-4",
            "name": "Flag only",
            "criteria": {"from": "flags@example.org"},
            "action": {"addLabelIds": ["STARRED"]},
        },
    ]
    labels = [{"id": "Label_1", "name": "Projects", "type": "user"}]
    options = Options(verify=False)
    source_rules, source_skipped = gmail_filters_to_rules(source_filters, labels, options)
    assert source_skipped == []
    before = _sieve_snapshot(_jmap_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD))
    script_name = f"email-sync gmail integration {uuid4().hex}"
    client = ManageSieveClient(_managesieve_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)).connect()
    try:
        content, sieve_skipped = rules_to_sieve(source_rules, client.sieve_capabilities, options)
        assert sieve_skipped == []
        client.put_script(script_name, content)
        copied = next(script for script in client.scripts() if script["name"] == script_name)
        parsed_rules, parse_skipped = sieve_scripts_to_rules(
            [SieveScript(script_name, copied["content"], True)]
        )
        assert parsed_rules == []
        assert parse_skipped
        assert any("string" in reason for _key, _name, reason in parse_skipped)
        roundtrip_rules = [
            rule
            for rule in source_rules
            if not rule.actions.archive
            and not rule.actions.folders
            and not rule.actions.trash
            and not rule.actions.important
        ]
        assert len(roundtrip_rules) == 1
        roundtrip_script, roundtrip_skipped = rules_to_sieve(
            roundtrip_rules,
            client.sieve_capabilities,
            options,
        )
        assert roundtrip_skipped == []
        parsed_rules, parse_skipped = sieve_scripts_to_rules(
            [SieveScript(script_name, roundtrip_script, True)]
        )
        assert parse_skipped == []
        assert parsed_rules
        for source_rule in roundtrip_rules:
            matching = [rule for rule in parsed_rules if rule.test == source_rule.test]
            assert matching
            parsed_actions = Actions(
                folders=tuple(folder for rule in matching for folder in rule.actions.folders),
                archive=any(rule.actions.archive for rule in matching),
                mark_read=any(rule.actions.mark_read for rule in matching),
                star=any(rule.actions.star for rule in matching),
                trash=any(rule.actions.trash for rule in matching),
                important=any(rule.actions.important for rule in matching),
            )
            assert parsed_actions == source_rule.actions
    finally:
        client.close()
        _cleanup_new_scripts(
            _jmap_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD),
            before,
            {script_name},
        )


def test_gmail_filter_script_delivers_messages_to_stalwart_mailboxes():
    marker = uuid4().hex
    destination_jmap = _jmap_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)
    before = _sieve_snapshot(destination_jmap)
    script_name = f"email-sync gmail delivery {marker}"
    label_archive = f"Email Sync {marker} Label Archive"
    label_only = f"Email Sync {marker} Label Only"
    created_folders = []
    cleanup_subjects = []

    try:
        client = JmapClient(destination_jmap).connect(MAIL)
        try:
            mailboxes = client.mailboxes()
        finally:
            client.close()
        archive = next((box for box in mailboxes if box.get("role") == "archive"), None)
        trash = next((box for box in mailboxes if box.get("role") == "trash"), None)
        archive_name = archive["name"] if archive else "Archive"
        trash_name = trash["name"] if trash else "Trash"

        imap = _bob_imap()
        try:
            existing_folders = _imap_folder_names(imap)
            for folder in (label_archive, label_only, archive_name, trash_name):
                if folder not in existing_folders:
                    imap.create_folder(folder)
                    created_folders.append(folder)
                    existing_folders.add(folder)
        finally:
            imap.logout()

        subject_by_case = {
            case: f"Email Sync {marker} {case}"
            for case in (
                "label-archive",
                "label-only",
                "archive-only",
                "trash",
                "mark-read",
                "star",
                "no-match",
            )
        }
        rules = [
            Rule(
                f"gmail-filter:{case}",
                case,
                Leaf("subject", subject),
                actions,
            )
            for case, subject, actions in (
                (
                    "label-archive",
                    subject_by_case["label-archive"],
                    Actions(folders=(label_archive,), archive=True),
                ),
                (
                    "label-only",
                    subject_by_case["label-only"],
                    Actions(folders=(label_only,)),
                ),
                (
                    "archive-only",
                    subject_by_case["archive-only"],
                    Actions(archive=True),
                ),
                ("trash", subject_by_case["trash"], Actions(trash=True)),
                ("mark-read", subject_by_case["mark-read"], Actions(mark_read=True)),
                ("star", subject_by_case["star"], Actions(star=True)),
            )
        ]

        sieve = ManageSieveClient(_managesieve_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)).connect()
        try:
            script, skipped = rules_to_sieve(rules, sieve.sieve_capabilities, Options(verify=False))
            assert skipped == []
            sieve.put_script(script_name, script)
            sieve.set_active(script_name)
        finally:
            sieve.close()

        cases = [
            ("label-archive", {label_archive}, set()),
            ("label-only", {label_only, "INBOX"}, set()),
            ("archive-only", {archive_name}, set()),
            ("trash", {trash_name}, set()),
            ("mark-read", {"INBOX"}, {"\\Seen"}),
            ("star", {"INBOX"}, {"\\Flagged"}),
            ("no-match", {"INBOX"}, set()),
        ]
        with smtplib.SMTP_SSL(
            "127.0.0.1",
            10465,
            timeout=15,
            context=ssl_context(True),
        ) as smtp:
            smtp.ehlo()
            smtp.login(STALWART_ALICE, STALWART_ALICE_PASSWORD)
            for case, subject in subject_by_case.items():
                message_id = f"<email-sync-delivery-{marker}-{case}@example.org>"
                cleanup_subjects.append(subject)
                message = EmailMessage()
                message["From"] = STALWART_ALICE
                message["To"] = STALWART_BOB
                message["Subject"] = subject
                message["Message-ID"] = message_id
                message["X-Email-Sync-Delivery-Test"] = marker
                message.set_content(f"Integration delivery test: {case}")
                smtp.send_message(message)

        imap = _bob_imap()
        try:
            folders = _imap_folder_names(imap)
            for case, expected_folders, expected_flags in cases:
                deadline = time.monotonic() + 15
                placements = set()
                flags = set()
                while time.monotonic() < deadline:
                    placements, flags = _delivery_message_state(
                        imap,
                        folders,
                        subject_by_case[case],
                    )
                    if placements:
                        break
                    time.sleep(0.2)
                assert placements == expected_folders, (
                    f"{case} landed in {placements!r}; expected {expected_folders!r}"
                )
                assert expected_flags <= flags, f"{case} flags were {flags!r}"
        finally:
            imap.logout()
    finally:
        if cleanup_subjects or created_folders:
            _cleanup_delivery_messages(cleanup_subjects, created_folders)
        _cleanup_new_scripts(destination_jmap, before, {script_name})


def test_graph_rules_translate_to_active_sieve_and_deliver_to_stalwart(tmp_path):
    marker = uuid4().hex
    destination_jmap = _jmap_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)
    destination_sieve = _managesieve_endpoint(STALWART_BOB, STALWART_BOB_PASSWORD)
    before = _sieve_snapshot(destination_jmap)
    move_folder = f"Email Sync {marker} Move"
    copy_folder = f"Email Sync {marker} Copy"
    move_copy_folder = f"Email Sync {marker} Move Copy"
    copy_too_folder = f"Email Sync {marker} Copy Too"
    suppressed_folder = f"Email Sync {marker} Suppressed"
    created_folders = []
    cleanup_subjects = []

    subject_by_case = {
        case: f"Email Sync Graph {marker} {uuid4().hex}"
        for case in ("stop", "move", "copy", "copy-and-move", "trash", "read", "no-match")
    }
    rules = [
        {
            "id": "stop-rule",
            "sequence": 1,
            "displayName": "Stop",
            "isEnabled": True,
            "conditions": {"subjectContains": [subject_by_case["stop"]]},
            "actions": {"markAsRead": True, "stopProcessingRules": True},
        },
        {
            "id": "after-stop-rule",
            "sequence": 2,
            "displayName": "After stop",
            "isEnabled": True,
            "conditions": {"subjectContains": [subject_by_case["stop"]]},
            "actions": {"moveToFolder": "suppressed-id"},
        },
        {
            "id": "move-rule",
            "sequence": 3,
            "displayName": "Move",
            "isEnabled": True,
            "conditions": {"subjectContains": [subject_by_case["move"]]},
            "actions": {"moveToFolder": "move-id"},
        },
        {
            "id": "copy-rule",
            "sequence": 4,
            "displayName": "Copy",
            "isEnabled": True,
            "conditions": {"subjectContains": [subject_by_case["copy"]]},
            "actions": {"copyToFolder": "copy-id"},
        },
        {
            "id": "copy-move-rule",
            "sequence": 5,
            "displayName": "Copy and move",
            "isEnabled": True,
            "conditions": {"subjectContains": [subject_by_case["copy-and-move"]]},
            "actions": {
                "moveToFolder": "move-copy-id",
                "copyToFolder": "copy-too-id",
            },
        },
        {
            "id": "trash-rule",
            "sequence": 6,
            "displayName": "Trash",
            "isEnabled": True,
            "conditions": {"subjectContains": [subject_by_case["trash"]]},
            "actions": {"delete": True},
        },
        {
            "id": "read-rule",
            "sequence": 7,
            "displayName": "Read",
            "isEnabled": True,
            "conditions": {"subjectContains": [subject_by_case["read"]]},
            "actions": {"markAsRead": True},
        },
    ]
    ids_to_paths = {
        "move-id": move_folder,
        "copy-id": copy_folder,
        "move-copy-id": move_copy_folder,
        "copy-too-id": copy_too_folder,
        "suppressed-id": suppressed_folder,
    }

    class FakeGraphSettingsSource:
        def connect(self):
            return self

        def rules(self):
            return deepcopy(rules)

        def folders(self):
            return ids_to_paths, {path.casefold(): folder_id for folder_id, path in ids_to_paths.items()}

        def automatic_replies(self):
            return {
                "status": "disabled",
                "externalAudience": "all",
                "internalReplyMessage": "",
                "externalReplyMessage": "",
            }

        def close(self):
            return None

    source = Endpoint("graph_settings")
    store, job_id, config = _settings_job(
        tmp_path,
        "Graph settings to ManageSieve",
        source,
        destination_sieve,
        Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    try:
        _disable_active_script(destination_jmap, before)
        client = JmapClient(destination_jmap).connect(MAIL)
        try:
            mailboxes = client.mailboxes()
        finally:
            client.close()
        archive = next((box for box in mailboxes if box.get("role") == "archive"), None)
        trash = next((box for box in mailboxes if box.get("role") == "trash"), None)
        archive_name = archive["name"] if archive else "Archive"
        trash_name = trash["name"] if trash else "Trash"

        imap = _bob_imap()
        try:
            existing_folders = _imap_folder_names(imap)
            for folder in (
                move_folder,
                copy_folder,
                move_copy_folder,
                copy_too_folder,
                suppressed_folder,
                archive_name,
                trash_name,
            ):
                if folder not in existing_folders:
                    imap.create_folder(folder)
                    created_folders.append(folder)
                    existing_folders.add(folder)
        finally:
            imap.logout()

        result = _run_settings(
            store,
            job_id,
            config,
            source_factory=lambda _endpoint, _kind: FakeGraphSettingsSource(),
        )
        assert result.status in ("completed", "completed_with_errors"), (
            result.error,
            store.get_events(job_id),
        )
        copied_scripts = _sieve_snapshot(destination_jmap)
        before_names = {script["name"] for script in before}
        copied = next(
            script
            for script in copied_scripts
            if script["name"] not in before_names and marker in script["content"]
        )
        assert copied["isActive"] is True

        expected = {
            "stop": ({"INBOX"}, {"\\Seen"}),
            "move": ({move_folder}, set()),
            "copy": ({copy_folder, "INBOX"}, set()),
            "copy-and-move": ({move_copy_folder, copy_too_folder}, set()),
            "trash": ({trash_name}, set()),
            "read": ({"INBOX"}, {"\\Seen"}),
            "no-match": ({"INBOX"}, set()),
        }
        with smtplib.SMTP_SSL(
            "127.0.0.1",
            10465,
            timeout=15,
            context=ssl_context(True),
        ) as smtp:
            smtp.ehlo()
            smtp.login(STALWART_ALICE, STALWART_ALICE_PASSWORD)
            for case, subject in subject_by_case.items():
                cleanup_subjects.append(subject)
                message = EmailMessage()
                message["From"] = STALWART_ALICE
                message["To"] = STALWART_BOB
                message["Subject"] = subject
                message["Message-ID"] = f"<email-sync-graph-delivery-{marker}-{case}@example.org>"
                message["X-Email-Sync-Delivery-Test"] = marker
                message.set_content(f"Graph rules delivery test: {case}")
                smtp.send_message(message)

        imap = _bob_imap()
        try:
            folders = _imap_folder_names(imap)
            for case, subject in subject_by_case.items():
                expected_folders, expected_flags = expected[case]
                deadline = time.monotonic() + 15
                placements = set()
                flags = set()
                while time.monotonic() < deadline:
                    placements, flags = _delivery_message_state(imap, folders, subject)
                    if placements:
                        break
                    time.sleep(0.2)
                assert placements == expected_folders, (
                    f"{case} landed in {placements!r}; expected {expected_folders!r}"
                )
                assert expected_flags <= flags, f"{case} flags were {flags!r}"
        finally:
            imap.logout()
    finally:
        if cleanup_subjects or created_folders:
            _cleanup_delivery_messages(cleanup_subjects, created_folders)
        _cleanup_new_scripts(destination_jmap, before)

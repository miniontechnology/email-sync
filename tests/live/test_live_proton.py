import pytest
from imapclient.imap_utf7 import decode as decode_imap_utf7

from emailsync.mail.folders import Folder, map_source_folder
from emailsync.mail.source import ImapSource
from emailsync.options import Options
from tests.live.accounts import LiveAccounts, load_accounts
from tests.live.corpus import CORPUS
from tests.live.provider import imap_client, proton_endpoint
from tests.live.seed import seed_corpus
from tests.live.support import (
    cleanup_provider_prefix,
    connection_test_client,
    migration_harness,
    require_port,
    stalwart_endpoint,
    target_folders_for_generic,
    unique_prefix,
)

LIVE_ACCOUNTS = load_accounts()
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not LIVE_ACCOUNTS.proton_ready,
        reason="Configure Proton Bridge username and password for live tests.",
    ),
]


@pytest.fixture
def seeded_proton(tmp_path):
    seed_corpus("proton", accounts=LIVE_ACCOUNTS, reset=True, work_dir=tmp_path / "reset-before")
    result = seed_corpus("proton", accounts=LIVE_ACCOUNTS, work_dir=tmp_path / "seed")
    assert result.new_messages == len(CORPUS)
    try:
        yield
    finally:
        seed_corpus("proton", accounts=LIVE_ACCOUNTS, reset=True, work_dir=tmp_path / "reset-after")


@pytest.fixture
def destination_prefix(tmp_path):
    require_port(10993)
    prefix = unique_prefix("proton-layout")
    try:
        yield prefix
    finally:
        cleanup_provider_prefix(
            "imap",
            LiveAccounts(),
            prefix,
            tmp_path / "destination-cleanup",
            stalwart_endpoint(),
        )


@pytest.fixture
def seeded_stalwart(tmp_path):
    require_port(10993)
    endpoint = stalwart_endpoint()
    prefix = unique_prefix("stalwart-source")
    seed_corpus(
        "imap",
        accounts=LiveAccounts(),
        endpoint=endpoint,
        reset=True,
        work_dir=tmp_path / "source-reset-before",
        folder_prefix=prefix,
    )
    result = seed_corpus(
        "imap",
        accounts=LiveAccounts(),
        endpoint=endpoint,
        work_dir=tmp_path / "source-seed",
        folder_prefix=prefix,
    )
    assert result.new_messages == len(CORPUS)
    try:
        yield prefix
    finally:
        seed_corpus(
            "imap",
            accounts=LiveAccounts(),
            endpoint=endpoint,
            reset=True,
            work_dir=tmp_path / "source-reset-after",
            folder_prefix=prefix,
        )


def _proton_options(prefix: str, layout: bool) -> Options:
    options = Options(
        workers=1,
        verify=True,
        proton_bridge_layout=layout,
        dedup_scope="folder",
    )
    if layout:
        options.folder_map["INBOX"] = f"{prefix}/INBOX"
        for spec in CORPUS:
            if spec.folder.upper() != "INBOX":
                options.folder_map[f"Folders/{spec.folder}"] = f"{prefix}/{spec.folder}"
            for label in spec.labels:
                options.folder_map[f"Labels/{label}"] = f"{prefix}/{label}"
    else:
        for spec in CORPUS:
            primary = "INBOX" if spec.folder.upper() == "INBOX" else f"Folders/{spec.folder}"
            options.folder_map[primary] = f"{prefix}/{primary}"
            for label in spec.labels:
                options.folder_map[f"Labels/{label}"] = f"{prefix}/Labels/{label}"
    return options


def _fetch_ids(client, folder: str) -> set[str]:
    client.select_folder(folder, readonly=True)
    uids = client.search(["HEADER", "X-EmailSync-Live", "corpus-v1"])
    fetched = client.fetch(uids, [b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"]) if uids else {}
    result = set()
    for record in fetched.values():
        header = next(iter(record.values()), b"")
        result.update(
            line.split(b":", 1)[1].strip().decode("ascii", "replace")
            for line in header.splitlines()
            if line.lower().startswith(b"message-id:")
        )
    return result


def test_proton_bridge_starttls_preset_connects(tmp_path):
    endpoint = proton_endpoint(LIVE_ACCOUNTS)
    client, _store, _secretbox = connection_test_client(tmp_path / "test-connection")
    with client:
        response = client.post(
            "/api/test",
            json={
                "kind": "mail",
                "side": "source",
                "endpoint": {
                    "type": "imap",
                    "host": endpoint.host,
                    "port": endpoint.port,
                    "security": endpoint.security,
                    "username": endpoint.username,
                    "password": endpoint.password,
                    "insecure_tls": endpoint.insecure_tls,
                },
            },
        )
    assert response.status_code == 200
    assert response.json()["ok"] is True, response.json()["detail"]


def test_proton_layout_skips_virtual_folders_flattens_labels_and_matches_counts(
    seeded_proton, destination_prefix, tmp_path
):
    endpoint = proton_endpoint(LIVE_ACCOUNTS)
    options = _proton_options(destination_prefix, layout=True)
    source = ImapSource(endpoint, options)
    try:
        source.connect()
        folders = source.folders()
        scopes = source.scopes()
        names = {folder.name for folder in folders}
        scope_names = {scope.name for scope in scopes}
        assert "INBOX" in names
        virtual_folders = [
            folder
            for folder in folders
            if folder.role in ("all", "flagged") or folder.name.casefold() in ("all mail", "starred")
        ]
        assert virtual_folders
        assert not any(folder.name in scope_names for folder in virtual_folders)
        assert any(name.startswith("Folders/") for name in scope_names)
        assert any(name.startswith("Labels/") for name in scope_names)
        layout_options = Options(proton_bridge_layout=True)
        for name in scope_names:
            if name.startswith(("Folders/", "Labels/")):
                assert map_source_folder(Folder(name), layout_options) == name.split("/", 1)[1]
    finally:
        source.close()

    harness = migration_harness(
        tmp_path / "migration",
        endpoint,
        stalwart_endpoint(),
        options,
        name="Proton Bridge layout",
    )
    result = harness.run()
    assert result.status == "completed", result.error
    assert harness.copied == sum(len(spec.expected_folders) for spec in CORPUS)

    target_ids = set()
    with imap_client("imap", LiveAccounts(), tmp_path / "dest-check", stalwart_endpoint()) as client:
        for spec in CORPUS:
            for folder in target_folders_for_generic(spec, destination_prefix):
                message_ids = _fetch_ids(client, folder)
                assert spec.message_id in message_ids
                target_ids.update(message_ids)
    assert target_ids == {spec.message_id for spec in CORPUS}


def test_proton_layout_off_records_folder_and_label_duplicates(
    seeded_proton, destination_prefix, tmp_path, record_property
):
    endpoint = proton_endpoint(LIVE_ACCOUNTS)
    options = _proton_options(destination_prefix, layout=False)
    harness = migration_harness(
        tmp_path / "migration",
        endpoint,
        stalwart_endpoint(),
        options,
        name="Proton Bridge without layout",
    )
    result = harness.run()
    assert result.status == "completed", result.error
    spec = next(spec for spec in CORPUS if spec.labels)
    primary = "INBOX" if spec.folder.upper() == "INBOX" else f"Folders/{spec.folder}"
    assert spec.message_id in _fetch_ids_for_stalwart(destination_prefix, primary, tmp_path / "primary-check")
    label_target = f"{destination_prefix}/Labels/{spec.labels[0]}"
    assert spec.message_id in _fetch_ids_for_stalwart(
        destination_prefix, f"Labels/{spec.labels[0]}", tmp_path / "label-check"
    )
    record_property("layout-off duplicate copies", 1)
    record_property("layout-off duplicate message", spec.message_id)
    record_property("layout-off target folders", f"{destination_prefix}/{primary}, {label_target}")


def _fetch_ids_for_stalwart(prefix: str, folder: str, work_dir):
    with imap_client("imap", LiveAccounts(), work_dir, stalwart_endpoint()) as client:
        return _fetch_ids(client, f"{prefix}/{folder}")


def test_proton_layout_rerun_is_idempotent(seeded_proton, destination_prefix, tmp_path):
    endpoint = proton_endpoint(LIVE_ACCOUNTS)
    harness = migration_harness(
        tmp_path / "migration",
        endpoint,
        stalwart_endpoint(),
        _proton_options(destination_prefix, layout=True),
        name="Proton Bridge layout rerun",
    )
    first = harness.run()
    assert first.status == "completed", first.error
    second = harness.run()
    assert second.status == "completed", second.error
    assert harness.copied == 0


def _source_folder_names(endpoint, prefix: str, tmp_path) -> list[str]:
    with imap_client("imap", LiveAccounts(), tmp_path, endpoint) as client:
        names = {
            decode_imap_utf7(folder) if isinstance(folder, bytes) else str(folder)
            for _flags, _delimiter, folder in client.list_folders()
        }
    return sorted(name for name in names if name != prefix and not name.startswith(prefix + "/"))


def test_stalwart_to_proton_bridge_reruns_without_duplicates(seeded_stalwart, tmp_path):
    source_prefix = seeded_stalwart
    destination_prefix = f"Folders/{unique_prefix('proton-destination')}"
    source_endpoint = stalwart_endpoint()
    destination_endpoint = proton_endpoint(LIVE_ACCOUNTS)
    folder_map = {}
    for spec in CORPUS:
        for folder in spec.expected_folders:
            source_name = f"{source_prefix}/{folder}"
            folder_map[source_name] = f"{destination_prefix}/{folder}"
    options = Options(workers=1, verify=True, folder_map=folder_map)
    options.exclude_folders = _source_folder_names(
        source_endpoint, source_prefix, tmp_path / "source-folders"
    )
    harness = migration_harness(
        tmp_path / "migration",
        source_endpoint,
        destination_endpoint,
        options,
        name="Stalwart to Proton Bridge",
    )
    try:
        first = harness.run()
        assert first.status == "completed", first.error
        second = harness.run()
        assert second.status == "completed", second.error
        assert harness.copied == 0
        with imap_client(
            "proton",
            LIVE_ACCOUNTS,
            tmp_path / "proton-check",
            destination_endpoint,
        ) as client:
            folders = {
                decode_imap_utf7(folder) if isinstance(folder, bytes) else str(folder)
                for _flags, _delimiter, folder in client.list_folders()
            }
            target_folders = [
                folder
                for folder in folders
                if folder == destination_prefix or folder.startswith(destination_prefix + "/")
            ]
            target_ids = set()
            for folder in target_folders:
                target_ids.update(_fetch_ids(client, folder))
        assert target_ids == {spec.message_id for spec in CORPUS}
    finally:
        cleanup_provider_prefix(
            "proton",
            LIVE_ACCOUNTS,
            destination_prefix,
            tmp_path / "proton-cleanup",
            destination_endpoint,
        )

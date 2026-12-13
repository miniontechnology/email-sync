import zipfile

import pytest
from fastapi.testclient import TestClient

from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.dav import source as dav_source
from emailsync.dav.source import DavSource, TakeoutLimitError
from emailsync.db import Store
from emailsync.jobs.manager import JobManager
from emailsync.options import Endpoint
from emailsync.web.app import create_app

CARD = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:a\r\nFN:Alice\r\nEND:VCARD\r\n"


def _scopes(paths):
    return DavSource(Endpoint("file", files=[str(path) for path in paths]), "contacts").scopes()


def _write_zeros(archive, name, size):
    chunk = b"\0" * (1024 * 1024)
    with archive.open(name, "w", force_zip64=True) as entry:
        remaining = size
        while remaining:
            part = chunk[: min(len(chunk), remaining)]
            entry.write(part)
            remaining -= len(part)


def test_zip_bomb_entry_is_rejected_before_it_is_read(tmp_path):
    path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        _write_zeros(archive, "Contacts/All Contacts.vcf", dav_source.MAX_TAKEOUT_ENTRY_BYTES + 1)
    assert path.stat().st_size < 2 * 1024 * 1024

    with pytest.raises(TakeoutLimitError, match="200 MB limit per file"):
        _scopes([path])


def test_total_decompressed_size_is_limited_across_entries_and_files(tmp_path, monkeypatch):
    monkeypatch.setattr(dav_source, "MAX_TAKEOUT_TOTAL_BYTES", len(CARD) * 2)
    path = tmp_path / "contacts.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("one.vcf", CARD)
        archive.writestr("two.vcf", CARD)
    plain = tmp_path / "three.vcf"
    plain.write_bytes(CARD)

    assert [scope.name for scope in _scopes([path])] == ["one", "two"]
    with pytest.raises(TakeoutLimitError, match="total limit"):
        _scopes([path, plain])


def test_entry_count_is_limited(tmp_path, monkeypatch):
    monkeypatch.setattr(dav_source, "MAX_TAKEOUT_ENTRIES", 2)
    path = tmp_path / "contacts.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for index in range(3):
            archive.writestr(f"{index}.vcf", CARD)
        archive.writestr("ignored.txt", b"not counted")

    with pytest.raises(TakeoutLimitError, match="more than 2 files"):
        _scopes([path])


def test_plain_file_over_limit_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(dav_source, "MAX_TAKEOUT_ENTRY_BYTES", len(CARD) - 1)
    plain = tmp_path / "people.vcf"
    plain.write_bytes(CARD)

    with pytest.raises(TakeoutLimitError, match="limit per file"):
        _scopes([plain])


def test_upload_over_limit_is_rejected_and_removed(tmp_path):
    settings = Settings(tmp_path / "data", "test-key", 2, True, "INFO", max_upload_bytes=1024)
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    manager = JobManager(store, secretbox, settings)
    manager._scheduler_loop = lambda: None
    app = create_app(settings, store, manager)
    form = {
        "name": "Takeout contacts",
        "contacts_source_type": "file",
        "contacts_dest_type": "carddav",
        "contacts_dest_url": "https://contacts.example.test",
        "contacts_dest_username": "alice",
        "contacts_dest_password": "secret",
    }

    with TestClient(app) as client:
        response = client.post(
            "/jobs",
            data=form,
            files={"contacts_source_files": ("takeout.zip", b"\0" * 1025, "application/zip")},
        )
        assert response.status_code == 422
        assert "takeout.zip is larger than the 0 MB upload limit" in response.text
        assert not settings.uploads_dir.exists() or not any(settings.uploads_dir.iterdir())
        assert store.list_jobs() == []

        accepted = client.post(
            "/jobs",
            data=form,
            files={"contacts_source_files": ("people.vcf", CARD, "text/vcard")},
            follow_redirects=False,
        )
        assert accepted.status_code == 303

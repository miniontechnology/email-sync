import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.jobs.control import RunControl
from emailsync.jobs.manager import JobManager
from emailsync.mail.mbox import (
    MboxSource,
    archive_key,
    archive_lock_for,
    extract_directory,
    index_lock_for,
    mbox_fingerprint,
)
from emailsync.mail.pipeline import MailMigration
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import create_app


class CompletedMigration:
    def __init__(self, *_args, **_kwargs):
        pass

    def run(self):
        return None


def _application(tmp_path, import_dir=None):
    settings = Settings(
        tmp_path / "data",
        "test-key",
        2,
        True,
        "INFO",
        import_dir=import_dir or tmp_path / "import",
    )
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    manager = JobManager(store, secretbox, settings, mail_factory=CompletedMigration)
    manager._scheduler_loop = lambda: None
    return settings, store, manager, create_app(settings, store, manager)


def _mail_form(**overrides):
    values = {
        "name": "Takeout import",
        "mail_source_type": "mbox",
        "mail_dest_type": "imap",
        "mail_dest_host": "destination.example.test",
        "mail_dest_username": "alice",
        "workers": "1",
        "dedup_scope": "folder",
        "archive_target": "@archive",
        "sync_interval_minutes": "45",
        "full_check_hours": "24",
        "max_deletions": "50",
        "max_deletion_percent": "10",
        "verify": "on",
    }
    values.update(overrides)
    return values


def _sample_mbox():
    return (
        b"From sender Mon Jan  1 00:00:00 +0000 2024\r\n"
        b"Message-ID: <web@example.test>\r\n"
        b"Subject: Web test\r\n"
        b"X-Gmail-Labels: Work\r\n"
        b"\r\n"
        b"Body\r\n\r\n"
    )


def test_form_accepts_mbox_upload_only_for_mail_and_forces_interval(tmp_path):
    _settings, store, _manager, app = _application(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/jobs",
            data=_mail_form(),
            files=[
                ("mail_source_files", ("takeout.MBOX", _sample_mbox(), "application/mbox")),
                ("mail_source_files", ("takeout.zip", b"zip", "application/zip")),
                ("mail_source_files", ("takeout.tgz", b"tgz", "application/gzip")),
                ("mail_source_files", ("takeout.tar.gz", b"tar", "application/gzip")),
            ],
            follow_redirects=False,
        )
        assert response.status_code == 303
        job_id = int(response.headers["location"].rsplit("/", 1)[-1])
        config = store.get_job(job_id)["config"]
        source_path = Path(config["endpoints"]["mail"]["source"]["files"][0])
        assert source_path.name == "takeout.MBOX"
        assert source_path.read_bytes() == _sample_mbox()
        assert [Path(filename).name for filename in config["endpoints"]["mail"]["source"]["files"]] == [
            "takeout.MBOX",
            "takeout.zip",
            "takeout.tgz",
            "takeout.tar.gz",
        ]
        assert config["options"]["sync_interval_minutes"] == 0

        invalid_contacts = client.post(
            "/jobs",
            data={
                "name": "Invalid contact upload",
                "contacts_source_type": "file",
                "contacts_dest_type": "carddav",
                "contacts_dest_url": "https://contacts.example.test",
                "contacts_dest_username": "alice",
            },
            files={"contacts_source_files": ("messages.mbox", _sample_mbox(), "application/mbox")},
        )
        assert invalid_contacts.status_code == 422
        assert "Contacts source: upload at least one file." in invalid_contacts.text
        assert "Google Takeout (mbox)" in client.get("/jobs/new").text
        assert 'accept=".mbox,.zip,.tgz,.tar.gz"' in client.get("/jobs/new").text


def test_import_paths_are_restricted_and_contact_sources_keep_interval(tmp_path):
    import_dir = tmp_path / "mounted"
    import_dir.mkdir()
    selected = import_dir / "nested" / "selected.mbox"
    selected.parent.mkdir()
    selected.write_bytes(_sample_mbox())
    outside = tmp_path / "outside.mbox"
    outside.write_bytes(_sample_mbox())
    _settings, store, _manager, app = _application(tmp_path, import_dir)

    with TestClient(app) as client:
        response = client.post(
            "/jobs",
            data=_mail_form(
                mail_source_import_files=[str(selected), str(outside), str(import_dir / "../outside.mbox")]
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
        job_id = int(response.headers["location"].rsplit("/", 1)[-1])
        config = store.get_job(job_id)["config"]
        assert config["endpoints"]["mail"]["source"]["files"] == [str(selected.resolve())]
        assert config["options"]["sync_interval_minutes"] == 0
        store.update_job(job_id, status="paused")
        edit_page = client.get(f"/jobs/{job_id}/edit")
        assert edit_page.status_code == 200
        assert f"data-selected-files='[\"{selected.resolve()}\"]'" in edit_page.text

        response = client.post(
            "/jobs",
            data=_mail_form(
                name="Takeout with DAV",
                mail_source_import_files=[str(selected)],
                sync_interval_minutes="75",
                contacts_source_type="carddav",
                contacts_source_url="https://source.example.test",
                contacts_source_username="alice",
                contacts_dest_type="carddav",
                contacts_dest_url="https://destination.example.test",
                contacts_dest_username="alice",
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
        second_id = int(response.headers["location"].rsplit("/", 1)[-1])
        second_config = store.get_job(second_id)["config"]
        assert second_config["options"]["sync_interval_minutes"] == 75


def test_edit_keeps_uploaded_files_and_allows_unticking_them(tmp_path):
    import_dir = tmp_path / "mounted"
    import_dir.mkdir()
    selected = import_dir / "selected.mbox"
    selected.write_bytes(_sample_mbox())
    settings, store, _manager, app = _application(tmp_path, import_dir)

    with TestClient(app) as client:
        response = client.post(
            "/jobs",
            data=_mail_form(mail_source_import_files=[str(selected)]),
            files={"mail_source_files": ("uploaded.mbox", _sample_mbox(), "application/mbox")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        job_id = int(response.headers["location"].rsplit("/", 1)[-1])
        store.update_job(job_id, status="paused")
        initial_files = store.get_job(job_id)["config"]["endpoints"]["mail"]["source"]["files"]
        uploaded, mounted = initial_files

        page = client.get(f"/jobs/{job_id}/edit")
        assert "Uploaded earlier: uploaded.mbox" in page.text
        assert f'name="mail_source_kept_files" value="{uploaded}" checked' in page.text

        response = client.post(
            f"/jobs/{job_id}/edit",
            data=_mail_form(
                name="Renamed Takeout",
                mail_source_kept_files=[uploaded],
                mail_source_import_files=[mounted],
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
        saved_files = store.get_job(job_id)["config"]["endpoints"]["mail"]["source"]["files"]
        assert saved_files == [uploaded, mounted]
        assert Path(uploaded).is_file()

        response = client.post(
            f"/jobs/{job_id}/edit",
            data=_mail_form(),
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert store.get_job(job_id)["config"]["endpoints"]["mail"]["source"]["files"] == [
            uploaded,
            mounted,
        ]

        response = client.post(
            f"/jobs/{job_id}/edit",
            data=_mail_form(
                mail_source_kept_files=[uploaded],
                mail_source_import_files=[mounted],
            ),
            files={"mail_source_files": ("split-part.mbox", _sample_mbox(), "application/mbox")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        saved_files = store.get_job(job_id)["config"]["endpoints"]["mail"]["source"]["files"]
        assert [Path(filename).name for filename in saved_files] == [
            "uploaded.mbox",
            "split-part.mbox",
            "selected.mbox",
        ]
        added_part = saved_files[1]

        store.ledger_reset(job_id, "mail")
        response = client.post(
            f"/jobs/{job_id}/edit",
            data=_mail_form(
                mail_source_kept_files=[added_part],
                mail_source_import_files=[mounted],
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
        saved_files = store.get_job(job_id)["config"]["endpoints"]["mail"]["source"]["files"]
        assert saved_files == [added_part, mounted]
        assert not Path(uploaded).exists()
        assert Path(added_part).is_file()
        assert settings.import_dir == import_dir


def test_edit_ignores_forged_kept_takeout_path(tmp_path):
    import_dir = tmp_path / "mounted"
    import_dir.mkdir()
    selected = import_dir / "selected.mbox"
    selected.write_bytes(_sample_mbox())
    forged = tmp_path / "forged.mbox"
    forged.write_bytes(_sample_mbox())
    _settings, store, _manager, app = _application(tmp_path, import_dir)

    with TestClient(app) as client:
        response = client.post(
            "/jobs",
            data=_mail_form(mail_source_import_files=[str(selected)]),
            follow_redirects=False,
        )
        assert response.status_code == 303
        job_id = int(response.headers["location"].rsplit("/", 1)[-1])
        store.update_job(job_id, status="paused")

        response = client.post(
            f"/jobs/{job_id}/edit",
            data=_mail_form(
                mail_source_kept_files=[str(forged)],
                mail_source_import_files=[str(selected)],
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert store.get_job(job_id)["config"]["endpoints"]["mail"]["source"]["files"] == [
            str(selected.resolve())
        ]


def test_import_file_listing_and_missing_folder_response(tmp_path):
    import_dir = tmp_path / "mounted"
    nested = import_dir / "Takeout" / "Mail"
    nested.mkdir(parents=True)
    for name in ("B.MBOX", "archive.zip", "export.tgz", "export.tar.gz", "ignore.txt"):
        (nested / name).write_bytes(b"x")
    _settings, _store, _manager, app = _application(tmp_path, import_dir)

    with TestClient(app) as client:
        response = client.get("/api/import-files")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert [file["name"] for file in data["files"]] == [
            "Takeout/Mail/archive.zip",
            "Takeout/Mail/B.MBOX",
            "Takeout/Mail/export.tar.gz",
            "Takeout/Mail/export.tgz",
        ]
        assert all(file["size"] == 1 for file in data["files"])

    _missing_settings, _store, _manager, missing_app = _application(
        tmp_path / "missing", tmp_path / "not-mounted"
    )
    with TestClient(missing_app) as client:
        assert client.get("/api/import-files").json() == {
            "ok": False,
            "detail": "No import folder is mounted at /import.",
        }


def test_mbox_folder_picker_waits_for_index_then_returns_label_rows(tmp_path):
    settings, _store, _manager, app = _application(tmp_path)
    settings.import_dir.mkdir()
    path = settings.import_dir / "selected.mbox"
    path.write_bytes(_sample_mbox())
    source_payload = {"type": "mbox", "files": [str(path)]}

    with TestClient(app) as client:
        empty = client.post("/api/folders", json={"source": {"type": "mbox", "files": []}})
        assert empty.json()["detail"] == "Save the migration first to pick from uploaded files."
        assert empty.json()["gmail"] is True

        not_indexed = client.post("/api/folders", json={"source": source_payload})
        assert not_indexed.json()["detail"] == (
            "Labels are listed after the file has been read once. Start a dry run, then load labels again."
        )
        assert not list((settings.data_dir / "takeout" / "index").glob("*.db"))
        indexed_source = MboxSource(
            Endpoint("mbox", files=[str(path)]), Options(), settings.data_dir / "takeout"
        )
        indexed_source.connect()
        indexed_source.close()

        loaded = client.post("/api/folders", json={"source": source_payload})
        assert loaded.json()["ok"] is True
        assert loaded.json()["gmail"] is True
        assert any(row["key"] == "Work" for row in loaded.json()["rows"])


def test_takeout_sweep_keeps_referenced_data_and_removes_inactive_orphans(tmp_path):
    import_dir = tmp_path / "mounted"
    import_dir.mkdir()
    direct = import_dir / "direct.mbox"
    direct.write_bytes(_sample_mbox())
    archive = import_dir / "archive.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("Takeout/Mail/export.mbox", _sample_mbox())
    settings, store, manager, _app = _application(tmp_path, import_dir)
    work_dir = settings.data_dir / "takeout"
    source = MboxSource(Endpoint("mbox", files=[str(direct), str(archive)]), Options(), work_dir)
    source.connect()
    source.close()

    direct_fingerprint = mbox_fingerprint(direct)
    archive_fingerprint = mbox_fingerprint(work_dir / "extract" / archive_key(archive) / "export.mbox")
    extract_root = work_dir / "extract"
    index_root = work_dir / "index"
    referenced_extract = extract_directory(work_dir, archive_key(archive))
    (referenced_extract / "stale.mbox.partial").write_bytes(b"partial")

    orphan_extract = extract_root / "orphan"
    orphan_extract.mkdir()
    (orphan_extract / "junk.mbox").write_bytes(b"junk")
    (index_root / "orphan.db").write_bytes(b"orphan")
    (index_root / f"{direct_fingerprint}.db.partial").write_bytes(b"partial")
    (index_root / "active.db.partial").write_bytes(b"active")

    locked_extract = extract_root / "locked"
    locked_extract.mkdir()
    (locked_extract / "active.mbox.partial").write_bytes(b"active")
    archive_lock = archive_lock_for("locked")
    index_lock = index_lock_for("active")
    archive_lock.acquire()
    index_lock.acquire()
    try:
        config = JobConfig(
            "Takeout",
            {
                "mail": {
                    "source": Endpoint("mbox", files=[str(direct), str(archive)]),
                    "dest": Endpoint("imap", host="destination", username="alice"),
                },
                "contacts": {"source": None, "dest": None},
                "calendars": {"source": None, "dest": None},
            },
            Options(),
        )
        manager.create_job(config)
        manager._sweep_unreferenced_takeout_artifacts()
    finally:
        index_lock.release()
        archive_lock.release()

    assert direct.exists()
    assert archive.exists()
    assert (index_root / f"{direct_fingerprint}.db").exists()
    assert (index_root / f"{archive_fingerprint}.db").exists()
    assert referenced_extract.exists()
    assert not (referenced_extract / "stale.mbox.partial").exists()
    assert not orphan_extract.exists()
    assert not (index_root / "orphan.db").exists()
    assert not (index_root / f"{direct_fingerprint}.db.partial").exists()
    assert locked_extract.exists()
    assert (locked_extract / "active.mbox.partial").exists()
    assert (index_root / "active.db.partial").exists()


def test_job_manager_uses_settings_takeout_directory_for_migrations(tmp_path):
    settings = Settings(tmp_path / "data", "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    manager = JobManager(store, secretbox, settings)
    config = JobConfig(
        "Takeout",
        {
            "mail": {
                "source": Endpoint("mbox", files=["/import/takeout.mbox"]),
                "dest": Endpoint("imap", host="destination", username="alice"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )

    migration = manager._migration(1, "mail", config, RunControl())
    source = migration.source_factory(config.endpoints["mail"]["source"], config.options)
    try:
        assert isinstance(migration, MailMigration)
        assert source.work_dir == settings.data_dir / "takeout"
    finally:
        source.close()


def test_mbox_folder_picker_rejects_request_paths_outside_upload_and_import_roots(tmp_path, monkeypatch):
    settings, _store, _manager, app = _application(tmp_path)
    outside = tmp_path / "outside.mbox"
    outside.write_bytes(_sample_mbox())
    opened = []
    monkeypatch.setattr("emailsync.web.app.make_source", lambda *args, **kwargs: opened.append(args) or None)

    with TestClient(app) as client:
        for files in (
            [str(outside)],
            ["/etc/passwd.mbox"],
            [str(settings.import_dir / ".." / "outside.mbox")],
        ):
            response = client.post("/api/folders", json={"source": {"type": "mbox", "files": files}})
            assert response.json()["ok"] is False
            assert response.json()["detail"] == "Files must be uploaded or chosen from the import folder."

    assert opened == []

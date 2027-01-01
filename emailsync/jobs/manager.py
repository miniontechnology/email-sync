"""Background job lifecycle and scheduling."""

import functools
import json
import shutil
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from emailsync.accounts import check_account_compat, load_accounts, resolve_endpoint
from emailsync.config import Settings
from emailsync.dav.pipeline import DavMigration
from emailsync.errors import ReauthRequired, RunStopped
from emailsync.jobs.control import RunControl, TaskResult
from emailsync.mail.pipeline import MailMigration
from emailsync.mail.source import make_source
from emailsync.notify.dispatcher import NotificationService
from emailsync.oauth import TokenManager
from emailsync.options import JobConfig
from emailsync.settings.pipeline import SettingsMigration

_ACTIVE = {"queued", "running"}
RETRY_PASS_DELAY_SECONDS = 60.0
UPLOAD_GRACE_SECONDS = 24 * 3600
UPLOAD_SWEEP_INTERVAL_SECONDS = 3600
_RESUMABLE = {
    "not_started",
    "paused",
    "cancelled",
    "failed",
    "completed",
    "completed_with_errors",
    "interrupted",
}


class ResetConfirmationRequired(ValueError):
    def __init__(self, kinds):
        self.kinds = list(kinds)
        super().__init__(
            "Changing the source or destination clears copy records for: " + ", ".join(self.kinds)
        )


def url_key(url):
    text = str(url or "").strip()
    if text and not text.startswith(("http://", "https://")):
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return (text,)
    return (parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), parts.query, parts.fragment)


def _same_transport(new, old):
    if new.insecure_tls != old.insecure_tls:
        return False
    if new.type in ("imap", "gmail", "managesieve"):
        return new.security == old.security and new.effective_port() == old.effective_port()
    return True


def _same_server(new, old):
    return _same_server_ignoring_username(new, old) and new.username.lower() == old.username.lower()


def _same_server_ignoring_username(new, old):
    return (
        new.type == old.type
        and new.host.lower() == old.host.lower()
        and url_key(new.url) == url_key(old.url)
        and _same_transport(new, old)
    )


def merge_saved_settings(config: JobConfig, old: JobConfig) -> list[str]:
    errors = []
    ordered_kinds = sorted(config.endpoints, key=lambda kind: kind != "mail")
    for kind in ordered_kinds:
        pair = config.endpoints[kind]
        old_pair = old.endpoints.get(kind) or {}
        for side, endpoint in pair.items():
            previous = old_pair.get(side)
            if endpoint is None or previous is None or endpoint.account_id is not None:
                continue
            if endpoint.type in ("file", "mbox"):
                if not endpoint.files:
                    endpoint.files = list(previous.files)
                continue
            if kind != "mail" and (endpoint.password or endpoint.token):
                continue
            if kind != "mail":
                previous_mail = (old.endpoints.get("mail") or {}).get(side)
                current_mail = (config.endpoints.get("mail") or {}).get(side)
                inherited_credentials = (
                    previous_mail is not None
                    and previous.password == previous_mail.password
                    and previous.token == previous_mail.token
                    and previous.username == previous_mail.username
                )
                current_mail_has_credentials = current_mail and (current_mail.password or current_mail.token)
                if (
                    inherited_credentials
                    and current_mail_has_credentials
                    and _same_server_ignoring_username(endpoint, previous)
                    and (not endpoint.username or endpoint.username == previous.username)
                ):
                    endpoint.username = current_mail.username
                    endpoint.password = current_mail.password
                    endpoint.token = current_mail.token
                    continue
            if endpoint.password or endpoint.token or not (previous.password or previous.token):
                continue
            if _same_server(endpoint, previous):
                endpoint.password = previous.password
                endpoint.token = previous.token
            else:
                errors.append(
                    f"{kind.capitalize()} {side}: enter the password again because the server, username or connection security changed."
                )
    return errors


def _identity(endpoint):
    if endpoint is None:
        return None
    if endpoint.type == "file":
        return ("file",)
    identity = (
        endpoint.type,
        endpoint.account_id,
        endpoint.host.lower(),
        endpoint.effective_port() if endpoint.type in ("imap", "gmail", "managesieve") else 0,
        endpoint.username.lower(),
        endpoint.act_as.lower(),
        endpoint.url.rstrip("/").lower(),
    )
    if endpoint.type == "mbox":
        return (*identity, tuple(sorted(endpoint.files or [])))
    return identity


class JobManager:
    def __init__(
        self,
        store,
        secretbox,
        settings: Settings,
        mail_factory=MailMigration,
        dav_factory=DavMigration,
        notifier=None,
    ):
        self.store = store
        self.secretbox = secretbox
        self.settings = settings
        self.token_manager = TokenManager(store, secretbox)
        self.mail_factory = mail_factory
        self.dav_factory = dav_factory
        self.notifier = notifier or NotificationService(store, secretbox)
        self._lock = threading.RLock()
        self._controls = {}
        self._threads = {}
        self._stop = threading.Event()
        self._scheduler = None
        self._last_upload_sweep = 0.0

    def start(self):
        with self._lock:
            if self._scheduler and self._scheduler.is_alive():
                return
            self._stop.clear()
            self._sweep_unreferenced_upload_dirs()
            self._last_upload_sweep = time.time()
            for job in self.store.list_jobs():
                if job["status"] in _ACTIVE:
                    if self.settings.auto_resume:
                        self.store.update_job(job["id"], status="queued", message="Resuming after restart")
                        self.store.add_event(job["id"], "info", "Resuming after restart")
                    else:
                        self.store.update_job(job["id"], status="interrupted", finished_at=time.time())
                        self.store.add_event(job["id"], "warning", "Interrupted by application restart")
            self._scheduler = threading.Thread(target=self._scheduler_loop, daemon=True, name="job-scheduler")
            self._scheduler.start()
            self.notifier.start()

    def stop(self):
        self._stop.set()
        with self._lock:
            controls = list(self._controls.values())
            scheduler = self._scheduler
            threads = list(self._threads.values())
        for control in controls:
            control.stop("pause")
        if scheduler and scheduler is not threading.current_thread():
            scheduler.join(timeout=10)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=30)
        self.notifier.stop()

    def create_job(self, config: JobConfig, *, draft: bool = False) -> int:
        with self._lock:
            errors = self._draft_errors(config) if draft else self._validate(config)
            if errors:
                raise ValueError(" ".join(errors))
            public, secrets = config.split()
            encrypted = self.secretbox.encrypt(secrets) if secrets else None
            status = "not_started" if draft else "queued"
            job_id = self.store.create_job(config.name.strip(), public, encrypted, status=status)
            message = "Saved as a draft (not started)" if draft else "Job created"
            self.store.add_event(job_id, "info", message)
            return job_id

    @staticmethod
    def _draft_errors(config: JobConfig) -> list[str]:
        return [] if config.name.strip() else ["Name is required."]

    def _validate(self, config: JobConfig) -> list[str]:
        errors = config.validate()
        accounts = {int(account["id"]): account for account in self.store.list_accounts()}
        for kind, pair in config.endpoints.items():
            for endpoint in pair.values():
                if endpoint and endpoint.account_id is not None:
                    account = accounts.get(int(endpoint.account_id))
                    if account is None:
                        errors.append(f"Saved account {endpoint.account_id} no longer exists.")
                    elif error := check_account_compat(endpoint, account, kind=kind):
                        errors.append(error)
        return errors

    def _upload_dirs(self, config):
        upload_dirs = set()
        upload_root = self.settings.uploads_dir.resolve()
        for pair in config.endpoints.values():
            for endpoint in pair.values():
                if endpoint:
                    for filename in endpoint.files:
                        parent = Path(filename).resolve().parent
                        try:
                            parent.relative_to(upload_root)
                        except ValueError:
                            continue
                        upload_dirs.add(parent)
        return upload_dirs

    def _sweep_unreferenced_upload_dirs(self):
        self._sweep_unreferenced_takeout_artifacts()
        self._sweep_upload_dirs()

    def _sweep_upload_dirs(self):
        with self._lock:
            now = time.time()
            upload_root = self.settings.uploads_dir.resolve()
            if not upload_root.is_dir():
                return
            referenced = set()
            for job in self.store.list_jobs():
                referenced.update(self._upload_dirs(JobConfig.from_dict(job["config"])))
            referenced_children = set()
            for directory in referenced:
                try:
                    relative = directory.resolve().relative_to(upload_root)
                except (OSError, RuntimeError, ValueError):
                    continue
                if relative.parts:
                    referenced_children.add(upload_root / relative.parts[0])
            try:
                children = list(upload_root.iterdir())
            except OSError:
                return
            for child in children:
                try:
                    resolved = child.resolve()
                    if resolved.parent != upload_root or not resolved.is_dir():
                        continue
                    if resolved in referenced_children:
                        continue
                    if now - resolved.stat().st_mtime < UPLOAD_GRACE_SECONDS:
                        continue
                    shutil.rmtree(resolved, ignore_errors=True)
                except (OSError, RuntimeError):
                    continue

    def _sweep_upload_dirs_if_due(self):
        with self._lock:
            now = time.time()
            if now - self._last_upload_sweep < UPLOAD_SWEEP_INTERVAL_SECONDS:
                return
            self._sweep_upload_dirs()
            self._last_upload_sweep = now

    def _sweep_unreferenced_takeout_artifacts(self):
        from emailsync.mail.mbox import (
            MBOX_FILE_SUFFIXES,
            archive_key,
            archive_lock_for,
            extract_directory,
            index_lock_for,
            mbox_fingerprint,
        )

        data_root = self.settings.data_dir.resolve()
        takeout_path = data_root / "takeout"
        if takeout_path.is_symlink():
            return
        takeout_root = takeout_path.resolve()
        try:
            takeout_root.relative_to(data_root)
        except ValueError:
            return
        if not takeout_root.is_dir():
            return

        referenced_extract = set()
        referenced_indexes = set()
        for job in self.store.list_jobs():
            config = JobConfig.from_dict(job["config"])
            endpoint = (config.endpoints.get("mail") or {}).get("source")
            if not endpoint or endpoint.type != "mbox":
                continue
            for filename in endpoint.files:
                path = Path(filename).expanduser()
                try:
                    if not path.is_file():
                        continue
                    resolved = path.resolve()
                    lowered = resolved.name.lower()
                    if lowered.endswith(".mbox"):
                        referenced_indexes.add(mbox_fingerprint(resolved))
                    elif lowered.endswith(MBOX_FILE_SUFFIXES[1:]):
                        key = archive_key(resolved)
                        referenced_extract.add(key)
                        directory = extract_directory(takeout_root, key)
                        extract_root = takeout_root / "extract"
                        try:
                            if (
                                extract_root.is_symlink()
                                or directory.is_symlink()
                                or directory.resolve().parent != extract_root.resolve()
                                or directory.resolve().parent.parent != takeout_root
                            ):
                                continue
                        except (OSError, RuntimeError):
                            continue
                        marker = directory / "complete.json"
                        if marker.is_symlink():
                            continue
                        try:
                            names = json.loads(marker.read_text(encoding="utf-8")).get("files", [])
                        except (OSError, ValueError, AttributeError):
                            continue
                        if not isinstance(names, list):
                            continue
                        root = directory.resolve()
                        for name in names:
                            if not isinstance(name, str) or Path(name).name != name:
                                continue
                            extracted = directory / name
                            try:
                                if (
                                    not extracted.is_symlink()
                                    and extracted.resolve().parent == root
                                    and extracted.is_file()
                                ):
                                    referenced_indexes.add(mbox_fingerprint(extracted))
                            except (OSError, RuntimeError):
                                continue
                except (OSError, RuntimeError, ValueError):
                    continue

        extract_root = takeout_root / "extract"
        if extract_root.is_dir() and not extract_root.is_symlink():
            try:
                children = list(extract_root.iterdir())
            except OSError:
                children = []
            for child in children:
                key = child.name
                if child.is_symlink():
                    continue
                try:
                    resolved = child.resolve()
                    if resolved.parent != extract_root.resolve() or not resolved.is_dir():
                        continue
                except (OSError, RuntimeError):
                    continue
                if key in referenced_extract:
                    continue
                lock = archive_lock_for(key)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    shutil.rmtree(resolved, ignore_errors=True)
                finally:
                    lock.release()

        index_root = takeout_root / "index"
        if index_root.is_dir() and not index_root.is_symlink():
            try:
                indexes = list(index_root.glob("*.db"))
            except OSError:
                indexes = []
            for index_path in indexes:
                fingerprint = index_path.name.removesuffix(".db")
                if fingerprint in referenced_indexes:
                    continue
                lock = index_lock_for(fingerprint)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    index_path.unlink(missing_ok=True)
                except OSError:
                    pass
                finally:
                    lock.release()

        try:
            partials = list(takeout_root.rglob("*.partial"))
        except OSError:
            partials = []
        for partial in partials:
            try:
                resolved = partial.resolve()
                resolved.relative_to(takeout_root)
                if partial.is_symlink() or not partial.is_file():
                    continue
                relative = resolved.relative_to(takeout_root)
                if relative.parts[:1] == ("extract",) and len(relative.parts) > 2:
                    lock = archive_lock_for(relative.parts[1])
                elif (
                    relative.parts[:1] == ("index",)
                    and len(relative.parts) == 2
                    and relative.name.endswith(".db.partial")
                ):
                    lock = index_lock_for(relative.name.removesuffix(".db.partial"))
                else:
                    continue
                if not lock.acquire(blocking=False):
                    continue
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass
                finally:
                    lock.release()
            except (OSError, RuntimeError, ValueError):
                continue

    def _other_job_upload_dirs(self, job_id):
        upload_dirs = set()
        for other in self.store.list_jobs():
            if other["id"] != job_id:
                upload_dirs.update(self._upload_dirs(JobConfig.from_dict(other["config"])))
        return upload_dirs

    def edit_job(self, job_id: int, config: JobConfig, *, confirm_reset: bool = False) -> list[str]:
        with self._lock:
            job = self.store.get_job(job_id)
            if not job:
                raise KeyError(job_id)
            thread = self._threads.get(job_id)
            if job["status"] in _ACTIVE or (thread and thread.is_alive()):
                raise ValueError("Pause the migration or wait for it to finish before editing it.")

            old = self._load_config(job, resolve=False)
            config.options.dav_match_fingerprint = old.options.dav_match_fingerprint
            merge_errors = merge_saved_settings(config, old)
            validation_errors = (
                self._draft_errors(config) if job["status"] == "not_started" else self._validate(config)
            )
            errors = [*merge_errors, *validation_errors]
            if errors:
                raise ValueError(" ".join(errors))

            mail_endpoints_changed = any(
                _identity(config.endpoints["mail"].get(side)) != _identity(old.endpoints["mail"].get(side))
                for side in ("source", "dest")
            )
            endpoint_changed_kinds = [
                kind
                for kind, pair in config.endpoints.items()
                if any(
                    _identity(pair.get(side)) != _identity(old.endpoints[kind].get(side))
                    for side in ("source", "dest")
                )
            ]
            changed_kinds = [
                kind for kind in endpoint_changed_kinds if self.store.ledger_counts(job_id, kind)
            ]
            if changed_kinds and not confirm_reset:
                raise ResetConfirmationRequired(changed_kinds)

            public, secrets = config.split()
            encrypted = self.secretbox.encrypt(secrets) if secrets else None
            job_updates = {"name": config.name.strip(), "config": public, "secrets_enc": encrypted}
            if job["status"] == "not_started":
                job_updates["next_run_at"] = None
            self.store.update_job(job_id, **job_updates)
            if (
                config.options.dry_run
                and endpoint_changed_kinds
                and job["status"] in ("completed", "completed_with_errors")
            ):
                message = "Settings changed since the dry run; run it again"
                self.store.update_job(job_id, status="paused", message=message)
                self.store.add_event(job_id, "info", message)
            self.store.clear_mail_cache(job_id)
            for kind in changed_kinds:
                self.store.ledger_reset(job_id, kind)
                self.store.add_event(
                    job_id,
                    "info",
                    f"Copy records for {kind} cleared because its source or destination changed",
                )
            for kind in ("contacts", "calendars"):
                if kind in endpoint_changed_kinds and kind not in changed_kinds:
                    self.store.dav_pairs_reset(job_id, kind)
            if mail_endpoints_changed or (old.options.two_way and not config.options.two_way):
                self.store.pairs_reset(job_id)
            if old.options.two_way and not config.options.two_way:
                for kind in ("contacts", "calendars"):
                    self.store.dav_pairs_reset(job_id, kind)
            else:
                old_two_way_kinds = set(old.two_way_kinds())
                new_two_way_kinds = set(config.two_way_kinds())
                for kind in ("contacts", "calendars"):
                    if kind in old_two_way_kinds and kind not in new_two_way_kinds:
                        self.store.dav_pairs_reset(job_id, kind)
            unused_upload_dirs = (
                self._upload_dirs(old) - self._upload_dirs(config) - self._other_job_upload_dirs(job_id)
            )
            for directory in unused_upload_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            self.store.add_event(job_id, "info", "Settings updated")
            return changed_kinds

    def resume(self, job_id: int):
        with self._lock:
            job = self.store.get_job(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] not in _RESUMABLE:
                return False
            if job["status"] == "not_started":
                errors = self._validate(self._load_config(job, resolve=False))
                if errors:
                    raise ValueError(" ".join(errors))
            self.store.update_job(
                job_id, status="queued", message=None, last_error=None, finished_at=None, next_run_at=None
            )
            self.store.add_event(job_id, "info", "Job queued")
            return True

    def run_for_real(self, job_id: int):
        with self._lock:
            job = self.store.get_job(job_id)
            if not job:
                raise KeyError(job_id)
            thread = self._threads.get(job_id)
            if job["status"] in _ACTIVE or (thread and thread.is_alive()):
                raise ValueError("Pause the migration or wait for it to finish before editing it.")
            config = job["config"]
            options = config.setdefault("options", {})
            if not options.get("dry_run"):
                raise ValueError("This migration is not a dry run.")
            options["dry_run"] = False
            self.store.update_job(job_id, config=config)
            self.store.add_event(job_id, "info", "Dry run turned off")
            return self.resume(job_id)

    def pause(self, job_id: int):
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] == "running":
            with self._lock:
                control = self._controls.get(job_id)
            if control:
                control.stop("pause")
            return True
        if job["status"] == "queued":
            self.store.update_job(job_id, status="paused", finished_at=time.time())
            self.store.add_event(job_id, "info", "Job paused before starting")
            return True
        return False

    def cancel(self, job_id: int):
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] == "running":
            with self._lock:
                control = self._controls.get(job_id)
            if control:
                control.stop("cancel")
            return True
        if job["status"] == "queued":
            self.store.update_job(job_id, status="cancelled", finished_at=time.time(), next_run_at=None)
            self.store.add_event(job_id, "info", "Job cancelled before starting")
            return True
        return False

    def delete(self, job_id: int):
        job = self.store.get_job(job_id)
        if not job:
            return False
        if job["status"] == "running":
            self.cancel(job_id)
            with self._lock:
                thread = self._threads.get(job_id)
            if thread and thread is not threading.current_thread():
                thread.join()
        config = self._load_config(job, resolve=False)
        upload_dirs = self._upload_dirs(config) - self._other_job_upload_dirs(job_id)
        self.store.delete_job(job_id)
        for directory in upload_dirs:
            shutil.rmtree(directory, ignore_errors=True)
        with self._lock:
            self._controls.pop(job_id, None)
            self._threads.pop(job_id, None)
        return True

    def clone(self, job_id: int) -> int:
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        config = self._load_config(job, resolve=False)
        config.name = f"{config.name} (copy)"
        return self.create_job(config, draft=job["status"] == "not_started")

    def forget_progress(self, job_id: int):
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] == "running":
            raise ValueError("Cannot forget progress while the job is running.")
        self.store.ledger_reset(job_id)
        self.store.add_event(job_id, "info", "Migration progress forgotten")
        return True

    def _load_config(self, job, resolve=True) -> JobConfig:
        secrets = self.secretbox.decrypt(job.get("secrets_enc"))
        config = JobConfig.from_dict(job["config"], secrets)
        if resolve:
            accounts = load_accounts(self.store, self.secretbox)
            for kind, pair in config.endpoints.items():
                for side, endpoint in pair.items():
                    pair[side] = resolve_endpoint(
                        endpoint,
                        accounts,
                        self.token_manager,
                        write=(side == "dest"),
                        kind=kind,
                    )
        return config

    def _scheduler_loop(self):
        while not self._stop.is_set():
            try:
                self._schedule_once()
                self._sweep_upload_dirs_if_due()
            except BaseException:
                for job in self.store.list_jobs():
                    if job["status"] == "queued":
                        self.store.add_event(
                            job["id"], "error", "Scheduler error: " + traceback.format_exc()[-1500:]
                        )
                self._stop.wait(3)
            self._stop.wait(3)

    def _schedule_once(self):
        now = time.time()
        for job in self.store.list_jobs():
            if (
                job["status"] != "not_started"
                and job["status"] != "queued"
                and job.get("next_run_at")
                and job["next_run_at"] <= now
            ):
                self.store.update_job(job["id"], status="queued", next_run_at=None)
                self.store.add_event(job["id"], "info", "Scheduled sync run queued")
        with self._lock:
            running = sum(1 for thread in self._threads.values() if thread.is_alive())
            available = max(0, self.settings.max_concurrent_jobs - running)
            queued = [job for job in self.store.list_jobs() if job["status"] == "queued"]
            for job in queued[:available]:
                if job["id"] in self._threads and self._threads[job["id"]].is_alive():
                    continue
                thread = threading.Thread(
                    target=self._run_job, args=(job["id"],), daemon=True, name=f"job-{job['id']}"
                )
                self._threads[job["id"]] = thread
                thread.start()

    def _log(self, job_id, level, message):
        self.store.add_event(job_id, level, message)

    def _migration(self, job_id, kind, config, control):
        def log(level, message):
            return self._log(job_id, level, message)

        if kind == "settings":
            return SettingsMigration(self.store, job_id, config, control, log=log)
        if kind == "mail":
            kwargs = {"log": log}
            if self.mail_factory is MailMigration:
                kwargs["source_factory"] = functools.partial(
                    make_source, work_dir=self.settings.data_dir / "takeout"
                )
            return self.mail_factory(self.store, job_id, config, control, **kwargs)
        return self.dav_factory(self.store, job_id, kind, config, control, log=log)

    def _run_kind(self, job_id, kind, config, control):
        result = self._migration(job_id, kind, config, control).run()
        if (
            kind != "settings"
            and result.status == "completed_with_errors"
            and result.retryable > 0
            and not config.options.dry_run
            and not control.stopped
            and not control.aborted
        ):
            retryable = result.retryable
            self._log(
                job_id,
                "warning",
                f"{kind}: {retryable} item(s) failed on temporary errors; "
                f"retrying them in {RETRY_PASS_DELAY_SECONDS:.0f} s",
            )
            if control.sleep(RETRY_PASS_DELAY_SECONDS):
                return result
            result = self._migration(job_id, kind, config, control).run()
            self._log(job_id, "info", f"{kind}: retry pass finished with status {result.status}")
        return result

    def _run_job(self, job_id):
        control = RunControl()
        with self._lock:
            self._controls[job_id] = control
        job = self.store.get_job(job_id)
        if not job:
            return
        started = time.time()
        self.store.update_job(
            job_id, status="running", started_at=started, finished_at=None, message="Running", last_error=None
        )
        try:
            config = self._load_config(job)
            results = {}
            kinds = config.enabled_kinds()
            controls = {kind: control.child() for kind in kinds}
            with ThreadPoolExecutor(
                max_workers=max(1, len(kinds)), thread_name_prefix=f"job-{job_id}-task"
            ) as pool:
                futures = {
                    pool.submit(self._run_kind, job_id, kind, config, controls[kind]): kind for kind in kinds
                }
                for future, kind in ((future, futures[future]) for future in futures):
                    try:
                        result = future.result()
                    except RunStopped:
                        if control.aborted:
                            error = str(control.error or "Task aborted")
                            status = "paused" if isinstance(control.error, ReauthRequired) else "failed"
                        else:
                            error = None
                            status = "paused" if control.reason == "pause" else "cancelled"
                        result = TaskResult(status, error)
                    except BaseException as exc:
                        error = str(exc)
                        self._log(job_id, "error", f"{kind} task crashed: {traceback.format_exc()[-2000:]}")
                        result = TaskResult("failed", error)
                    results[kind] = result
            statuses = [result.status for result in results.values()]
            if "cancelled" in statuses or control.reason == "cancel":
                status = "cancelled"
            elif "paused" in statuses or control.reason == "pause":
                status = "paused"
            elif "failed" in statuses:
                status = "failed"
            elif "completed_with_errors" in statuses:
                status = "completed_with_errors"
            else:
                status = "completed"
            errors = [result.error for result in results.values() if result.error]
            error_text = "; ".join(errors)[:4000] or None
            updates = dict(
                status=status,
                finished_at=time.time(),
                last_error=error_text,
                message=status.replace("_", " ").capitalize(),
                run_count=job["run_count"] + 1,
            )
            sync_interval = config.options.sync_interval_minutes
            auth_error = any(
                "auth" in (error or "").lower() or "login" in (error or "").lower() for error in errors
            )
            if (
                sync_interval
                and status not in ("paused", "cancelled")
                and not (status == "failed" and auth_error)
            ):
                updates["next_run_at"] = time.time() + sync_interval * 60
            else:
                updates["next_run_at"] = None
            self.store.update_job(job_id, **updates)
            self._log(job_id, "info", f"Job {status.replace('_', ' ')}")
            self._notify_job_finished(job_id, status)
        except BaseException as exc:
            error = str(exc)
            summary = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-4000:]
            self._log(job_id, "error", f"Job crashed: {summary}")
            self.store.update_job(
                job_id,
                status="failed",
                finished_at=time.time(),
                last_error=error,
                message="Job failed",
                run_count=job["run_count"] + 1,
                next_run_at=None,
            )
            self._notify_job_finished(job_id, "failed")
        finally:
            with self._lock:
                self._controls.pop(job_id, None)

    def _notify_job_finished(self, job_id, status):
        try:
            self.notifier.job_finished(job_id, status=status)
        except Exception as exc:
            try:
                self._log(job_id, "warning", f"Notification enqueue failed ({type(exc).__name__})")
            except Exception:
                pass

    def api_job(self, job_id: int):
        job = self.store.get_job(job_id)
        if not job:
            return None
        return {
            "id": job["id"],
            "name": job["name"],
            "status": job["status"],
            "message": job.get("message"),
            "last_error": job.get("last_error"),
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "next_run_at": job.get("next_run_at"),
            "run_count": job.get("run_count"),
            "config": job["config"],
            "tasks": self.store.get_tasks(job_id),
            "scopes": self.store.get_scopes(job_id),
        }

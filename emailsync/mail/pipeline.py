"""Crash-safe coordinator and worker pool for mail migrations."""

import json
import queue
import threading
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from emailsync import db
from emailsync.errors import (
    AuthError,
    FatalError,
    ReauthRequired,
    RunStopped,
    ThrottledError,
    TransientError,
    wrap,
)
from emailsync.jobs.control import RunControl, TaskResult
from emailsync.jobs.retry import daily_limit_warning, retry_call
from emailsync.mail.cache import MailCache
from emailsync.mail.dest import make_dest
from emailsync.mail.index import DestIndex
from emailsync.mail.source import SourceState, make_source
from emailsync.mail.state import normalize_flags, plan_change
from emailsync.mail.twoway import TwoWayReconciler
from emailsync.options import JobConfig

MAX_BATCH_MESSAGES = 25
MAX_BATCH_BYTES = 20 * 1024 * 1024
META_BATCH_SIZE = 500
FLUSH_SECONDS = 2.0


@dataclass
class _WorkItem:
    scope: object
    uid: int
    source_key: str
    key: str
    folders: list[str]
    missing: list[str]
    flags: tuple[str, ...]
    internaldate: object
    size: int


class _Progress:
    def __init__(self, store, job_id, kind="mail"):
        self.store = store
        self.job_id = job_id
        self.kind = kind
        self.lock = threading.Lock()
        self.values = dict(
            total=0,
            already=0,
            copied=0,
            skipped=0,
            updated=0,
            copied_back=0,
            trashed=0,
            failed=0,
            bytes=0,
        )
        self.scopes = {}
        self.message = "Connecting"
        self.last_flush = 0.0

    def set_message(self, message):
        with self.lock:
            self.message = message
        self.flush()

    def set_scopes(self, scopes):
        with self.lock:
            self.scopes = scopes
        self.flush(force=True)

    def update_scope(self, name, **changes):
        with self.lock:
            row = self.scopes.setdefault(
                name, dict(total=0, already=0, copied=0, skipped=0, updated=0, failed=0, status="pending")
            )
            row.update(changes)
            for key in ("total", "already", "copied", "skipped", "updated", "failed"):
                if key in changes:
                    self.values[key] += changes[key] - row.get(f"_old_{key}", 0)
                    row[f"_old_{key}"] = changes[key]
        self.flush()

    def increment(self, name, field, amount=1):
        with self.lock:
            self.values[field] += amount
            if name != "__total__":
                row = self.scopes.setdefault(
                    name,
                    dict(total=0, already=0, copied=0, skipped=0, updated=0, failed=0, status="running"),
                )
                row[field] = row.get(field, 0) + amount
        self.flush()

    def total(self, name, amount):
        with self.lock:
            old = self.scopes.setdefault(
                name, dict(total=0, already=0, copied=0, skipped=0, updated=0, failed=0, status="pending")
            ).get("total", 0)
            self.values["total"] += amount - old
            self.scopes[name]["total"] = amount
        self.flush()

    def flush(self, force=False):
        now = time.monotonic()
        with self.lock:
            if not force and now - self.last_flush < FLUSH_SECONDS:
                return
            self.last_flush = now
            values = dict(self.values)
            scopes = {
                k: {field: val for field, val in v.items() if not field.startswith("_old_")}
                for k, v in self.scopes.items()
            }
            message = self.message
        self.store.update_task(self.job_id, self.kind, **values, message=message)
        self.store.save_scopes(self.job_id, self.kind, scopes)


class MailMigration:
    def __init__(
        self,
        store,
        job_id: int,
        config: JobConfig,
        control: RunControl,
        source_factory=make_source,
        dest_factory=make_dest,
        log=None,
    ):
        self.store = store
        self.job_id = job_id
        self.config = config
        self.control = control
        self.source_factory = source_factory
        self.dest_factory = dest_factory
        self.log = log or self._log
        self.options = config.options
        self.progress = _Progress(store, job_id)
        self.index = DestIndex(scope=self.options.dedup_scope)
        self._failed = 0
        self._retryable_failures = 0
        self._failure_lock = threading.Lock()
        self._state_not_found = 0
        self._state_ambiguous = 0
        self._state_error_count = 0
        self._state_summary_emitted = False
        self._two_way_paused = False
        self._two_way_pause_message = None
        self._queue = queue.Queue(maxsize=max(2, self.options.workers * 2))
        self._coordinator_source = None
        self._coordinator_dest = None
        self._run_started_at = 0.0

    def _log(self, level, message):
        self.store.add_event(self.job_id, level, message)

    def _say(self, message, level="info"):
        self.log(level, message)

    def _note_failure(self, scope_name, source_key, key, folders, error):
        wrapped_error = wrap(error) if isinstance(error, BaseException) else None
        if isinstance(wrapped_error, RunStopped):
            return
        retryable = isinstance(wrapped_error, TransientError) and not isinstance(
            wrapped_error, ThrottledError
        )
        text = str(error)[:1000]
        self.store.ledger_mark(
            self.job_id, "mail", source_key, db.FAILED, match_key=key, targets=folders, error=text
        )
        self.progress.increment(scope_name, "failed")
        with self._failure_lock:
            self._failed += 1
            if retryable:
                self._retryable_failures += 1

    def _retry(self, operation, connection=None):
        def waiting(message):
            self.progress.set_message(message)

        return retry_call(
            operation,
            self.control,
            connection=connection,
            on_wait=waiting,
            on_retry=lambda attempt, exc: self._say(
                f"Temporary server error; retry {attempt}: {exc}", "warning"
            ),
            on_throttle=lambda delay, _error: self._say(daily_limit_warning("Mail", delay), "warning"),
        )

    @staticmethod
    def _cache_endpoint_identity(endpoint):
        if endpoint is None:
            return None
        port = endpoint.effective_port() if endpoint.type in ("imap", "gmail") else endpoint.port
        identity = {
            "type": endpoint.type,
            "host": endpoint.host,
            "port": int(port or 0),
            "security": endpoint.security,
            "insecure_tls": bool(endpoint.insecure_tls),
            "username": endpoint.username,
        }
        if endpoint.type == "mbox":
            identity["files"] = sorted(endpoint.files)
        if endpoint.type == "jmap":
            url = str(endpoint.url or "").strip()
            if url and not url.startswith(("http://", "https://")):
                url = "https://" + url
            parsed = urlsplit(url)
            query = urlencode(
                [
                    (key, value)
                    for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                    if not any(
                        marker in key.lower()
                        for marker in (
                            "password",
                            "passwd",
                            "token",
                            "secret",
                            "credential",
                            "authorization",
                            "auth",
                            "api_key",
                            "api-key",
                        )
                    )
                ]
            )
            identity["url"] = urlunsplit(
                (parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, query, "")
            )
            identity["account_id"] = endpoint.account_id
        return identity

    def _prepare_mail_cache_identity(self):
        endpoints = self.config.endpoints.get("mail", {})
        identity = json.dumps(
            {side: self._cache_endpoint_identity(endpoints.get(side)) for side in ("source", "dest")},
            sort_keys=True,
        )
        job = self.store.get_job(self.job_id) or {}
        if job.get("mail_cache_identity") != identity:
            self.store.clear_mail_cache(self.job_id)
            self.store.update_job(self.job_id, mail_cache_identity=identity)

    def _connect(self, obj):
        return self._retry(obj.connect, obj)

    def _index_folder(self, dest, folder):
        self._retry(lambda: dest.index_folder(folder, self.index), dest)

    def _resolve_targets(self, dest, targets):
        names = []
        for target in targets:
            if self.control.stopped or self.control.aborted:
                break
            name, _exists = self._retry(
                lambda target=target: dest.resolve(target, create=not self.options.dry_run), dest
            )
            if name is not None and name not in names:
                names.append(name)
        return names

    @staticmethod
    def _baseline_info(flags, targets) -> str:
        return json.dumps(
            {
                "flags": sorted(normalize_flags(flags)),
                "src_targets": list(dict.fromkeys(targets)),
            },
            separators=(",", ":"),
        )

    @staticmethod
    def _read_baseline(row) -> tuple[frozenset[str] | None, list[str]]:
        row_targets = list(row.get("targets") or [])
        try:
            info = json.loads(row.get("info") or "")
        except (TypeError, ValueError):
            return None, row_targets
        if not isinstance(info, dict):
            return None, row_targets
        flags = info.get("flags")
        targets = info.get("src_targets")
        old_flags = (
            normalize_flags(flags)
            if isinstance(flags, list) and all(isinstance(flag, str) for flag in flags)
            else None
        )
        old_targets = (
            list(dict.fromkeys(targets))
            if isinstance(targets, list) and all(isinstance(target, str) for target in targets)
            else row_targets
        )
        return old_flags, old_targets

    @staticmethod
    def _select_copies(copies, dest_ref, target_folders=()) -> list:
        tokens = {token.strip().split(" ", 1)[0] for token in str(dest_ref or "").split(";") if token.strip()}
        target_folders = set(target_folders)
        candidates = [copy for copy in copies if copy.ref in tokens or copy.folders & target_folders]
        selected = [copy for copy in candidates if copy.ref in tokens]
        covered = {folder for copy in selected for folder in copy.folders}
        all_folders = {folder for copy in candidates for folder in copy.folders} & target_folders
        for folder in all_folders - covered:
            in_folder = [copy for copy in candidates if folder in copy.folders]
            if len(in_folder) == 1 and in_folder[0] not in selected:
                selected.append(in_folder[0])
                covered.update(in_folder[0].folders)
        return selected

    def _state_failure(self, source_key, error):
        self._state_error_count += 1
        if self._state_error_count <= 20:
            self._say(f"Flags/labels update failed for {source_key}: {str(error)}", "warning")

    def _emit_state_summaries(self):
        if self._state_summary_emitted:
            return
        self._state_summary_emitted = True
        if self._state_not_found:
            self._say(
                f"{self._state_not_found} already-copied message(s) weren't found in the destination; "
                "their flags and labels weren't updated",
                "warning",
            )
        if self._state_ambiguous:
            self._say(
                f"{self._state_ambiguous} message(s) had ambiguous destination copies; "
                "their flags and labels weren't updated",
                "warning",
            )
        if self._state_error_count > 20:
            self._say(
                f"{self._state_error_count - 20} additional flags/labels update warning(s) were suppressed",
                "warning",
            )

    def _reconcile_state_batch(self, dest, scope_name, entries):
        pending = []
        for row, source_state, newly_skipped in entries:
            source_key = row["source_key"]
            key = row.get("match_key") or ""
            if newly_skipped:
                old_flags = None
                old_targets = list(row.get("targets") or [])
            else:
                old_flags, old_targets = self._read_baseline(row)
            new_flags = normalize_flags(source_state.flags)
            new_targets = self._resolve_targets(dest, source_state.targets)
            for folder in dict.fromkeys([*old_targets, *new_targets]):
                self._index_folder(dest, folder)

            all_copies = self.index.copies(key)
            present_folders = {folder for copy in all_copies for folder in copy.folders}
            if not present_folders:
                self._state_not_found += 1
                continue
            target_folders = [*(row.get("targets") or []), *old_targets, *new_targets]
            copies = self._select_copies(all_copies, row.get("dest_ref"), target_folders)
            if not copies:
                self._state_ambiguous += 1
                continue
            remove_stale = self.options.remove_stale_labels and dest.can_remove
            change = plan_change(
                source_key,
                copies,
                present_folders,
                old_flags,
                new_flags,
                old_targets,
                new_targets,
                source_state.archived,
                remove_stale,
            )
            baseline = self._baseline_info(new_flags, new_targets)
            baseline_changed = old_flags is None or old_flags != new_flags or old_targets != new_targets
            final_targets = []
            removed = set(change.remove_folders)
            keep_targets = present_folders | set(change.add_folders)
            for target in [*(row.get("targets") or []), *new_targets]:
                if target in removed or target in final_targets:
                    continue
                if target in (row.get("targets") or []) or target in keep_targets:
                    final_targets.append(target)

            if change.empty and not baseline_changed:
                continue
            if change.empty:
                if not self.options.dry_run:
                    self.store.ledger_mark(
                        self.job_id,
                        "mail",
                        source_key,
                        row["status"],
                        match_key=key,
                        targets=final_targets,
                        info=baseline,
                        error=None,
                    )
                continue
            if self.options.dry_run:
                self.progress.increment(scope_name, "updated")
                continue
            pending.append((row, change, baseline, final_targets))

        if not pending or self.options.dry_run:
            return
        changes = [entry[1] for entry in pending]
        run_stopped = False
        try:
            errors = dest.apply_state(changes, retry=lambda fn: self._retry(fn, dest)) or {}
        except (AuthError, FatalError):
            raise
        except Exception as exc:
            error = wrap(exc)
            if isinstance(error, (AuthError, FatalError)):
                raise error from exc
            run_stopped = isinstance(error, RunStopped)
            errors = {change.source_key: error for change in changes}

        for row, change, baseline, targets in pending:
            error = errors.get(change.source_key)
            if error:
                if run_stopped:
                    continue
                error_text = str(error)
                retryable = isinstance(error, TransientError) and not isinstance(
                    error, (ThrottledError, RunStopped)
                )
                self.store.ledger_mark(
                    self.job_id, "mail", change.source_key, row["status"], error=error_text
                )
                with self._failure_lock:
                    self._failed += 1
                    if retryable:
                        self._retryable_failures += 1
                self._state_failure(change.source_key, error_text)
                continue
            self.store.ledger_mark(
                self.job_id,
                "mail",
                change.source_key,
                row["status"],
                match_key=row.get("match_key"),
                targets=targets,
                info=baseline,
                error=None,
            )
            self.progress.increment(scope_name, "updated")

    def _enqueue(self, batch):
        while not self.control.stopped and not self.control.aborted:
            try:
                self._queue.put(batch, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def _scan_scope(self, src, dest, scope):
        if self.control.stopped or self.control.aborted:
            return
        self.progress.set_message(f"Scanning {scope.name}")
        self.progress.update_scope(scope.name, status="running")
        validity, uids = self._retry(lambda: src.open_scope(scope), src)
        if validity is None:
            return
        self.progress.total(scope.name, len(uids))
        source_keys = [f"{scope.name}|{validity}|{uid}" for uid in uids]
        rows = self.store.ledger_get_many(self.job_id, "mail", source_keys)
        work = []
        work_bytes = 0
        for uid_chunk_start in range(0, len(uids), META_BATCH_SIZE):
            if self.control.stopped or self.control.aborted:
                break
            chunk = uids[uid_chunk_start : uid_chunk_start + META_BATCH_SIZE]
            metadata_uids = []
            settled_rows = []
            skipped_rows = []
            for uid in chunk:
                row = rows.get(f"{scope.name}|{validity}|{uid}")
                if row and row["status"] in db.SETTLED:
                    targets = row.get("targets") or []
                    for target in targets:
                        self._index_folder(dest, target)
                    self.index.account_for(row.get("match_key") or "", targets)
                    self.progress.increment(scope.name, "already")
                    if self.options.sync_flags_labels and not self.options.two_way:
                        settled_rows.append((uid, row))
                else:
                    metadata_uids.append(uid)
            metas = (
                self._retry(lambda uids=metadata_uids: src.fetch_meta(scope, uids), src) or {}
                if metadata_uids
                else {}
            )
            for uid in metadata_uids:
                if self.control.stopped or self.control.aborted:
                    break
                meta = metas.get(uid)
                source_key = f"{scope.name}|{validity}|{uid}"
                if meta is None:
                    self._note_failure(scope.name, source_key, None, None, "message vanished from source")
                    continue
                if meta.deleted and self.options.skip_deleted:
                    self.progress.increment(scope.name, "skipped")
                    continue
                if not meta.targets:
                    continue
                folder_keys = self._resolve_targets(dest, meta.targets)
                if self.options.dedup_scope == "folder" and getattr(dest, "index_mode", "lazy") != "all":
                    for folder in folder_keys:
                        self._index_folder(dest, folder)
                missing = self.index.decide(meta.key, folder_keys)
                if not missing:
                    self.store.ledger_mark(
                        self.job_id, "mail", source_key, db.SKIPPED, match_key=meta.key, targets=folder_keys
                    )
                    self.progress.increment(scope.name, "skipped")
                    if self.options.sync_flags_labels and not self.options.two_way:
                        skipped_rows.append(
                            (
                                {
                                    "source_key": source_key,
                                    "status": db.SKIPPED,
                                    "match_key": meta.key,
                                    "targets": folder_keys,
                                    "dest_ref": None,
                                    "info": None,
                                },
                                SourceState(tuple(meta.flags), list(meta.targets), meta.archived),
                                True,
                            )
                        )
                    continue
                if self.options.dry_run:
                    self.progress.increment(scope.name, "copied")
                    continue
                item = _WorkItem(
                    scope,
                    uid,
                    source_key,
                    meta.key,
                    folder_keys,
                    missing,
                    tuple(meta.flags),
                    meta.internaldate,
                    meta.size,
                )
                if work and (len(work) >= MAX_BATCH_MESSAGES or work_bytes + item.size > MAX_BATCH_BYTES):
                    if not self._enqueue(work):
                        return
                    work, work_bytes = [], 0
                work.append(item)
                work_bytes += max(0, item.size)
            if (
                self.options.sync_flags_labels
                and not self.options.two_way
                and not self.control.stopped
                and not self.control.aborted
            ):
                state_rows = []
                if settled_rows:
                    source_states = (
                        self._retry(
                            lambda uids=[uid for uid, _row in settled_rows]: src.fetch_state(scope, uids),
                            src,
                        )
                        or {}
                    )
                    state_rows.extend(
                        (row, source_states[uid], False) for uid, row in settled_rows if uid in source_states
                    )
                state_rows.extend(skipped_rows)
                if state_rows:
                    self._reconcile_state_batch(dest, scope.name, state_rows)
        if work and not self.control.stopped and not self.control.aborted:
            self._enqueue(work)
        self.progress.update_scope(scope.name, status="done" if not self.control.stopped else "paused")

    def _worker(self, worker_id):
        src = self.source_factory(self.config.endpoints["mail"]["source"], self.options)
        dest = self.dest_factory(self.config.endpoints["mail"]["dest"], self.options)
        connected = False
        try:
            while not self.control.stopped and not self.control.aborted:
                try:
                    batch = self._queue.get(timeout=0.2)
                except queue.Empty:
                    if getattr(self, "_producer_done", False):
                        break
                    continue
                if batch is None:
                    self._queue.task_done()
                    break
                if self.control.stopped or self.control.aborted:
                    self._queue.task_done()
                    continue
                try:
                    if not connected:
                        self._connect(src)
                        self._connect(dest)
                        connected = True
                    self.progress.set_message("Copying")
                    self._copy_batch(src, dest, batch)
                except (AuthError, FatalError) as exc:
                    self.control.abort(exc)
                except RunStopped:
                    pass
                except BaseException as exc:
                    error = wrap(exc)
                    if isinstance(error, (AuthError, FatalError)):
                        self.control.abort(error)
                    else:
                        for item in batch:
                            self._note_failure(
                                item.scope.name, item.source_key, item.key, item.folders, error
                            )
                finally:
                    self._queue.task_done()
        finally:
            for obj in (src, dest):
                try:
                    obj.close()
                except Exception:
                    pass

    def _copy_batch(self, src, dest, batch):
        scope = batch[0].scope
        uids = [item.uid for item in batch]
        try:
            bodies = self._retry(lambda: src.fetch_bodies(scope, uids), src) or {}
        except (AuthError, FatalError):
            raise
        except RunStopped:
            return
        except BaseException as exc:
            error = wrap(exc)
            for item in batch:
                self._note_failure(item.scope.name, item.source_key, item.key, item.folders, error)
            return
        for item in batch:
            if self.control.stopped or self.control.aborted:
                return
            raw = bodies.get(item.uid)
            if raw is None:
                self._note_failure(
                    item.scope.name, item.source_key, item.key, item.folders, "message vanished from source"
                )
                continue
            self.store.ledger_mark(
                self.job_id,
                "mail",
                item.source_key,
                db.UPLOADING,
                match_key=item.key,
                targets=item.folders,
                count_attempt=True,
            )
            try:
                done = {}
                ref = self._retry(
                    lambda item=item, raw=raw, done=done: dest.upload(
                        raw,
                        item.missing,
                        item.flags,
                        item.internaldate,
                        item.key,
                        self.index,
                        done=done,
                    ),
                    dest,
                )
                if self.control.stopped or self.control.aborted:
                    return
                self.store.ledger_mark(
                    self.job_id,
                    "mail",
                    item.source_key,
                    db.DONE,
                    match_key=item.key,
                    targets=item.folders,
                    dest_ref=ref,
                    info=self._baseline_info(item.flags, item.folders),
                )
                self.progress.increment(item.scope.name, "copied")
                self.progress.increment(item.scope.name, "bytes", len(raw))
                if self.options.two_way:
                    self.store.pairs_put_many(
                        self.job_id,
                        [
                            dict(
                                key=item.key,
                                state="synced",
                                src_folders=item.folders,
                                src_flags=normalize_flags(item.flags),
                                dst_folders=item.folders,
                                dst_flags=normalize_flags(item.flags),
                            )
                        ],
                    )
            except (AuthError, FatalError) as exc:
                self.control.abort(exc)
                return
            except RunStopped:
                return
            except BaseException as exc:
                self._note_failure(item.scope.name, item.source_key, item.key, item.folders, wrap(exc))

    def _note_two_way_failure(self, error):
        if (
            self.control.stopped
            or self.control.aborted
            or (isinstance(error, BaseException) and isinstance(wrap(error), RunStopped))
        ):
            return
        with self._failure_lock:
            self._failed += 1

    def _verify(self):
        self.progress.set_message("Verifying destination")
        endpoint = self.config.endpoints["mail"]["dest"]
        dest = self.dest_factory(endpoint, self.options)
        try:
            dest.cache = MailCache(
                self.store,
                self.job_id,
                "dest",
                full=False,
                log=getattr(self, "_cache_log", self._say),
            )
        except AttributeError:
            pass
        try:
            self._connect(dest)
            index = DestIndex(scope=self.options.dedup_scope)
            rows = self.store.ledger_items(self.job_id, "mail", limit=None)
            pairs = self.store.pairs_get_all(self.job_id) if self.options.two_way else {}
            targets = {target for row in rows if row["status"] in db.SETTLED for target in row["targets"]}
            if (
                getattr(dest, "index_mode", "lazy") == "all"
                or self.options.dedup_scope == "account"
                or self.options.two_way
            ):
                self._retry(lambda: dest.index_all(index), dest)
            else:
                for target in targets:
                    self._retry(lambda target=target: dest.index_folder(target, index), dest)
            missing_count = 0
            verified_keys = set()
            for row in rows:
                if row["status"] not in db.SETTLED:
                    continue
                key = row.get("match_key") or ""
                if self.options.two_way:
                    if key in verified_keys:
                        continue
                    verified_keys.add(key)
                    pair = pairs.get(key)
                    if not pair or not pair.get("dst_folders"):
                        continue
                    if float(pair.get("updated_at") or 0) < self._run_started_at:
                        continue
                    row_targets = pair["dst_folders"]
                else:
                    row_targets = row["targets"]
                missing = index.decide(key, row_targets)
                if missing:
                    self.store.ledger_mark(
                        self.job_id,
                        "mail",
                        row["source_key"],
                        db.FAILED,
                        error="missing in destination after copy (verify)",
                    )
                    missing_count += 1
            if missing_count:
                self._say(
                    f"Verification marked {missing_count} missing destination item(s) failed", "warning"
                )
                with self._failure_lock:
                    self._failed += missing_count
        finally:
            dest.close()

    def run(self) -> TaskResult:
        self._run_started_at = time.time()
        job = self.store.get_job(self.job_id) or {}
        hours = self.options.full_check_hours
        last_full_check = job.get("last_full_check_at")
        self._full_check = (
            not last_full_check or hours == 0 or self._run_started_at - last_full_check >= hours * 3600
        )
        if self._full_check and hours == 0:
            self._say("Full check: re-reading all folders (every run)")
        elif self._full_check:
            self._say(f"Full check: re-reading all folders (scheduled every {hours} h)")
        else:
            self._say("Quick check: only changes since the last run were read")
        self.store.reset_task(self.job_id, "mail", "running")
        self.progress.flush(force=True)
        self._prepare_mail_cache_identity()
        self._coordinator_source = self.source_factory(self.config.endpoints["mail"]["source"], self.options)
        if hasattr(self._coordinator_source, "on_status"):
            self._coordinator_source.on_status = self.progress.set_message
        if hasattr(self._coordinator_source, "on_log"):
            self._coordinator_source.on_log = self._say
        self._coordinator_dest = self.dest_factory(self.config.endpoints["mail"]["dest"], self.options)
        unsupported_fallback_logged = set()

        def cache_log(message):
            reason = "server doesn't support change tracking"
            if reason in message:
                if reason in unsupported_fallback_logged:
                    return
                unsupported_fallback_logged.add(reason)
            self._say(message)

        self._cache_log = cache_log
        for obj, side in (
            (self._coordinator_source, "source"),
            (self._coordinator_dest, "dest"),
        ):
            try:
                obj.cache = MailCache(self.store, self.job_id, side, full=self._full_check, log=cache_log)
            except AttributeError:
                pass
        workers = []
        try:
            self.progress.set_message("Connecting to source and destination")
            self._connect(self._coordinator_source)
            self._connect(self._coordinator_dest)
            scopes = self._retry(self._coordinator_source.scopes, self._coordinator_source) or []
            if self.options.two_way:
                scopes = [scope for scope in scopes if scope.target != "@trash"]
            self.progress.set_scopes(
                {
                    scope.name: dict(
                        total=0,
                        already=0,
                        copied=0,
                        skipped=0,
                        updated=0,
                        failed=0,
                        status="pending",
                    )
                    for scope in scopes
                }
            )
            if self.options.remove_stale_labels and not self._coordinator_dest.can_remove:
                self._say(
                    "Stale-label removal was requested, but the destination server lacks UIDPLUS; "
                    "removed labels will be kept",
                    "warning",
                )
            if (
                getattr(self._coordinator_dest, "index_mode", "lazy") == "all"
                or self.options.dedup_scope == "account"
                or self.options.two_way
            ):
                self.progress.set_message("Indexing destination…")
                self._retry(lambda: self._coordinator_dest.index_all(self.index), self._coordinator_dest)
            reconciler = None
            baseline_after_copy = False
            if self.options.two_way:
                reconciler = TwoWayReconciler(
                    self.store,
                    self.job_id,
                    self._coordinator_source,
                    self._coordinator_dest,
                    self.options,
                    self._retry,
                    self.progress,
                    self._say,
                    self._note_two_way_failure,
                )
                job = self.store.get_job(self.job_id)
                if self.options.dry_run:
                    if job.get("twoway_baseline_at"):
                        reconciler.reconcile(plan_only=True)
                    else:
                        self._say("Two-way baseline will be recorded on the first real run")
                elif job.get("twoway_baseline_at"):
                    if reconciler.reconcile():
                        self._two_way_paused = True
                        pending = self.store.get_pending_deletions(self.job_id, "mail")
                        self._two_way_pause_message = f"{len(pending)} messages would be moved to Trash; review and apply on the job page"
                    self.index = DestIndex(scope=self.options.dedup_scope)
                    self._retry(lambda: self._coordinator_dest.index_all(self.index), self._coordinator_dest)
                else:
                    baseline_after_copy = True
            if not self.options.dry_run:
                self._producer_done = False
                for worker_id in range(self.options.workers):
                    thread = threading.Thread(
                        target=self._worker,
                        args=(worker_id,),
                        daemon=True,
                        name=f"mail-worker-{self.job_id}-{worker_id}",
                    )
                    thread.start()
                    workers.append(thread)
            for scope in scopes:
                if self.control.stopped or self.control.aborted:
                    break
                self._scan_scope(self._coordinator_source, self._coordinator_dest, scope)
            self._producer_done = True
            if not self.options.dry_run:
                for _ in workers:
                    while not self.control.stopped and not self.control.aborted:
                        try:
                            self._queue.put(None, timeout=0.2)
                            break
                        except queue.Full:
                            continue
                for thread in workers:
                    thread.join()
            if baseline_after_copy and not self.control.stopped and not self.control.aborted:
                reconciler.reconcile(baseline=True)
                self.store.update_job(self.job_id, twoway_baseline_at=time.time())
            self._emit_state_summaries()
            if self.control.aborted:
                error = str(self.control.error or "Task aborted")
                status = "paused" if isinstance(self.control.error, ReauthRequired) else "failed"
            elif self.control.stopped:
                error = None
                status = "paused" if self.control.reason == "pause" else "cancelled"
            else:
                error = None
                if self.options.verify and not self.options.dry_run:
                    self._verify()
                with self._failure_lock:
                    status = (
                        "paused"
                        if self._two_way_paused
                        else "completed_with_errors"
                        if self._failed
                        else "completed"
                    )
                if self._two_way_paused:
                    error = self._two_way_pause_message
            self.progress.set_message(status.replace("_", " ").capitalize())
            self.progress.flush(force=True)
            self.store.update_task(
                self.job_id,
                "mail",
                status=status,
                message=error or self.progress.message,
                finished_at=time.time(),
            )
            if self._full_check and status in ("completed", "completed_with_errors"):
                self.store.update_job(self.job_id, last_full_check_at=self._run_started_at)
            retryable = self._retryable_failures if status in ("completed", "completed_with_errors") else 0
            return TaskResult(status, error, retryable=retryable)
        except (AuthError, FatalError) as exc:
            error = str(exc)
            self._say(error, "error")
            self.control.abort(exc)
            for thread in workers:
                thread.join(timeout=1)
            self.progress.flush(force=True)
            status = "paused" if isinstance(exc, ReauthRequired) else "failed"
            self.store.update_task(self.job_id, "mail", status=status, message=error, finished_at=time.time())
            return TaskResult(status, error)
        except BaseException as exc:
            if self.control.stopped or self.control.aborted or isinstance(wrap(exc), RunStopped):
                for thread in workers:
                    thread.join()
                if self.control.aborted:
                    error = str(self.control.error or "Task aborted")
                    status = "paused" if isinstance(self.control.error, ReauthRequired) else "failed"
                else:
                    error = None
                    status = "paused" if self.control.reason == "pause" else "cancelled"
                self.progress.set_message(status.replace("_", " ").capitalize())
                self.progress.flush(force=True)
                self.store.update_task(
                    self.job_id,
                    "mail",
                    status=status,
                    message=error or self.progress.message,
                    finished_at=time.time(),
                )
                return TaskResult(status, error)
            error = str(wrap(exc))
            self._say(error, "error")
            self.progress.flush(force=True)
            self.store.update_task(
                self.job_id, "mail", status="failed", message=error, finished_at=time.time()
            )
            return TaskResult("failed", error)
        finally:
            self._producer_done = True
            for obj in (self._coordinator_source, self._coordinator_dest):
                try:
                    obj.close()
                except Exception:
                    pass

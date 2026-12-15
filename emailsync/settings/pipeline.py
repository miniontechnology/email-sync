"""Crash-safe migration of Sieve scripts, vacation replies, and signatures."""

import hashlib
import json
import threading
import time
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP

from emailsync import db
from emailsync.connectors.jmap import SIEVE, VACATIONRESPONSE, JmapClient
from emailsync.errors import AuthError, FatalError, PermanentError, ReauthRequired, wrap
from emailsync.jobs.control import TaskResult
from emailsync.jobs.retry import retry_call
from emailsync.options import JobConfig
from emailsync.settings.managesieve import ManageSieveClient
from emailsync.settings.model import SieveScript, Signature, Vacation

_PROGRESS_SCOPE = "Account settings"
_VACATION_SCRIPT = "email-sync vacation"
_VACATION_KEY = "vacation:response"


class _SettingsProgress:
    def __init__(self, store, job_id):
        self.store = store
        self.job_id = job_id
        self.lock = threading.Lock()
        self.values = dict(total=0, already=0, copied=0, skipped=0, failed=0)
        self.scopes = {}
        self.message = "Connecting"
        self.last_flush = 0.0

    def set_total(self, total):
        with self.lock:
            self.values["total"] = total
            self.scopes = {
                _PROGRESS_SCOPE: dict(
                    total=total,
                    already=0,
                    copied=0,
                    skipped=0,
                    failed=0,
                    status="running",
                )
            }
        self.flush(force=True)

    def set_message(self, message):
        with self.lock:
            self.message = message
        self.flush()

    def update(self, field):
        with self.lock:
            self.values[field] += 1
            scope = self.scopes.setdefault(
                _PROGRESS_SCOPE,
                dict(total=0, already=0, copied=0, skipped=0, failed=0, status="running"),
            )
            scope[field] += 1
        self.flush()

    def flush(self, force=False):
        with self.lock:
            now = time.monotonic()
            if not force and now - self.last_flush < 1.0:
                return
            self.last_flush = now
            values = dict(self.values)
            scopes = {name: dict(scope) for name, scope in self.scopes.items()}
            message = self.message
        self.store.update_task(self.job_id, "settings", **values, message=message)
        self.store.save_scopes(self.job_id, "settings", scopes)

    def finish(self, status, error=None):
        with self.lock:
            self.message = error or status.replace("_", " ").capitalize()
            scope = self.scopes.get(_PROGRESS_SCOPE)
            if scope is not None:
                scope["status"] = status
        self.flush(force=True)


class SettingsMigration:
    def __init__(
        self,
        store,
        job_id: int,
        config: JobConfig,
        control,
        log=None,
        source_factory=None,
        dest_factory=None,
    ):
        self.store = store
        self.job_id = job_id
        self.config = config
        self.control = control
        self.log = log or (lambda level, message: store.add_event(job_id, level, message))
        self.source_factory = source_factory
        self.dest_factory = dest_factory
        self.options = config.options
        self.progress = _SettingsProgress(store, job_id)
        self.failed = 0
        self._ledger_rows = {}

    def _retry(self, operation, connection=None):
        return retry_call(
            operation,
            self.control,
            connection=connection,
            on_wait=self.progress.set_message,
            on_retry=lambda attempt, error: self.log(
                "warning", f"Temporary server error; retry {attempt}: {error}"
            ),
        )

    @staticmethod
    def _capture_read(operation):
        try:
            return operation(), None
        except (AuthError, FatalError):
            raise
        except BaseException as exc:
            return None, exc

    @staticmethod
    def _raise(error):
        raise error

    @staticmethod
    def _make_client(endpoint):
        if endpoint.type == "jmap":
            return JmapClient(endpoint)
        if endpoint.type == "managesieve":
            return ManageSieveClient(endpoint)
        raise ValueError(f"Unsupported account-settings endpoint {endpoint.type!r}")

    def _build_client(self, endpoint, factory):
        if factory is not None:
            return factory(endpoint, "settings")
        return self._make_client(endpoint)

    def _connect(self, client, endpoint):
        if endpoint.type == "jmap":
            return client.connect(SIEVE)
        return client.connect()

    @staticmethod
    def _has_capability(client, capability):
        method = getattr(client, "has_capability", None)
        return bool(method and method(capability))

    @staticmethod
    def _value(item, name, default=None):
        if isinstance(item, dict):
            return item.get(name, default)
        return getattr(item, name, default)

    @staticmethod
    def _text(value):
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8")
        return str(value)

    @staticmethod
    def _digest(value):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_script(content):
        return content.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")

    @staticmethod
    def _vacation_payload(vacation):
        return {
            "isEnabled": bool(vacation.enabled),
            "subject": vacation.subject,
            "textBody": vacation.text_body,
            "htmlBody": vacation.html_body,
            "fromDate": vacation.from_date,
            "toDate": vacation.to_date,
        }

    @staticmethod
    def _vacation_from_record(record):
        record = record or {}
        return Vacation(
            enabled=bool(record.get("isEnabled")),
            subject=record.get("subject"),
            text_body=record.get("textBody"),
            html_body=record.get("htmlBody"),
            from_date=record.get("fromDate"),
            to_date=record.get("toDate"),
        )

    @staticmethod
    def _normalized_vacation(record):
        return {
            "isEnabled": bool(record.get("isEnabled")),
            "subject": record.get("subject") or "",
            "textBody": record.get("textBody") or "",
            "htmlBody": record.get("htmlBody") or "",
            "fromDate": record.get("fromDate"),
            "toDate": record.get("toDate"),
        }

    def _read_scripts(self, client, endpoint):
        method = client.sieve_scripts if endpoint.type == "jmap" else client.scripts
        records = self._retry(method, client) or []
        scripts = []
        for record in records:
            name = self._text(self._value(record, "name", ""))
            error = self._value(record, "error")
            if error:
                scripts.append({"name": name, "error": self._text(error)})
                continue
            content = self._text(self._value(record, "content", ""))
            scripts.append(
                {
                    "id": self._value(record, "id"),
                    "script": SieveScript(
                        name=name,
                        content=content,
                        active=bool(
                            self._value(
                                record,
                                "active",
                                self._value(record, "isActive", False),
                            )
                        ),
                    ),
                }
            )
        return scripts

    def _source_signatures(self, identities):
        by_email = {}
        for identity in identities:
            text = identity.get("textSignature")
            html = identity.get("htmlSignature")
            if not text and not html:
                continue
            signature = Signature(
                email=self._text(identity.get("email")),
                name=self._text(identity.get("name")),
                text=text,
                html=html,
            )
            by_email.setdefault(signature.email.casefold(), []).append(
                (
                    identity.get("id"),
                    signature,
                )
            )
        signatures = []
        conflicts = []
        for group in by_email.values():
            variants = {(signature.text or "", signature.html or "") for _, signature in group}
            if len(variants) > 1:
                conflicts.append(group[0][1].email)
            else:
                signatures.append(group[0])
        return signatures, conflicts

    def _mark_ledger(
        self,
        source_key,
        status,
        *,
        match_key=None,
        dest_ref=None,
        error=None,
    ):
        old = self._ledger_rows.get(source_key, {})
        if not self.options.dry_run:
            self.store.ledger_mark(
                self.job_id,
                "settings",
                source_key,
                status,
                match_key=match_key,
                dest_ref=dest_ref,
                error=error,
            )
        self._ledger_rows[source_key] = {
            **old,
            "source_key": source_key,
            "status": status,
            "match_key": match_key if match_key is not None else old.get("match_key"),
            "dest_ref": dest_ref if dest_ref is not None else old.get("dest_ref"),
            "error": error,
        }

    def _mark_skipped(self, source_key, message=None):
        self._mark_ledger(source_key, db.SKIPPED, error=message)
        self.progress.update("skipped")

    def _mark_already(self, source_key, *, owned=False, match_key=None, dest_ref=None):
        if owned:
            self._mark_ledger(
                source_key,
                db.DONE,
                match_key=match_key,
                dest_ref=dest_ref,
                error=None,
            )
        else:
            self._mark_ledger(source_key, db.SKIPPED, error=None)
        self.progress.update("already")

    def _mark_failed(self, source_key, error, dest_ref=None):
        wrapped = wrap(error)
        message = str(wrapped)[:1000]
        self._mark_ledger(source_key, db.FAILED, dest_ref=dest_ref, error=message)
        self.failed += 1
        self.progress.update("failed")
        self.log("error", f"Account settings item {source_key} failed: {message}")

    def _handle_item(self, source_key, operation, dest_ref=None):
        if self.control.stopped or self.control.aborted:
            return
        try:
            operation()
        except (AuthError, FatalError):
            raise
        except BaseException as exc:
            self._mark_failed(source_key, exc, dest_ref)

    def _write_ledger_after_copy(self, source_key, digest, dest_name):
        self._mark_ledger(
            source_key,
            db.DONE,
            match_key=digest,
            dest_ref=dest_name,
            error=None,
        )

    def _active_script(self, scripts):
        return next(
            (item for item in scripts if item.get("script") and item["script"].active),
            None,
        )

    def _is_owned_script(self, item):
        script = item["script"]
        digest = self._digest(self._normalize_script(script.content))
        return any(
            row.get("dest_ref") == script.name and row.get("match_key") == digest
            for row in self._ledger_rows.values()
            if row.get("source_key", "").startswith(("sieve:", "vacation:"))
        )

    def _activate_script(self, client, endpoint, item):
        script = item["script"]
        if endpoint.type == "jmap":
            script_id = item.get("id")
            if not script_id:
                raise ValueError(f"JMAP script {script.name!r} has no id to activate")
            result = self._retry(lambda: client.activate_sieve_script(script_id), client)
        else:
            result = self._retry(lambda: client.set_active(script.name), client)
        if result is None and (self.control.stopped or self.control.aborted):
            return
        for other in self._all_scripts:
            other["script"] = SieveScript(
                other["script"].name,
                other["script"].content,
                other["script"].name == script.name,
            )

    def _maybe_activate(self, active, target, scripts, client, endpoint, *, allow_owned_active=True):
        if not active:
            return
        current = self._active_script(scripts)
        if current and current["script"].name == target["script"].name:
            return
        if any(item.get("error") for item in scripts):
            self.log(
                "warning",
                f"Unable to verify the active Sieve script; leaving {target['script'].name!r} inactive.",
            )
            return
        if current and not self._is_owned_script(current):
            self.log(
                "warning",
                f"Leaving account-settings script {current['script'].name!r} active; "
                f"it is not a copy from this job, so {target['script'].name!r} remains inactive.",
            )
            return
        if current and not allow_owned_active:
            self.log(
                "warning",
                f"Leaving account-settings script {current['script'].name!r} active; "
                f"it is a filter, so {target['script'].name!r} remains inactive.",
            )
            return
        if self.options.dry_run:
            self.log("info", f"Would activate Sieve script {target['script'].name!r}.")
            for other in scripts:
                other["script"] = SieveScript(
                    other["script"].name,
                    other["script"].content,
                    other["script"].name == target["script"].name,
                )
        else:
            self._activate_script(client, endpoint, target)

    def _upsert_script(
        self,
        source_key,
        source_name,
        content,
        active,
        scripts,
        client,
        endpoint,
        *,
        allow_owned_active=True,
    ):
        row = self._ledger_rows.get(source_key, {})
        jmap_managed_reserved = (
            endpoint.type == "jmap"
            and self._has_capability(client, VACATIONRESPONSE)
            and source_name == "managed"
        )
        desired_name = "managed (migrated)" if jmap_managed_reserved else source_name
        if jmap_managed_reserved:
            self.log(
                "info",
                "Using 'managed (migrated)' instead of the JMAP-managed 'managed' script.",
            )
        prior_name = row.get("dest_ref") if row.get("match_key") else None
        if jmap_managed_reserved and prior_name == "managed":
            prior_name = None
        target_name = prior_name or desired_name
        unreadable = {item["name"]: item["error"] for item in scripts if item.get("error")}
        if target_name in unreadable:
            raise PermanentError(
                f"Unable to read destination Sieve script {target_name!r}: {unreadable[target_name]}"
            )
        by_name = {item["script"].name: item for item in scripts if item.get("script")}
        current = by_name.get(target_name)
        normalized_content = self._normalize_script(content)
        digest = self._digest(normalized_content)
        owned = bool(prior_name and row.get("match_key"))

        if current and self._normalize_script(current["script"].content) == normalized_content:
            self._maybe_activate(
                active,
                current,
                scripts,
                client,
                endpoint,
                allow_owned_active=allow_owned_active,
            )
            self._mark_already(
                source_key,
                owned=owned,
                match_key=digest if owned else None,
                dest_ref=target_name if owned else None,
            )
            return

        if (
            owned
            and current
            and self._digest(self._normalize_script(current["script"].content)) != row["match_key"]
        ):
            self.log(
                "warning",
                f"Destination Sieve script {target_name!r} was edited after this job copied it; "
                "leaving the user's version unchanged.",
            )
            self._mark_skipped(source_key, "destination script was edited")
            return

        if current and not owned:
            migrated_name = "managed (migrated)" if source_name == "managed" else f"{source_name} (migrated)"
            if target_name != migrated_name:
                self.log(
                    "warning",
                    f"Destination already has a different Sieve script named {target_name!r}; "
                    f"copying this script as {migrated_name!r}.",
                )
                target_name = migrated_name
                if target_name in unreadable:
                    raise PermanentError(
                        f"Unable to read destination Sieve script {target_name!r}: "
                        f"{unreadable[target_name]}"
                    )
                current = by_name.get(target_name)
                row = self._ledger_rows.get(source_key, {})
                owned = bool(row.get("dest_ref") == target_name and row.get("match_key"))
                if current and self._normalize_script(current["script"].content) == normalized_content:
                    self._maybe_activate(
                        active,
                        current,
                        scripts,
                        client,
                        endpoint,
                        allow_owned_active=allow_owned_active,
                    )
                    self._mark_already(
                        source_key,
                        owned=owned,
                        match_key=digest if owned else None,
                        dest_ref=target_name if owned else None,
                    )
                    return
                if (
                    owned
                    and current
                    and self._digest(self._normalize_script(current["script"].content)) != row["match_key"]
                ):
                    self.log(
                        "warning",
                        f"Destination Sieve script {target_name!r} was edited after this job copied it; "
                        "leaving the user's version unchanged.",
                    )
                    self._mark_skipped(source_key, "destination script was edited")
                    return
            if current and not owned:
                self.log(
                    "warning",
                    f"Destination Sieve script {target_name!r} also exists with different content; "
                    "leaving it unchanged.",
                )
                self._mark_skipped(source_key, "destination script name collision")
                return

        updating = current is not None and owned
        if self.options.dry_run:
            action = "update" if updating else "copy"
            self.log("info", f"Would {action} Sieve script {target_name!r}.")
            self.progress.update("copied")
            item = current or {
                "id": None,
                "script": SieveScript(target_name, content, False),
            }
            item["script"] = SieveScript(target_name, content, False)
            if item not in scripts:
                scripts.append(item)
            self._write_ledger_after_copy(source_key, digest, target_name)
            self._maybe_activate(
                active,
                item,
                scripts,
                client,
                endpoint,
                allow_owned_active=allow_owned_active,
            )
            return

        if endpoint.type == "jmap":
            script_id = current.get("id") if current else None
            write_result = self._retry(
                lambda: client.set_sieve_script(
                    target_name,
                    content,
                    script_id=script_id,
                    activate=False,
                ),
                client,
            )
        else:
            write_result = self._retry(lambda: client.put_script(target_name, content), client)
        if write_result is None and (self.control.stopped or self.control.aborted):
            return
        new_id = write_result if endpoint.type == "jmap" else None
        item = current or {"id": new_id, "script": SieveScript(target_name, content, False)}
        item["id"] = new_id or item.get("id")
        item["script"] = SieveScript(target_name, content, bool(current and current["script"].active))
        if item not in scripts:
            scripts.append(item)
        self._write_ledger_after_copy(source_key, digest, target_name)
        self._maybe_activate(
            active,
            item,
            scripts,
            client,
            endpoint,
            allow_owned_active=allow_owned_active,
        )
        self.progress.update("copied")

    @staticmethod
    def _quote_sieve(value):
        value = str(value or "").replace("\r", " ").replace("\n", " ")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    @staticmethod
    def _sieve_literal(value):
        normalized = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        lines = [f".{line}" if line.startswith(".") else line for line in lines]
        return "text:\r\n" + "\r\n".join(lines) + "\r\n.\r\n"

    @staticmethod
    def _sieve_date_and_time(value):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        parsed = parsed.astimezone(UTC)
        return parsed.strftime("%Y-%m-%d"), parsed.strftime("%H:%M:%S")

    @classmethod
    def _sieve_date_guard(cls, value, date_operator, time_operator):
        date, time = cls._sieve_date_and_time(value)
        return (
            f'anyof(currentdate :zone "+0000" :value "{date_operator}" "date" '
            f'"{date}", allof(currentdate :zone "+0000" :is "date" "{date}", '
            f'currentdate :zone "+0000" :value "{time_operator}" "time" "{time}"))'
        )

    @classmethod
    def _vacation_mime(cls, vacation):
        text = vacation.text_body or ""
        html = vacation.html_body or ""
        if not html:
            return False, text
        message = EmailMessage(policy=SMTP)
        if text:
            message.set_content(text, charset="utf-8")
            message.add_alternative(html, subtype="html", charset="utf-8")
        else:
            message.set_content(html, subtype="html", charset="utf-8")
        boundary_digest = hashlib.sha256((text + "\0" + html).encode("utf-8")).hexdigest()[:24]
        if message.is_multipart():
            message.set_boundary(f"email-sync-{boundary_digest}")
        return True, message.as_string()

    @classmethod
    def _generate_vacation_script(cls, vacation):
        requirements = {"vacation"}
        conditions = []
        if vacation.from_date:
            requirements.update(("date", "relational"))
            conditions.append(cls._sieve_date_guard(vacation.from_date, "gt", "ge"))
        if vacation.to_date:
            requirements.update(("date", "relational"))
            conditions.append(cls._sieve_date_guard(vacation.to_date, "lt", "le"))
        require_line = "require [" + ", ".join(cls._quote_sieve(name) for name in sorted(requirements)) + "];"
        use_mime, body = cls._vacation_mime(vacation)
        body_argument = (":mime " if use_mime else "") + cls._sieve_literal(body)
        subject_argument = f" :subject {cls._quote_sieve(vacation.subject)}" if vacation.subject else ""
        action = "vacation" + subject_argument + " :days 7 " + body_argument + ";"
        if not conditions:
            return f"{require_line}\r\n{action}\r\n"
        condition = conditions[0] if len(conditions) == 1 else "allof(" + ", ".join(conditions) + ")"
        return f"{require_line}\r\nif {condition} {{\r\n  {action}\r\n}}\r\n"

    def _deactivate_owned_vacation_script(self, row, scripts, client):
        name = row.get("dest_ref")
        unreadable = next(
            (item for item in scripts if item.get("name") == name and item.get("error")),
            None,
        )
        if unreadable:
            raise PermanentError(f"Unable to read destination Sieve script {name!r}: {unreadable['error']}")
        current = next(
            (item for item in scripts if item.get("script") and item["script"].name == name),
            None,
        )
        if not name or not row.get("match_key") or not current:
            return None
        if self._digest(self._normalize_script(current["script"].content)) != row["match_key"]:
            self.log(
                "warning",
                f"Destination vacation script {name!r} was edited after this job copied it; "
                "leaving the user's version unchanged.",
            )
            return None
        if not current["script"].active:
            return False
        if self.options.dry_run:
            self.log("info", f"Would deactivate Sieve vacation script {name!r}.")
        else:
            self._retry(lambda: client.set_active(""), client)
            if self.control.stopped or self.control.aborted:
                return False
        current["script"] = SieveScript(name, current["script"].content, False)
        return True

    def _migrate_vacation(self, vacation, dest_endpoint, dest_client, scripts):
        if dest_endpoint.type == "jmap":
            self._migrate_jmap_vacation(vacation, dest_client)
            return
        row = self._ledger_rows.get(_VACATION_KEY, {})
        if not vacation.enabled:
            changed = self._deactivate_owned_vacation_script(row, scripts, dest_client)
            if changed is True:
                self._mark_ledger(
                    _VACATION_KEY,
                    db.DONE,
                    match_key=row.get("match_key"),
                    dest_ref=row.get("dest_ref"),
                    error=None,
                )
                self.progress.update("copied")
            elif self.control.stopped or self.control.aborted:
                return
            elif changed is None:
                self._mark_skipped(
                    _VACATION_KEY,
                    "no unchanged vacation script written by this job is available to deactivate",
                )
            else:
                self._mark_already(
                    _VACATION_KEY,
                    owned=bool(row.get("match_key") and row.get("dest_ref")),
                    match_key=row.get("match_key"),
                    dest_ref=row.get("dest_ref"),
                )
            return

        missing = []
        if not self._has_capability(dest_client, "vacation"):
            missing.append("vacation")
        if vacation.from_date or vacation.to_date:
            for capability in ("date", "relational"):
                if not self._has_capability(dest_client, capability):
                    missing.append(capability)
        if missing:
            changed = self._deactivate_owned_vacation_script(row, scripts, dest_client)
            if changed is True:
                self._mark_ledger(
                    _VACATION_KEY,
                    db.SKIPPED,
                    match_key=row.get("match_key"),
                    dest_ref=row.get("dest_ref"),
                    error="required ManageSieve extensions unavailable",
                )
            elif self.control.stopped or self.control.aborted:
                return
            self.log(
                "warning",
                "Skipping vacation reply on ManageSieve destination; missing "
                + ", ".join(sorted(set(missing)))
                + " extension(s), so it cannot be enabled safely.",
            )
            self.progress.update("skipped")
            return

        if not vacation.text_body and not vacation.html_body:
            self.log(
                "info",
                "Using default text for vacation reply because both source bodies are empty.",
            )
            vacation = Vacation(
                enabled=vacation.enabled,
                subject=vacation.subject,
                text_body="I am away and will reply when I return.",
                html_body=vacation.html_body,
                from_date=vacation.from_date,
                to_date=vacation.to_date,
            )
        content = self._generate_vacation_script(vacation)
        self._upsert_script(
            _VACATION_KEY,
            _VACATION_SCRIPT,
            content,
            True,
            scripts,
            dest_client,
            dest_endpoint,
            allow_owned_active=False,
        )

    def _migrate_jmap_vacation(self, vacation, client):
        source_values = self._vacation_payload(vacation)
        row = self._ledger_rows.get(_VACATION_KEY, {})
        has_content = any(
            source_values[name] not in (None, "") for name in ("subject", "textBody", "htmlBody")
        )
        owned = bool(row.get("match_key") and row.get("dest_ref") == "singleton")
        if not vacation.enabled and not has_content and not owned:
            self.log(
                "info",
                "Skipping empty disabled vacation response because this job has not previously written it.",
            )
            self._mark_skipped(_VACATION_KEY)
            return
        destination = self._retry(client.vacation_response, client) or {}
        if self.control.stopped or self.control.aborted:
            return
        if self._normalized_vacation(destination) == self._normalized_vacation(source_values):
            digest = self._digest(json.dumps(source_values, sort_keys=True, separators=(",", ":")))
            self._mark_already(
                _VACATION_KEY,
                owned=owned,
                match_key=digest if owned else None,
                dest_ref="singleton" if owned else None,
            )
            return
        if vacation.enabled and self._has_capability(client, SIEVE):
            scripts = self._retry(client.sieve_scripts, client) or []
            active = next(
                (script for script in scripts if script.get("isActive") and script.get("name") != "managed"),
                None,
            )
            if active:
                name = self._text(active.get("name"))
                self.log(
                    "warning",
                    f"Skipping vacation reply because Sieve filter {name!r} is active and "
                    "VacationResponse could replace it.",
                )
                self._mark_skipped(_VACATION_KEY, "an active Sieve filter would be displaced")
                return
        digest = self._digest(json.dumps(source_values, sort_keys=True, separators=(",", ":")))
        if self.options.dry_run:
            self.log("info", "Would update JMAP vacation response.")
            self.progress.update("copied")
            self._write_ledger_after_copy(_VACATION_KEY, digest, "singleton")
            return
        result = self._retry(lambda: client.set_vacation_response(source_values), client)
        if result is None and (self.control.stopped or self.control.aborted):
            return
        self._write_ledger_after_copy(_VACATION_KEY, digest, "singleton")
        self.progress.update("copied")

    def _migrate_signature(
        self,
        signature,
        source_identity_count,
        destination_identities,
        dest_client,
        destination_identity_error=None,
    ):
        if destination_identity_error is not None:
            raise destination_identity_error
        source_key = f"signature:{signature.email.casefold()}"
        by_email = {}
        for identity in destination_identities:
            by_email.setdefault(self._text(identity.get("email")).casefold(), []).append(identity)
        matches = by_email.get(signature.email.casefold(), [])
        if len(matches) > 1:
            self.log(
                "warning",
                f"Skipping signature for {signature.email!r}; multiple destination identities match.",
            )
            self._mark_skipped(source_key, "ambiguous destination identity")
            return
        if not matches and source_identity_count == 1 and len(destination_identities) == 1:
            matches = destination_identities
            self.log(
                "info",
                f"Mapping the only source identity {signature.email!r} to destination "
                f"{self._text(matches[0].get('email'))!r} because each account has one identity.",
            )
        if not matches:
            self.log(
                "warning",
                f"Skipping signature for {signature.email!r}; no destination identity matches.",
            )
            self._mark_skipped(source_key, "destination identity not found")
            return
        destination = matches[0]
        text = signature.text
        html = signature.html
        if (destination.get("textSignature") or "") == (text or "") and (
            destination.get("htmlSignature") or ""
        ) == (html or ""):
            self._mark_already(source_key)
            return
        if self.options.dry_run:
            self.log(
                "info",
                f"Would update signature for {self._text(destination.get('email'))!r}.",
            )
            self.progress.update("copied")
            return
        self._retry(
            lambda: dest_client.set_identity_signatures(destination["id"], text, html),
            dest_client,
        )
        if self.control.stopped or self.control.aborted:
            return
        self._mark_ledger(
            source_key,
            db.DONE,
            match_key=self._digest(json.dumps({"text": text, "html": html}, sort_keys=True)),
            dest_ref=destination["id"],
            error=None,
        )
        self.progress.update("copied")

    def _migrate_signatures(
        self,
        source_signatures,
        source_signature_conflicts,
        source_identity_count,
        destination_identities,
        dest_client,
        dest_endpoint,
        destination_identity_error=None,
    ):
        for email in source_signature_conflicts:
            if self.control.stopped or self.control.aborted:
                return
            source_key = f"signature:{email.casefold()}"

            def skip_conflicting_signatures(email=email, source_key=source_key):
                self.log(
                    "warning",
                    f"Skipping signatures for {email!r}; source identities with this email "
                    "have different signatures.",
                )
                self._mark_skipped(source_key, "conflicting source signatures")

            self._handle_item(source_key, skip_conflicting_signatures)

        if dest_endpoint.type == "managesieve":
            if source_signatures:
                self.log(
                    "warning",
                    "ManageSieve cannot store signatures; skipping all source signatures.",
                )
            for _identity_id, signature in source_signatures:
                if self.control.stopped or self.control.aborted:
                    break
                self._mark_skipped(f"signature:{signature.email.casefold()}")
            return

        for _identity_id, signature in source_signatures:
            if self.control.stopped or self.control.aborted:
                break
            source_key = f"signature:{signature.email.casefold()}"
            self._handle_item(
                source_key,
                lambda signature=signature: self._migrate_signature(
                    signature,
                    source_identity_count,
                    destination_identities,
                    dest_client,
                    destination_identity_error,
                ),
            )

    def _close(self, client):
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def run(self) -> TaskResult:
        self.store.reset_task(self.job_id, "settings", "running")
        self.progress.flush(force=True)
        source = None
        destination = None
        try:
            source_endpoint = self.config.endpoints["settings"]["source"]
            dest_endpoint = self.config.endpoints["settings"]["dest"]
            source = self._build_client(source_endpoint, self.source_factory)
            destination = self._build_client(dest_endpoint, self.dest_factory)
            self._ledger_rows = {
                row["source_key"]: row for row in self.store.ledger_items(self.job_id, "settings", limit=None)
            }

            self.progress.set_message("Connecting to source and destination")
            self._retry(lambda: self._connect(source, source_endpoint), source)
            self._retry(lambda: self._connect(destination, dest_endpoint), destination)
            if self.control.stopped or self.control.aborted:
                return self._finish_stopped()

            source_scripts = []
            source_script_error = None
            if self.options.settings_filters:
                source_scripts, source_script_error = self._capture_read(
                    lambda: self._read_scripts(source, source_endpoint)
                )
                source_scripts = source_scripts or []

            source_vacation = None
            source_vacation_error = None
            has_vacation = (
                self.options.settings_vacation
                and source_endpoint.type == "jmap"
                and self._has_capability(source, VACATIONRESPONSE)
            )
            if has_vacation:
                record, source_vacation_error = self._capture_read(
                    lambda: self._retry(source.vacation_response, source)
                )
                if source_vacation_error is None:
                    source_vacation = self._vacation_from_record(record)

            source_identity_records = []
            source_signatures = []
            source_signature_conflicts = []
            source_identity_error = None
            if self.options.settings_signatures and source_endpoint.type == "jmap":
                source_identity_records, source_identity_error = self._capture_read(
                    lambda: self._retry(source.identities, source) or []
                )
                source_identity_records = source_identity_records or []
                if source_identity_error is None:
                    source_signatures, source_signature_conflicts = self._source_signatures(
                        source_identity_records
                    )

            need_destination_scripts = self.options.settings_filters or (
                has_vacation and dest_endpoint.type == "managesieve"
            )
            destination_scripts = []
            destination_script_error = None
            if need_destination_scripts:
                destination_scripts, destination_script_error = self._capture_read(
                    lambda: self._read_scripts(destination, dest_endpoint)
                )
                destination_scripts = destination_scripts or []
            destination_identity_records = []
            destination_identity_error = None
            if source_signatures and dest_endpoint.type == "jmap":
                destination_identity_records, destination_identity_error = self._capture_read(
                    lambda: self._retry(destination.identities, destination) or []
                )
                destination_identity_records = destination_identity_records or []

            self._all_scripts = destination_scripts
            total = len(source_scripts)
            if source_script_error is not None:
                total += 1
            if has_vacation:
                total += 1
            total += len(source_signatures) + len(source_signature_conflicts)
            if source_identity_error is not None:
                total += 1
            self.progress.set_total(total)

            if source_script_error is not None:
                self._handle_item(
                    "sieve:source-list",
                    lambda: self._raise(source_script_error),
                )

            for entry in sorted(
                source_scripts,
                key=lambda item: bool(item.get("script") and item["script"].active),
            ):
                if entry.get("error"):
                    source_key = f"sieve:{entry['name']}"
                    self._handle_item(
                        source_key,
                        lambda error=entry["error"]: self._raise(PermanentError(error)),
                        self._ledger_rows.get(source_key, {}).get("dest_ref") or entry["name"],
                    )
                    continue
                script = entry["script"]
                source_key = f"sieve:{script.name}"
                if (
                    source_endpoint.type == "jmap"
                    and script.name == "managed"
                    and self._has_capability(source, VACATIONRESPONSE)
                ):
                    self.log(
                        "info",
                        "Skipping Stalwart's generated 'managed' vacation script; its vacation response is copied separately.",
                    )
                    self._mark_skipped(source_key)
                    continue
                if destination_script_error is not None:
                    self._handle_item(
                        source_key,
                        lambda: self._raise(destination_script_error),
                        self._ledger_rows.get(source_key, {}).get("dest_ref") or script.name,
                    )
                    continue
                self._handle_item(
                    source_key,
                    lambda script=script, source_key=source_key: self._upsert_script(
                        source_key,
                        script.name,
                        script.content,
                        script.active,
                        destination_scripts,
                        destination,
                        dest_endpoint,
                    ),
                    self._ledger_rows.get(source_key, {}).get("dest_ref") or script.name,
                )
                if self.control.stopped or self.control.aborted:
                    break

            if has_vacation and not self.control.stopped and not self.control.aborted:

                def migrate_vacation_item():
                    if source_vacation_error is not None:
                        self._raise(source_vacation_error)
                    if dest_endpoint.type == "managesieve" and destination_script_error is not None:
                        self._raise(destination_script_error)
                    return self._migrate_vacation(
                        source_vacation,
                        dest_endpoint,
                        destination,
                        destination_scripts,
                    )

                self._handle_item(
                    _VACATION_KEY,
                    migrate_vacation_item,
                    self._ledger_rows.get(_VACATION_KEY, {}).get("dest_ref")
                    or ("singleton" if dest_endpoint.type == "jmap" else _VACATION_SCRIPT),
                )

            if not self.control.stopped and not self.control.aborted:
                if source_identity_error is not None:
                    self._handle_item(
                        "signature:identity-list",
                        lambda: self._raise(source_identity_error),
                    )
                self._migrate_signatures(
                    source_signatures,
                    source_signature_conflicts,
                    len(source_identity_records),
                    destination_identity_records,
                    destination,
                    dest_endpoint,
                    destination_identity_error,
                )

            if self.control.aborted:
                error = str(self.control.error or "Task aborted")
                status = "paused" if isinstance(self.control.error, ReauthRequired) else "failed"
            elif self.control.stopped:
                error = None
                status = "paused" if self.control.reason == "pause" else "cancelled"
            else:
                error = None
                status = "completed_with_errors" if self.failed else "completed"
            return self._finish(status, error)
        except (AuthError, FatalError) as exc:
            error = str(exc)
            self.log("error", error)
            self.control.abort(exc)
            status = "paused" if isinstance(exc, ReauthRequired) else "failed"
            return self._finish(status, error)
        except BaseException as exc:
            error = str(wrap(exc))
            self.log("error", error)
            return self._finish("failed", error)
        finally:
            self._close(source)
            self._close(destination)

    def _finish(self, status, error=None):
        self.progress.finish(status, error)
        self.store.update_task(
            self.job_id,
            "settings",
            status=status,
            message=error or self.progress.message,
            finished_at=time.time(),
        )
        return TaskResult(status, error)

    def _finish_stopped(self):
        if self.control.aborted:
            error = str(self.control.error or "Task aborted")
            status = "paused" if isinstance(self.control.error, ReauthRequired) else "failed"
        else:
            error = None
            status = "paused" if self.control.reason == "pause" else "cancelled"
        return self._finish(status, error)

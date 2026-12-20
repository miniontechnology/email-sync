"""Crash-safe migration of Sieve scripts, vacation replies, and signatures."""

import hashlib
import json
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from html import escape as html_escape
from html.parser import HTMLParser

from emailsync import db
from emailsync.connectors.jmap import SIEVE, VACATIONRESPONSE, JmapClient
from emailsync.dav.graph_convert import tz_for
from emailsync.errors import AuthError, FatalError, PermanentError, ReauthRequired, RunStopped, wrap
from emailsync.jobs.control import TaskResult
from emailsync.jobs.retry import daily_limit_warning, retry_call
from emailsync.options import OUTLOOK_SETTINGS_TYPES, JobConfig
from emailsync.settings.ews import EWS_ONLY_CONDITION_KEYS, EwsSettingsClient
from emailsync.settings.gmail import GmailSettingsClient
from emailsync.settings.managesieve import ManageSieveClient
from emailsync.settings.model import SieveScript, Signature, Vacation
from emailsync.settings.outlook import (
    GraphSettingsClient,
    _outlook_populated_properties,
    outlook_rule_to_ids,
    outlook_rule_to_paths,
    outlook_rules_to_rules,
    rule_to_outlook_rule,
)
from emailsync.settings.rules import (
    RuleTranslationError,
    _skip,
    expand_stop,
    gmail_filters_to_rules,
    rules_to_gmail_filters,
    rules_to_sieve,
    sieve_scripts_to_rules,
)

_PROGRESS_SCOPE = "Account settings"
_VACATION_SCRIPT = "email-sync vacation"
_VACATION_KEY = "vacation:response"


def _outlook_provider_label(endpoint_type):
    return "Exchange" if endpoint_type == "ews_settings" else "Microsoft 365"


@dataclass(frozen=True)
class _GmailLabelName:
    name: str


class _SignatureTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def _newline(self):
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag, _attrs):
        if tag.casefold() in {"br", "div", "p"}:
            self._newline()

    def handle_endtag(self, tag):
        if tag.casefold() in {"div", "p"}:
            self._newline()

    def handle_data(self, data):
        self.parts.append(data)

    def text(self):
        return "".join(self.parts).strip()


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

    def update(self, field, count=1):
        with self.lock:
            self.values[field] += count
            scope = self.scopes.setdefault(
                _PROGRESS_SCOPE,
                dict(total=0, already=0, copied=0, skipped=0, failed=0, status="running"),
            )
            scope[field] += count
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
            on_throttle=lambda delay, _error: self.log(
                "warning", daily_limit_warning("Account settings", delay)
            ),
        )

    @staticmethod
    def _capture_read(operation):
        try:
            return operation(), None
        except RunStopped:
            raise
        except (AuthError, FatalError):
            raise
        except BaseException as exc:
            return None, exc

    @staticmethod
    def _raise(error):
        raise error

    def _make_client(self, endpoint):
        if endpoint.type == "gmail_api":
            return GmailSettingsClient(endpoint)
        if endpoint.type == "jmap":
            return JmapClient(endpoint)
        if endpoint.type == "managesieve":
            return ManageSieveClient(endpoint)
        if endpoint.type == "graph_settings":
            return GraphSettingsClient(endpoint)
        if endpoint.type == "ews_settings":
            return EwsSettingsClient(endpoint, log=self.log)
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
    def _gmail_time_to_iso(value):
        if value in (None, ""):
            return None
        milliseconds = int(value)
        instant = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)
        timespec = "milliseconds" if milliseconds % 1000 else "seconds"
        return instant.isoformat(timespec=timespec).replace("+00:00", "Z")

    @staticmethod
    def _iso_to_gmail_time(value):
        if value in (None, ""):
            return None
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        delta = parsed.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
        milliseconds = delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000
        return str(milliseconds)

    @classmethod
    def _gmail_vacation_from_record(cls, record):
        record = record or {}
        return Vacation(
            enabled=bool(record.get("enableAutoReply")),
            subject=record.get("responseSubject"),
            text_body=record.get("responseBodyPlainText"),
            html_body=record.get("responseBodyHtml"),
            from_date=cls._gmail_time_to_iso(record.get("startTime")),
            to_date=cls._gmail_time_to_iso(record.get("endTime")),
            restrict_to_contacts=bool(record.get("restrictToContacts")),
            restrict_to_domain=bool(record.get("restrictToDomain")),
        )

    @staticmethod
    def _gmail_vacation_payload(vacation):
        return {
            "enableAutoReply": bool(vacation.enabled),
            "responseSubject": vacation.subject or "",
            "responseBodyPlainText": vacation.text_body or "",
            "responseBodyHtml": vacation.html_body or "",
            "startTime": SettingsMigration._iso_to_gmail_time(vacation.from_date),
            "endTime": SettingsMigration._iso_to_gmail_time(vacation.to_date),
            "restrictToContacts": bool(vacation.restrict_to_contacts),
            "restrictToDomain": bool(vacation.restrict_to_domain),
        }

    @staticmethod
    def _normalize_gmail_vacation(record):
        record = record or {}
        return {
            "enableAutoReply": bool(record.get("enableAutoReply")),
            "responseSubject": record.get("responseSubject") or "",
            "responseBodyPlainText": record.get("responseBodyPlainText") or "",
            "responseBodyHtml": record.get("responseBodyHtml") or "",
            "startTime": str(record.get("startTime")) if record.get("startTime") is not None else None,
            "endTime": str(record.get("endTime")) if record.get("endTime") is not None else None,
            "restrictToContacts": bool(record.get("restrictToContacts")),
            "restrictToDomain": bool(record.get("restrictToDomain")),
        }

    @staticmethod
    def _gmail_signature_text(markup):
        parser = _SignatureTextParser()
        parser.feed(markup or "")
        parser.close()
        return parser.text()

    @staticmethod
    def _signature_html(signature):
        if signature.html:
            return signature.html
        return "<br>".join(html_escape(line) for line in (signature.text or "").splitlines())

    @staticmethod
    def _gmail_canonical_filter(gmail_filter, label_names_by_id):
        criteria = gmail_filter.get("criteria") or {}
        normalized_criteria = {
            key: value
            for key, value in criteria.items()
            if value is not None and value != "" and not (key == "excludeChats" and value is False)
        }
        action = gmail_filter.get("action") or {}
        normalized_action = {
            key: value
            for key, value in action.items()
            if key not in ("addLabelIds", "removeLabelIds")
            and value is not None
            and not (key == "forward" and not value)
        }
        for field in ("addLabelIds", "removeLabelIds"):
            names = []
            for label_id in action.get(field, []) or []:
                if isinstance(label_id, _GmailLabelName):
                    names.append(label_id.name)
                else:
                    label_id = str(label_id)
                    names.append(label_names_by_id.get(label_id, label_id))
            if names:
                normalized_action[field] = sorted(names)
        return {"criteria": normalized_criteria, "action": normalized_action}

    @classmethod
    def _gmail_filter_digest(cls, gmail_filter, label_names_by_id):
        canonical = cls._gmail_canonical_filter(gmail_filter, label_names_by_id)
        serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return cls._digest(serialized)

    @classmethod
    def _gmail_vacation_digest(cls, vacation):
        normalized = cls._normalize_gmail_vacation(vacation)
        serialized = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
        return cls._digest(serialized)

    @staticmethod
    def _split_gmail_match_key(match_key):
        source_digest, separator, destination_digest = str(match_key or "").partition(":")
        if separator:
            return source_digest, destination_digest
        return source_digest, source_digest

    @staticmethod
    def _gmail_match_key(source_digest, destination_digest):
        return f"{source_digest}:{destination_digest}"

    @staticmethod
    def _digest(value):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @classmethod
    def _canonical_outlook_value(cls, value):
        if isinstance(value, dict):
            normalized = {
                key: clean
                for key, item in value.items()
                if (clean := cls._canonical_outlook_value(item)) is not None
            }
            return normalized or None
        if isinstance(value, list):
            normalized = [
                clean for item in value if (clean := cls._canonical_outlook_value(item)) is not None
            ]
            return normalized or None
        if value is None or value == "":
            return None
        return value

    @classmethod
    def _canonical_outlook_rule(cls, rule):
        canonical = {}
        for field in ("conditions", "exceptions", "actions", "displayName", "isEnabled"):
            if field not in rule:
                continue
            value = cls._canonical_outlook_value(rule[field])
            if value is not None or field == "isEnabled":
                canonical[field] = value
        return canonical

    @staticmethod
    def _outlook_rule_body(rule):
        return {
            field: deepcopy(rule[field])
            for field in ("conditions", "exceptions", "actions", "displayName", "isEnabled")
            if field in rule
        }

    @classmethod
    def _outlook_rule_digest(cls, rule):
        canonical = cls._canonical_outlook_rule(rule)
        serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return cls._digest(serialized)

    def _map_outlook_rule_folders(self, rule):
        mapped = deepcopy(rule)
        actions = mapped.get("actions") or {}
        for field in ("moveToFolder", "copyToFolder"):
            path = actions.get(field)
            if not path:
                continue
            destination_path = self.options.folder_map.get(path, path)
            if destination_path:
                actions[field] = destination_path
            else:
                actions.pop(field)
        mapped["actions"] = actions
        return mapped

    def _outlook_rule_ids_for_write(self, rule, client, folder_maps):
        ids_to_paths, paths_to_ids = folder_maps
        actions = rule.get("actions") or {}
        for field in ("moveToFolder", "copyToFolder"):
            path = actions.get(field)
            if not path or path.casefold() in paths_to_ids:
                continue
            folder_id = self._retry(lambda path=path: client.ensure_folder(path), client)
            if self.control.stopped or self.control.aborted:
                return None
            folder_id = str(folder_id)
            paths_to_ids[path.casefold()] = folder_id
            ids_to_paths[folder_id] = path
        return outlook_rule_to_ids(rule, paths_to_ids)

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
    def _graph_datetime_to_iso(value):
        if not value:
            return None
        if isinstance(value, dict):
            zone = tz_for(value.get("timeZone") or "UTC")
            value = value.get("dateTime")
        else:
            zone = UTC
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        parsed = parsed.astimezone(UTC)
        timespec = "microseconds" if parsed.microsecond else "seconds"
        return parsed.isoformat(timespec=timespec).replace("+00:00", "Z")

    @classmethod
    def _graph_vacation_from_record(cls, record, log, provider_label="Microsoft 365"):
        record = record or {}
        audience = record.get("externalAudience") or "all"
        internal = record.get("internalReplyMessage") or ""
        external = record.get("externalReplyMessage") or ""
        if audience != "none" and internal != external:
            log(
                "warning",
                f"{provider_label} automatic replies use the external message for colleagues; "
                "the internal and external messages differ.",
            )
        scheduled = record.get("status") == "scheduled"
        return Vacation(
            enabled=record.get("status") != "disabled",
            html_body=internal if audience == "none" else external,
            from_date=cls._graph_datetime_to_iso(record.get("scheduledStartDateTime")) if scheduled else None,
            to_date=cls._graph_datetime_to_iso(record.get("scheduledEndDateTime")) if scheduled else None,
            restrict_to_contacts=audience == "contactsOnly",
            restrict_to_domain=audience == "none",
            outlook={
                "internalReplyMessage": record.get("internalReplyMessage"),
                "externalReplyMessage": record.get("externalReplyMessage"),
                "externalAudience": record.get("externalAudience"),
            },
        )

    @staticmethod
    def _iso_to_graph_datetime(value):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        parsed = parsed.astimezone(UTC)
        timespec = "microseconds" if parsed.microsecond else "seconds"
        return {
            "dateTime": parsed.replace(tzinfo=None).isoformat(timespec=timespec),
            "timeZone": "UTC",
        }

    def _graph_vacation_payload(self, vacation, provider_label="Microsoft 365"):
        if vacation.outlook is not None:
            internal = vacation.outlook.get("internalReplyMessage")
            external = vacation.outlook.get("externalReplyMessage")
            audience = vacation.outlook.get("externalAudience") or "all"
        else:
            body = vacation.html_body
            if not body and vacation.text_body:
                body = "<br>".join(html_escape(line) for line in vacation.text_body.splitlines())
            internal = external = body or ""
            audience = "none" if vacation.restrict_to_domain else "all"
        if vacation.subject:
            self.log("info", f"{provider_label} automatic replies do not support a subject; dropped.")

        if not vacation.enabled:
            status = "disabled"
        elif not vacation.from_date and not vacation.to_date:
            status = "alwaysEnabled"
        else:
            now = datetime.now(UTC)
            start = (
                datetime.fromisoformat(str(vacation.from_date).replace("Z", "+00:00"))
                if vacation.from_date
                else now.replace(hour=0, minute=0, second=0, microsecond=0)
            )
            if start.tzinfo is None:
                start = start.replace(tzinfo=UTC)
            start = start.astimezone(UTC)
            end = (
                datetime.fromisoformat(str(vacation.to_date).replace("Z", "+00:00"))
                if vacation.to_date
                else start + timedelta(days=3650)
            )
            if end.tzinfo is None:
                end = end.replace(tzinfo=UTC)
            end = end.astimezone(UTC)
            if end <= now:
                self.log(
                    "info", f"{provider_label} automatic reply schedule has already ended; disabling it."
                )
                status = "disabled"
            else:
                status = "scheduled"
        setting = {
            "status": status,
            "externalAudience": audience,
            "internalReplyMessage": internal,
            "externalReplyMessage": external,
        }
        if status == "scheduled":
            setting["scheduledStartDateTime"] = self._iso_to_graph_datetime(start.isoformat())
            setting["scheduledEndDateTime"] = self._iso_to_graph_datetime(end.isoformat())
        return setting

    @classmethod
    def _graph_vacation_digest(cls, setting):
        normalized = {
            "status": setting.get("status"),
            "externalAudience": setting.get("externalAudience") or "all",
            "internalReplyMessage": setting.get("internalReplyMessage") or "",
            "externalReplyMessage": setting.get("externalReplyMessage") or "",
            "scheduledStartDateTime": cls._graph_datetime_to_iso(setting.get("scheduledStartDateTime")),
            "scheduledEndDateTime": cls._graph_datetime_to_iso(setting.get("scheduledEndDateTime")),
        }
        serialized = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return cls._digest(serialized)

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

    @staticmethod
    def _gmail_label_maps(labels):
        by_id = {}
        by_name = {}
        names_by_id = {}
        for label in labels or []:
            if not isinstance(label, dict) or not label.get("id"):
                continue
            label_id = str(label["id"])
            by_id[label_id] = label
            if label.get("name"):
                names_by_id[label_id] = str(label["name"])
            if label.get("type") == "user" and label.get("name"):
                by_name[str(label["name"])] = label_id
        return by_id, by_name, names_by_id

    def _ensure_gmail_label(self, name, client, by_id, by_name, names_by_id):
        if name in by_name:
            return by_name[name]
        if self.options.dry_run:
            label_id = f"dry-run:{name}"
            self.log("info", f"Would create Gmail label {name!r}.")
        else:
            label_id = self._retry(lambda: client.create_label(name), client)
        label_id = str(label_id)
        by_id[label_id] = {"id": label_id, "name": name, "type": "user"}
        by_name[name] = label_id
        names_by_id[label_id] = name
        return label_id

    def _map_gmail_filter_labels(
        self,
        criteria,
        action,
        source_labels_by_id,
    ):
        mapped_action = {
            key: value
            for key, value in action.items()
            if key not in ("addLabelIds", "removeLabelIds") and not (key == "forward" and not value)
        }
        if action.get("forward"):
            raise PermanentError("Gmail filter forwarding actions are not copied")
        system_labels = {
            "INBOX",
            "UNREAD",
            "STARRED",
            "IMPORTANT",
            "TRASH",
            "SPAM",
            "SENT",
            "DRAFT",
        }
        dropped_label = False
        added_user_labels = set()
        for field in ("addLabelIds", "removeLabelIds"):
            mapped = []
            for raw_id in action.get(field, []) or []:
                label_id = str(raw_id)
                label = source_labels_by_id.get(label_id)
                if label and label.get("type") == "user":
                    name = self._text(label.get("name"))
                    name = self.options.folder_map.get(name, name)
                    if not name:
                        dropped_label = True
                        continue
                    if name.startswith("@"):
                        return None, "label maps to a special folder"
                    mapped.append(_GmailLabelName(name))
                    if field == "addLabelIds":
                        added_user_labels.add(name)
                elif label_id in system_labels or label_id.startswith("CATEGORY_"):
                    mapped.append(label_id)
                else:
                    raise PermanentError(f"Gmail filter refers to unknown label {label_id!r}")
            if mapped:
                mapped_action[field] = mapped
        if len(added_user_labels) > 1:
            return None, "Gmail filters can apply only one user label"
        if dropped_label and not mapped_action:
            return None, "folder mapping removed all Gmail filter actions"
        return {"criteria": dict(criteria or {}), "action": mapped_action}, None

    def _resolve_gmail_filter_labels(self, gmail_filter, client, destination_label_maps):
        if destination_label_maps is None:
            return gmail_filter
        by_id, by_name, names_by_id = destination_label_maps
        action = dict(gmail_filter.get("action") or {})
        for field in ("addLabelIds", "removeLabelIds"):
            if field not in action:
                continue
            resolved = []
            for label_id in action[field]:
                if isinstance(label_id, _GmailLabelName):
                    resolved.append(
                        self._ensure_gmail_label(
                            label_id.name,
                            client,
                            by_id,
                            by_name,
                            names_by_id,
                        )
                    )
                else:
                    resolved.append(str(label_id))
            if resolved:
                action[field] = resolved
            else:
                action.pop(field)
        return {"criteria": dict(gmail_filter.get("criteria") or {}), "action": action}

    def _migrate_gmail_filter(
        self,
        source_key,
        desired,
        destination_filters,
        destination_client,
        label_names_by_id,
        destination_label_maps=None,
    ):
        row = self._ledger_rows.get(source_key, {})
        dest_ref = row.get("dest_ref")
        owned = bool(dest_ref and row.get("match_key"))
        by_id = {str(item.get("id")): item for item in destination_filters if item.get("id")}
        old = by_id.get(str(dest_ref)) if owned else None
        desired_digest = self._gmail_filter_digest(desired, label_names_by_id)
        current_digest = None
        stored_destination_digest = None
        if owned and old is None:
            self.log(
                "warning",
                f"Destination Gmail filter {dest_ref!r} for {source_key} was deleted; leaving it deleted.",
            )
            self._mark_skipped(source_key, "owned destination filter was deleted")
            return

        if old:
            current_digest = self._gmail_filter_digest(old, label_names_by_id)
            if owned:
                stored_source_digest, stored_destination_digest = self._split_gmail_match_key(
                    row["match_key"]
                )
                if stored_source_digest == desired_digest and current_digest == stored_destination_digest:
                    self._mark_already(
                        source_key,
                        owned=True,
                        match_key=self._gmail_match_key(desired_digest, current_digest),
                        dest_ref=str(dest_ref),
                    )
                    return
            if current_digest == desired_digest:
                self._mark_already(
                    source_key,
                    owned=owned,
                    match_key=self._gmail_match_key(desired_digest, current_digest) if owned else None,
                    dest_ref=str(dest_ref) if owned else None,
                )
                return
            if owned and current_digest != stored_destination_digest:
                self.log(
                    "warning",
                    f"Destination Gmail filter {dest_ref!r} for {source_key} was edited; "
                    "leaving the user's version unchanged.",
                )
                self._mark_skipped(source_key, "destination filter was edited")
                return

        equal = [
            item
            for item in destination_filters
            if self._gmail_filter_digest(item, label_names_by_id) == desired_digest
        ]
        if equal:
            selected = next(
                (item for item in equal if str(item.get("id")) == str(dest_ref)),
                equal[0],
            )
            selected_id = str(selected.get("id") or "")
            selected_digest = self._gmail_filter_digest(selected, label_names_by_id)
            is_owned = owned and selected_id == str(dest_ref)
            if owned and old and selected_id != str(dest_ref) and current_digest == stored_destination_digest:
                if self.options.dry_run:
                    self.log(
                        "info",
                        f"Would delete unchanged Gmail filter {dest_ref!r} after finding "
                        f"equivalent filter {selected_id!r}.",
                    )
                else:
                    self._retry(
                        lambda: destination_client.delete_filter(dest_ref),
                        destination_client,
                    )
                    destination_filters.remove(old)
                self._mark_ledger(source_key, db.SKIPPED, error=None, clear_ownership=True)
                self.progress.update("already")
                return
            self._mark_already(
                source_key,
                owned=is_owned,
                match_key=self._gmail_match_key(desired_digest, selected_digest) if is_owned else None,
                dest_ref=selected_id if is_owned else None,
            )
            return

        if self.options.dry_run:
            message = f"Would create Gmail filter for {source_key}."
            if old:
                message += f" Then delete unchanged filter {dest_ref!r}."
            self.log("info", message)
            self.progress.update("copied")
            self._write_ledger_after_copy(
                source_key,
                self._gmail_match_key(desired_digest, desired_digest),
                f"dry-run:{source_key}",
            )
            return

        resolved = self._resolve_gmail_filter_labels(
            desired,
            destination_client,
            destination_label_maps,
        )
        created_filter = self._retry(
            lambda: destination_client.create_filter(
                resolved.get("criteria") or {},
                resolved.get("action") or {},
            ),
            destination_client,
        )
        if isinstance(created_filter, dict):
            new_filter = dict(created_filter)
            new_id = str(new_filter.get("id") or "")
        else:
            new_id = str(created_filter or "")
            new_filter = {}
        if not new_id:
            raise PermanentError("Gmail API create filter response did not include an ID.")
        new_filter["id"] = new_id
        new_filter.setdefault("criteria", dict(desired.get("criteria") or {}))
        new_filter.setdefault("action", dict(desired.get("action") or {}))
        destination_filters.append(new_filter)
        if old:
            self._retry(lambda: destination_client.delete_filter(dest_ref), destination_client)
            destination_filters.remove(old)
        destination_digest = self._gmail_filter_digest(new_filter, label_names_by_id)
        self._write_ledger_after_copy(
            source_key,
            self._gmail_match_key(desired_digest, destination_digest),
            new_id,
        )
        self.progress.update("copied")

    def _copy_gmail_source_filters_to_sieve(
        self,
        source_filters,
        source_labels,
        source_labels_error,
        destination,
        dest_endpoint,
        destination_scripts,
        destination_script_error,
        capabilities,
    ):
        if source_labels_error is not None:
            for index, gmail_filter in enumerate(source_filters, 1):
                if self.control.stopped or self.control.aborted:
                    break
                source_key = f"gmail-filter:{gmail_filter.get('id') or f'unknown-{index}'}"
                self._handle_item(
                    source_key,
                    lambda error=source_labels_error: self._raise(error),
                )
            return
        rules, skipped = gmail_filters_to_rules(source_filters, source_labels, self.options, self.log)
        for source_key, name, reason in skipped:
            if self.control.stopped or self.control.aborted:
                break
            self.log("warning", f"Skipping Gmail filter {name!r}: {reason}")
            self._mark_skipped(source_key, reason)

        script, sieve_skipped = rules_to_sieve(rules, capabilities, self.options)
        skipped_keys = set()
        for source_key, name, reason in sieve_skipped:
            if self.control.stopped or self.control.aborted:
                break
            skipped_keys.add(source_key)
            self.log("warning", f"Skipping Gmail filter {name!r}: {reason}")
            self._mark_skipped(source_key, reason)
        translated = [rule for rule in rules if rule.key not in skipped_keys]
        if not translated:
            return

        def upsert():
            if destination_script_error is not None:
                self._raise(destination_script_error)
            self._upsert_script(
                "gmail-filters:script",
                "email-sync gmail filters",
                script,
                True,
                destination_scripts,
                destination,
                dest_endpoint,
                progress_count=len(translated),
            )

        self._handle_item(
            "gmail-filters:script",
            upsert,
            "email-sync gmail filters",
            progress_count=len(translated),
        )

    def _copy_rules_to_sieve(
        self,
        rules,
        skipped,
        source_label,
        destination,
        dest_endpoint,
        destination_scripts,
        destination_script_error,
        capabilities,
        script_name=None,
    ):
        script_name = script_name or source_label
        for skipped_item in skipped:
            if self.control.stopped or self.control.aborted:
                break
            source_key, name, reason = skipped_item
            if not getattr(skipped_item, "logged", False):
                self.log("warning", f"Skipping {source_label} rule {name!r}: {reason}")
            self._mark_skipped(source_key, reason)

        script, sieve_skipped = rules_to_sieve(rules, capabilities, self.options)
        skipped_keys = set()
        for source_key, name, reason in sieve_skipped:
            if self.control.stopped or self.control.aborted:
                break
            skipped_keys.add(source_key)
            self.log("warning", f"Skipping {source_label} rule {name!r}: {reason}")
            self._mark_skipped(source_key, reason)
        translated = [rule for rule in rules if rule.key not in skipped_keys]
        if not translated:
            return

        script_key = f"{script_name.casefold()}-rules:script"
        script_title = f"email-sync {script_name.casefold()} rules"

        def upsert():
            if destination_script_error is not None:
                self._raise(destination_script_error)
            self._upsert_script(
                script_key,
                script_title,
                script,
                True,
                destination_scripts,
                destination,
                dest_endpoint,
                progress_count=len(translated),
            )

        self._handle_item(
            script_key,
            upsert,
            script_title,
            progress_count=len(translated),
        )

    def _copy_gmail_source_filters_to_gmail(
        self,
        source_filters,
        source_labels,
        source_labels_error,
        destination,
        destination_filters,
        destination_filter_error,
        destination_labels_error,
        destination_label_maps,
    ):
        source_by_id, _source_by_name, _source_names_by_id = self._gmail_label_maps(source_labels)
        by_id, by_name, names_by_id = destination_label_maps
        for index, gmail_filter in enumerate(source_filters, 1):
            if self.control.stopped or self.control.aborted:
                break
            source_key = f"gmail-filter:{gmail_filter.get('id') or f'unknown-{index}'}"

            def copy_filter(gmail_filter=gmail_filter, source_key=source_key):
                if (gmail_filter.get("action") or {}).get("forward"):
                    self.log(
                        "warning",
                        f"Skipping Gmail filter {source_key!r}: forwarding actions are not copied.",
                    )
                    self._mark_skipped(source_key, "forwarding actions are not copied")
                    return
                if source_labels_error is not None:
                    self._raise(source_labels_error)
                if destination_filter_error is not None:
                    self._raise(destination_filter_error)
                if destination_labels_error is not None:
                    self._raise(destination_labels_error)
                desired, skip_reason = self._map_gmail_filter_labels(
                    gmail_filter.get("criteria") or {},
                    gmail_filter.get("action") or {},
                    source_by_id,
                )
                if skip_reason:
                    self.log(
                        "warning",
                        f"Skipping Gmail filter {source_key!r}: {skip_reason}.",
                    )
                    self._mark_skipped(source_key, skip_reason)
                    return
                self._migrate_gmail_filter(
                    source_key,
                    desired,
                    destination_filters,
                    destination,
                    names_by_id,
                    destination_label_maps,
                )

            self._handle_item(source_key, copy_filter)
        current_keys = {
            f"gmail-filter:{gmail_filter.get('id') or f'unknown-{index}'}"
            for index, gmail_filter in enumerate(source_filters, 1)
        }
        for source_key in self._ledger_rows:
            if source_key.startswith("gmail-filter:") and source_key not in current_keys:
                self.log(
                    "warning",
                    f"Source Gmail filter {source_key!r} no longer exists; retaining its destination filter.",
                )

    def _copy_rules_to_gmail(
        self,
        rules,
        skipped,
        source_scripts,
        destination,
        destination_filters,
        destination_filter_error,
        destination_labels_error,
        destination_label_maps,
        source_label="Sieve",
    ):
        by_id, by_name, names_by_id = destination_label_maps
        processed_keys = set()
        for skipped_item in skipped:
            if self.control.stopped or self.control.aborted:
                break
            source_key, name, reason = skipped_item
            processed_keys.add(source_key)
            if source_key.startswith("sieve:") and "inactive" in reason.casefold():
                script_name = source_key.removeprefix("sieve:")
                processed_keys.update(
                    key for key in self._ledger_rows if key.startswith(f"sieve-rule:{script_name}#")
                )
            if not getattr(skipped_item, "logged", False):
                self.log("warning", f"Skipping {source_label} rule {name!r}: {reason}")
            self._mark_skipped(source_key, reason)

        for entry in source_scripts:
            if self.control.stopped or self.control.aborted:
                break
            if entry.get("error"):
                source_key = f"sieve:{entry['name']}"
                processed_keys.add(source_key)
                processed_keys.update(
                    key for key in self._ledger_rows if key.startswith(f"sieve-rule:{entry['name']}#")
                )
                self._handle_item(
                    source_key,
                    lambda error=entry["error"]: self._raise(PermanentError(error)),
                    self._ledger_rows.get(source_key, {}).get("dest_ref") or entry["name"],
                )

        for rule in rules:
            if self.control.stopped or self.control.aborted:
                break
            processed_keys.add(rule.key)

            def copy_rule(rule=rule):
                if destination_filter_error is not None:
                    self._raise(destination_filter_error)
                if destination_labels_error is not None:
                    self._raise(destination_labels_error)

                def create_label(name):
                    return self._ensure_gmail_label(name, destination, by_id, by_name, names_by_id)

                translated, translate_skipped = rules_to_gmail_filters(
                    [rule], by_name, self.options, create_label=create_label
                )
                if translate_skipped:
                    _key, name, reason = translate_skipped[0]
                    self.log("warning", f"Skipping {source_label} rule {name!r}: {reason}")
                    self._mark_skipped(rule.key, reason)
                    return
                _translated_rule, criteria, action = translated[0]
                desired = {"criteria": criteria, "action": action}
                self._migrate_gmail_filter(
                    rule.key,
                    desired,
                    destination_filters,
                    destination,
                    names_by_id,
                )

            self._handle_item(
                rule.key,
                copy_rule,
                self._ledger_rows.get(rule.key, {}).get("dest_ref") or rule.name,
            )

        if self.control.stopped or self.control.aborted:
            return
        for source_key, _row in self._ledger_rows.items():
            if source_key.startswith("sieve-rule:") and source_key not in processed_keys:
                self.log(
                    "warning",
                    f"Source rule {source_key!r} no longer exists; retaining its destination filter.",
                )

    @staticmethod
    def _outlook_sequence(rule):
        try:
            return int(rule.get("sequence") or 0)
        except (TypeError, ValueError):
            return 0

    def _direct_outlook_rules(self, source_rules, ids_to_paths, destination_type=None):
        rules = []
        skipped = []
        ordered = sorted(source_rules, key=self._outlook_sequence)
        for order, source_rule in enumerate(ordered):
            rule_id = source_rule.get("id") or f"unknown-{order + 1}"
            source_key = f"outlook-rule:{rule_id}"
            name = source_rule.get("displayName") or str(rule_id)
            actions = _outlook_populated_properties(source_rule.get("actions") or {})
            stop = bool(actions.get("stopProcessingRules")) and bool(source_rule.get("isEnabled", True))
            if source_rule.get("isReadOnly"):
                _skip(skipped, source_key, name, "rule is read-only", stop=stop, order=order)
                continue
            if any(
                actions.get(field)
                for field in ("forwardTo", "forwardAsAttachmentTo", "redirectTo", "sendSmsAlertTo")
            ):
                _skip(
                    skipped,
                    source_key,
                    name,
                    "forwarding actions are not copied",
                    stop=stop,
                    order=order,
                )
                continue
            if actions.get("serverReplyWithMessage"):
                _skip(
                    skipped,
                    source_key,
                    name,
                    "server reply templates are not copied",
                    stop=stop,
                    order=order,
                )
                continue
            conditions = _outlook_populated_properties(source_rule.get("conditions") or {})
            exceptions = _outlook_populated_properties(source_rule.get("exceptions") or {})
            if destination_type == "graph_settings" and any(
                field in conditions or field in exceptions for field in EWS_ONLY_CONDITION_KEYS
            ):
                _skip(
                    skipped,
                    source_key,
                    name,
                    "uses Exchange-only conditions Microsoft 365 cannot store",
                    stop=stop,
                    order=order,
                )
                continue
            try:
                canonical = outlook_rule_to_paths(source_rule, ids_to_paths)
            except RuleTranslationError as exc:
                _skip(skipped, source_key, name, str(exc), stop=stop, order=order)
                continue
            rules.append((source_key, self._outlook_rule_body(canonical), order))
        return rules, skipped

    @staticmethod
    def _skip_after_unwriteable_outlook_stop(rules, skipped):
        stop_items = [
            (getattr(item, "order", None), index, item)
            for index, item in enumerate(skipped)
            if getattr(item, "stop", False)
        ]
        if not stop_items:
            return rules, skipped
        stop_order, _index, stop_item = min(
            stop_items,
            key=lambda entry: entry[0] if entry[0] is not None else -1,
        )
        stop_order = stop_order if stop_order is not None else -1
        reason = (
            "unreachable after a stop rule"
            if stop_item[2] == "top-level actions outside if are not translated"
            else "follows a stop rule that could not be translated"
        )
        remaining_skipped = []
        later_skipped = []
        for item in skipped:
            order = getattr(item, "order", None)
            if order is not None and order > stop_order:
                _skip(later_skipped, item[0], item[1], reason, order=order)
            else:
                remaining_skipped.append(item)

        remaining_rules = []
        for source_key, source_rule, desired, order, name in rules:
            if order > stop_order:
                _skip(later_skipped, source_key, name, reason, order=order)
            else:
                remaining_rules.append((source_key, source_rule, desired, order, name))
        return remaining_rules, [*remaining_skipped, *later_skipped]

    def _prepare_outlook_rules(self, rules, skipped, *, direct, folders_mapped):
        prepared = []
        prepared_skipped = list(skipped)
        for index, item in enumerate(rules):
            if direct:
                source_key, source_rule, order = item
                name = source_rule.get("displayName") or source_key
                desired = source_rule
                actions = _outlook_populated_properties(source_rule.get("actions") or {})
                stop = bool(actions.get("stopProcessingRules")) and bool(source_rule.get("isEnabled", True))
            else:
                source_rule = item
                source_key = source_rule.key
                name = source_rule.name
                order = source_rule.order if source_rule.order is not None else index
                stop = bool(source_rule.actions.stop)
                try:
                    desired = rule_to_outlook_rule(source_rule)
                except RuleTranslationError as exc:
                    _skip(
                        prepared_skipped,
                        source_key,
                        name,
                        str(exc),
                        stop=stop,
                        order=order,
                    )
                    continue

            had_actions = bool(_outlook_populated_properties(desired.get("actions") or {}))
            if not folders_mapped:
                desired = self._map_outlook_rule_folders(desired)
            if had_actions and not _outlook_populated_properties(desired.get("actions") or {}):
                _skip(
                    prepared_skipped,
                    source_key,
                    name,
                    "folder mapping removed all Outlook rule actions",
                    stop=stop,
                    order=order,
                )
                continue
            prepared.append((source_key, source_rule, desired, order, name))

        return self._skip_after_unwriteable_outlook_stop(prepared, prepared_skipped)

    def _copy_rules_to_outlook(
        self,
        rules,
        skipped,
        source_scripts,
        destination,
        destination_rules,
        destination_rule_error,
        destination_folder_error,
        destination_folder_maps,
        *,
        direct=False,
        source_label="Sieve",
        folders_mapped=False,
        destination_label="Microsoft 365",
    ):
        rules, skipped = self._prepare_outlook_rules(
            rules,
            skipped,
            direct=direct,
            folders_mapped=folders_mapped,
        )
        processed_keys = set()
        for skipped_item in skipped:
            if self.control.stopped or self.control.aborted:
                break
            source_key, name, reason = skipped_item
            processed_keys.add(source_key)
            if source_key.startswith("sieve:"):
                script_name = source_key.removeprefix("sieve:")
                processed_keys.update(
                    key for key in self._ledger_rows if key.startswith(f"sieve-rule:{script_name}#")
                )
            if not getattr(skipped_item, "logged", False):
                self.log("warning", f"Skipping {source_label} rule {name!r}: {reason}")
            self._mark_skipped(source_key, reason)

        for entry in source_scripts:
            if self.control.stopped or self.control.aborted:
                break
            if entry.get("error"):
                source_key = f"sieve:{entry['name']}"
                processed_keys.add(source_key)
                processed_keys.update(
                    key for key in self._ledger_rows if key.startswith(f"sieve-rule:{entry['name']}#")
                )
                self._handle_item(
                    source_key,
                    lambda error=entry["error"]: self._raise(PermanentError(error)),
                    self._ledger_rows.get(source_key, {}).get("dest_ref") or entry["name"],
                )

        def canonical_existing(rule):
            if "_planned_canonical" in rule:
                return rule["_planned_canonical"]
            try:
                ids_to_paths, _paths_to_ids = destination_folder_maps
                return self._canonical_outlook_rule(outlook_rule_to_paths(rule, ids_to_paths))
            except RuleTranslationError:
                return None

        def canonical_desired(rule):
            canonical = deepcopy(rule)
            actions = canonical.get("actions") or {}
            ids_to_paths, paths_to_ids = destination_folder_maps
            for field in ("moveToFolder", "copyToFolder"):
                path = actions.get(field)
                if not path:
                    continue
                folder_id = paths_to_ids.get(str(path).casefold())
                if folder_id is None:
                    continue
                destination_path = ids_to_paths.get(str(folder_id))
                if destination_path:
                    actions[field] = destination_path
            canonical["actions"] = actions
            return canonical

        current_keys = set(processed_keys)
        reorder_candidates = []
        for source_key, source_rule, desired, source_order, name in rules:
            current_keys.add(source_key)

            def copy_rule(
                source_rule=source_rule,
                source_key=source_key,
                desired=desired,
                source_order=source_order,
                name=name,
            ):
                if destination_rule_error is not None:
                    self._raise(destination_rule_error)
                if destination_folder_error is not None:
                    self._raise(destination_folder_error)

                desired = self._outlook_rule_body(desired)
                digest_desired = canonical_desired(desired)
                desired_digest = self._outlook_rule_digest(digest_desired)
                row = self._ledger_rows.get(source_key, {})
                dest_ref = row.get("dest_ref")
                owned = bool(dest_ref and row.get("match_key"))
                by_id = {
                    str(rule.get("id")): rule for rule in destination_rules if rule.get("id") is not None
                }
                old = by_id.get(str(dest_ref)) if owned else None
                if owned and old is None:
                    self.log(
                        "warning",
                        f"Destination {destination_label} rule {dest_ref!r} for {source_key} was deleted; "
                        "leaving it deleted.",
                    )
                    self._mark_skipped(source_key, "owned destination Outlook rule was deleted")
                    return

                current_digest = None
                stored_destination_digest = None
                if old:
                    current = canonical_existing(old)
                    if current is not None:
                        current_digest = self._outlook_rule_digest(current)
                    if owned:
                        stored_source_digest, stored_destination_digest = self._split_gmail_match_key(
                            row["match_key"]
                        )
                        if (
                            stored_source_digest == desired_digest
                            and current_digest == stored_destination_digest
                        ):
                            self._mark_already(
                                source_key,
                                owned=True,
                                match_key=self._gmail_match_key(desired_digest, current_digest),
                                dest_ref=str(dest_ref),
                            )
                            reorder_candidates.append((source_order, source_key, str(dest_ref)))
                            return
                    if owned and current_digest != stored_destination_digest:
                        self.log(
                            "warning",
                            f"Destination {destination_label} rule {dest_ref!r} for {source_key} "
                            "was edited; leaving the user's version unchanged.",
                        )
                        self._mark_skipped(source_key, "destination Outlook rule was edited")
                        return
                    if current_digest == desired_digest:
                        self._mark_already(
                            source_key,
                            owned=owned,
                            match_key=(
                                self._gmail_match_key(desired_digest, current_digest) if owned else None
                            ),
                            dest_ref=str(dest_ref) if owned else None,
                        )
                        if owned:
                            reorder_candidates.append((source_order, source_key, str(dest_ref)))
                        return

                if not owned:
                    equal = next(
                        (
                            rule
                            for rule in destination_rules
                            if (canonical := canonical_existing(rule)) is not None
                            and self._outlook_rule_digest(canonical) == desired_digest
                        ),
                        None,
                    )
                    if equal is not None:
                        self._mark_already(source_key)
                        return

                sequence = (
                    old.get("sequence")
                    if old
                    else max(
                        (
                            int(rule.get("sequence") or 0)
                            for rule in destination_rules
                            if str(rule.get("sequence") or "").isdigit()
                        ),
                        default=0,
                    )
                    + 1
                )
                updating = old is not None
                write_body = deepcopy(desired)
                write_body["sequence"] = sequence
                action_name = "update" if updating else "create"
                if self.options.dry_run:
                    self.log("info", f"Would {action_name} {destination_label} rule {name!r}.")
                    self.progress.update("copied")
                    planned = {
                        "id": str(dest_ref) if updating else None,
                        "sequence": sequence,
                        "_planned_canonical": self._canonical_outlook_rule(digest_desired),
                    }
                    if updating:
                        destination_rules[destination_rules.index(old)] = planned
                    else:
                        destination_rules.append(planned)
                    self._write_ledger_after_copy(
                        source_key,
                        self._gmail_match_key(desired_digest, desired_digest),
                        str(dest_ref) if updating else f"dry-run:{source_key}",
                    )
                    return

                body = self._outlook_rule_ids_for_write(desired, destination, destination_folder_maps)
                if body is None or self.control.stopped or self.control.aborted:
                    return
                body["sequence"] = sequence
                if updating:
                    response = self._retry(
                        lambda: destination.update_rule(dest_ref, body),
                        destination,
                    )
                else:
                    response = self._retry(lambda: destination.create_rule(body), destination)
                if response is None and (self.control.stopped or self.control.aborted):
                    return
                if not isinstance(response, dict):
                    raise PermanentError(f"{destination_label} did not return the saved inbox rule")
                saved = {**body, **response}
                saved.setdefault("id", str(dest_ref) if updating else None)
                if not saved.get("id"):
                    raise PermanentError(f"{destination_label} did not return the saved inbox rule ID")
                ids_to_paths, _paths_to_ids = destination_folder_maps
                saved_canonical = self._canonical_outlook_rule(outlook_rule_to_paths(saved, ids_to_paths))
                saved_digest = self._outlook_rule_digest(saved_canonical)
                saved_id = str(saved["id"])
                if updating:
                    destination_rules[destination_rules.index(old)] = saved
                else:
                    destination_rules.append(saved)
                self._write_ledger_after_copy(
                    source_key,
                    self._gmail_match_key(desired_digest, saved_digest),
                    saved_id,
                )
                reorder_candidates.append((source_order, source_key, saved_id))
                self.progress.update("copied")

            self._handle_item(
                source_key,
                copy_rule,
                self._ledger_rows.get(source_key, {}).get("dest_ref") or name,
            )

        if self.control.stopped or self.control.aborted:
            return
        if not self.options.dry_run and len(reorder_candidates) > 1:
            ids_to_paths, _paths_to_ids = destination_folder_maps
            by_id = {str(rule.get("id")): rule for rule in destination_rules if rule.get("id") is not None}
            ordered_rules = []
            for source_order, source_key, dest_ref in reorder_candidates:
                row = self._ledger_rows.get(source_key, {})
                if not row.get("match_key") or str(row.get("dest_ref")) != dest_ref:
                    continue
                rule = by_id.get(dest_ref)
                if rule is None:
                    continue
                canonical = canonical_existing(rule)
                if canonical is None:
                    continue
                current_digest = self._outlook_rule_digest(canonical)
                _source_digest, stored_destination_digest = self._split_gmail_match_key(row["match_key"])
                if current_digest != stored_destination_digest:
                    continue
                try:
                    sequence = int(rule.get("sequence"))
                except (TypeError, ValueError):
                    continue
                ordered_rules.append((source_order, dest_ref, rule, sequence))

            ordered_rules.sort(key=lambda item: item[0])
            sequence_values = [item[3] for item in ordered_rules]
            if any(left >= right for left, right in zip(sequence_values, sequence_values[1:], strict=False)):
                changed = 0
                for (_order, rule_id, rule, current_sequence), new_sequence in zip(
                    ordered_rules,
                    sorted(sequence_values),
                    strict=True,
                ):
                    if current_sequence == new_sequence:
                        continue
                    response = self._retry(
                        lambda rule_id=rule_id, new_sequence=new_sequence: destination.update_rule(
                            rule_id,
                            {"sequence": new_sequence},
                        ),
                        destination,
                    )
                    if response is None and (self.control.stopped or self.control.aborted):
                        return
                    if isinstance(response, dict):
                        rule.update(response)
                    rule["sequence"] = new_sequence
                    changed += 1
                if changed:
                    self.log(
                        "info",
                        f"Reordered {changed} {destination_label} rules to match the source order.",
                    )
        if direct:
            current_keys.update(source_key for source_key, _rule, _desired, _order, _name in rules)
            current_keys.update(source_key for source_key, _name, _reason in skipped)
        for source_key in self._ledger_rows:
            if source_key.startswith(("gmail-filter:", "sieve-rule:", "outlook-rule:")) and (
                source_key not in current_keys
            ):
                self.log(
                    "warning",
                    f"Source {source_label} rule {source_key!r} no longer exists; "
                    "retaining its destination Outlook rule.",
                )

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

    def _gmail_source_signatures(self, send_as_entries):
        identities = []
        for item in send_as_entries:
            markup = item.get("signature") or ""
            identities.append(
                {
                    "id": item.get("sendAsEmail"),
                    "email": item.get("sendAsEmail"),
                    "name": item.get("displayName"),
                    "textSignature": self._gmail_signature_text(markup),
                    "htmlSignature": markup,
                }
            )
        return self._source_signatures(identities)

    def _mark_ledger(
        self,
        source_key,
        status,
        *,
        match_key=None,
        dest_ref=None,
        error=None,
        clear_ownership=False,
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
                clear_ownership=clear_ownership,
            )
        self._ledger_rows[source_key] = {
            **old,
            "source_key": source_key,
            "status": status,
            "match_key": (
                None if clear_ownership else match_key if match_key is not None else old.get("match_key")
            ),
            "dest_ref": (
                None if clear_ownership else dest_ref if dest_ref is not None else old.get("dest_ref")
            ),
            "error": error,
        }

    def _mark_skipped(self, source_key, message=None, *, count=1):
        self._mark_ledger(source_key, db.SKIPPED, error=message)
        self.progress.update("skipped", count)

    def _mark_already(self, source_key, *, owned=False, match_key=None, dest_ref=None, count=1):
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
        self.progress.update("already", count)

    def _mark_failed(self, source_key, error, dest_ref=None, *, progress_count=1):
        wrapped = wrap(error)
        if isinstance(wrapped, RunStopped):
            return
        message = str(wrapped)[:1000]
        self._mark_ledger(source_key, db.FAILED, dest_ref=dest_ref, error=message)
        self.failed += 1
        self.progress.update("failed", progress_count)
        self.log("error", f"Account settings item {source_key} failed: {message}")

    def _handle_item(self, source_key, operation, dest_ref=None, *, progress_count=1):
        if self.control.stopped or self.control.aborted:
            return
        try:
            operation()
        except RunStopped:
            return
        except (AuthError, FatalError):
            raise
        except BaseException as exc:
            self._mark_failed(source_key, exc, dest_ref, progress_count=progress_count)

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
        progress_count=1,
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
                count=progress_count,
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
            self._mark_skipped(source_key, "destination script was edited", count=progress_count)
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
                        f"Unable to read destination Sieve script {target_name!r}: {unreadable[target_name]}"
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
                        count=progress_count,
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
                    self._mark_skipped(source_key, "destination script was edited", count=progress_count)
                    return
            if current and not owned:
                self.log(
                    "warning",
                    f"Destination Sieve script {target_name!r} also exists with different content; "
                    "leaving it unchanged.",
                )
                self._mark_skipped(source_key, "destination script name collision", count=progress_count)
                return

        updating = current is not None and owned
        if self.options.dry_run:
            action = "update" if updating else "copy"
            self.log("info", f"Would {action} Sieve script {target_name!r}.")
            self.progress.update("copied", progress_count)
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
        self.progress.update("copied", progress_count)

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
        if (
            vacation.enabled
            and (vacation.restrict_to_contacts or vacation.restrict_to_domain)
            and dest_endpoint.type not in ("gmail_api", *OUTLOOK_SETTINGS_TYPES)
        ):
            self.log(
                "warning",
                "Skipping vacation reply because sender restrictions cannot be preserved "
                "on this destination.",
            )
            self._mark_skipped(_VACATION_KEY, "sender restrictions are unsupported")
            return
        if (
            vacation.enabled
            and dest_endpoint.type in OUTLOOK_SETTINGS_TYPES
            and vacation.restrict_to_contacts
            and not vacation.restrict_to_domain
            and vacation.outlook is None
        ):
            provider_label = _outlook_provider_label(dest_endpoint.type)
            self.log(
                "warning",
                f"Skipping vacation reply because {provider_label} contacts-only replies also reach colleagues.",
            )
            self._mark_skipped(
                _VACATION_KEY,
                f"{provider_label} contacts-only replies also reach colleagues",
            )
            return
        if dest_endpoint.type == "gmail_api":
            self._migrate_gmail_vacation(vacation, dest_client)
            return
        if dest_endpoint.type in OUTLOOK_SETTINGS_TYPES:
            self._migrate_graph_vacation(
                vacation,
                dest_client,
                provider_label=_outlook_provider_label(dest_endpoint.type),
            )
            return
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

    def _migrate_gmail_vacation(self, vacation, client):
        source_values = self._gmail_vacation_payload(vacation)
        row = self._ledger_rows.get(_VACATION_KEY, {})
        owned = bool(row.get("match_key") and row.get("dest_ref") == "singleton")
        has_content = any(
            source_values[name] for name in ("responseSubject", "responseBodyPlainText", "responseBodyHtml")
        )
        if not vacation.enabled and not has_content and not owned:
            self.log(
                "info",
                "Skipping empty disabled vacation response because this job has not previously written it.",
            )
            self._mark_skipped(_VACATION_KEY)
            return
        if vacation.enabled and not has_content:
            self.log(
                "info",
                "Using default text for vacation reply because Gmail requires a subject or body.",
            )
            source_values["responseBodyPlainText"] = "I am away and will reply when I return."

        destination = self._retry(client.vacation, client) or {}
        if self.control.stopped or self.control.aborted:
            return
        desired_digest = self._gmail_vacation_digest(source_values)
        destination_digest = self._gmail_vacation_digest(destination)
        if owned:
            stored_source_digest, stored_destination_digest = self._split_gmail_match_key(row["match_key"])
            if stored_source_digest == desired_digest and destination_digest == stored_destination_digest:
                self._mark_already(
                    _VACATION_KEY,
                    owned=True,
                    match_key=self._gmail_match_key(desired_digest, destination_digest),
                    dest_ref="singleton",
                )
                return
        if self._normalize_gmail_vacation(destination) == self._normalize_gmail_vacation(source_values):
            self._mark_already(
                _VACATION_KEY,
                owned=owned,
                match_key=(self._gmail_match_key(desired_digest, destination_digest) if owned else None),
                dest_ref="singleton" if owned else None,
            )
            return
        if owned and destination_digest != stored_destination_digest:
            self.log(
                "warning",
                "Destination Gmail vacation response was edited after this job copied it; "
                "leaving the user's version unchanged.",
            )
            self._mark_skipped(_VACATION_KEY, "destination vacation response was edited")
            return
        if self.options.dry_run:
            self.log("info", "Would update Gmail vacation response.")
            self.progress.update("copied")
            self._write_ledger_after_copy(
                _VACATION_KEY,
                self._gmail_match_key(desired_digest, destination_digest),
                "singleton",
            )
            return
        result = self._retry(lambda: client.set_vacation(source_values), client)
        if result is None and (self.control.stopped or self.control.aborted):
            return
        saved_vacation = self._retry(client.vacation, client) or {}
        if self.control.stopped or self.control.aborted:
            return
        saved_digest = self._gmail_vacation_digest(saved_vacation)
        self._write_ledger_after_copy(
            _VACATION_KEY,
            self._gmail_match_key(desired_digest, saved_digest),
            "singleton",
        )
        self.progress.update("copied")

    def _migrate_graph_vacation(self, vacation, client, provider_label="Microsoft 365"):
        source_values = self._graph_vacation_payload(vacation, provider_label=provider_label)
        source_digest = self._graph_vacation_digest(source_values)
        row = self._ledger_rows.get(_VACATION_KEY, {})
        owned = bool(row.get("match_key") and row.get("dest_ref") == "singleton")
        if not owned and not vacation.enabled:
            if vacation.outlook is not None:
                has_body = bool(
                    vacation.outlook.get("internalReplyMessage")
                    or vacation.outlook.get("externalReplyMessage")
                )
            else:
                has_body = bool(vacation.html_body or vacation.text_body)
            if not has_body:
                self.log(
                    "info",
                    "Skipping empty disabled vacation response because this job has not previously written it.",
                )
                self._mark_skipped(_VACATION_KEY)
                return
        destination = self._retry(client.automatic_replies, client) or {}
        if self.control.stopped or self.control.aborted:
            return
        destination_digest = self._graph_vacation_digest(destination)
        if owned:
            stored_source_digest, stored_destination_digest = self._split_gmail_match_key(row["match_key"])
            if stored_source_digest == source_digest and destination_digest == stored_destination_digest:
                self._mark_already(
                    _VACATION_KEY,
                    owned=True,
                    match_key=self._gmail_match_key(source_digest, destination_digest),
                    dest_ref="singleton",
                )
                return
            if destination_digest != stored_destination_digest:
                self.log(
                    "warning",
                    f"Destination {provider_label} automatic replies were edited after this job copied them; "
                    "leaving the user's version unchanged.",
                )
                self._mark_skipped(
                    _VACATION_KEY,
                    f"destination {provider_label} automatic replies were edited",
                )
                return
        if destination_digest == source_digest:
            self._mark_already(
                _VACATION_KEY,
                owned=owned,
                match_key=self._gmail_match_key(source_digest, destination_digest) if owned else None,
                dest_ref="singleton" if owned else None,
            )
            return
        if self.options.dry_run:
            self.log("info", f"Would update {provider_label} automatic replies.")
            self.progress.update("copied")
            self._write_ledger_after_copy(
                _VACATION_KEY,
                self._gmail_match_key(source_digest, source_digest),
                "singleton",
            )
            return
        saved = self._retry(lambda: client.set_automatic_replies(source_values), client)
        if saved is None and (self.control.stopped or self.control.aborted):
            return
        if not isinstance(saved, dict):
            raise PermanentError(f"{provider_label} did not return the saved automatic-reply settings")
        saved_digest = self._graph_vacation_digest(saved)
        self._write_ledger_after_copy(
            _VACATION_KEY,
            self._gmail_match_key(source_digest, saved_digest),
            "singleton",
        )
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

    def _migrate_gmail_signature(
        self,
        signature,
        source_identity_count,
        source_signature_count,
        destination_identities,
        dest_client,
        dest_endpoint,
        destination_identity_error=None,
    ):
        if destination_identity_error is not None:
            raise destination_identity_error
        source_key = f"signature:{signature.email.casefold()}"
        email_field = "sendAsEmail" if dest_endpoint.type == "gmail_api" else "email"
        by_email = {}
        for identity in destination_identities:
            by_email.setdefault(self._text(identity.get(email_field)).casefold(), []).append(identity)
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
                f"{self._text(matches[0].get(email_field))!r} because each account has one identity.",
            )
        if not matches and dest_endpoint.type == "gmail_api" and source_signature_count == 1:
            primaries = [item for item in destination_identities if item.get("isPrimary") is True]
            if len(primaries) == 1:
                matches = primaries
                self.log(
                    "info",
                    f"Mapping the only source signature {signature.email!r} to primary "
                    f"Gmail sendAs identity {self._text(matches[0].get(email_field))!r}.",
                )
        if not matches:
            self.log(
                "warning",
                f"Skipping signature for {signature.email!r}; no destination identity matches.",
            )
            self._mark_skipped(source_key, "destination identity not found")
            return

        destination = matches[0]
        destination_email = self._text(destination.get(email_field))
        if dest_endpoint.type == "gmail_api":
            html_signature = self._signature_html(signature)
            source_signature_digest = self._digest(
                json.dumps({"signature": html_signature}, sort_keys=True, separators=(",", ":"))
            )
            destination_signature = destination.get("signature") or ""
            destination_signature_digest = self._digest(
                json.dumps(
                    {"signature": destination_signature},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            row = self._ledger_rows.get(source_key, {})
            owned = bool(row.get("match_key") and row.get("dest_ref") == destination_email)
            if owned:
                stored_source_digest, stored_destination_digest = self._split_gmail_match_key(
                    row["match_key"]
                )
                if (
                    stored_source_digest == source_signature_digest
                    and destination_signature_digest == stored_destination_digest
                ):
                    self._mark_already(
                        source_key,
                        owned=True,
                        match_key=self._gmail_match_key(
                            source_signature_digest,
                            destination_signature_digest,
                        ),
                        dest_ref=destination_email,
                    )
                    return
            if (destination.get("signature") or "") == html_signature:
                self._mark_already(
                    source_key,
                    owned=owned,
                    match_key=(
                        self._gmail_match_key(
                            source_signature_digest,
                            destination_signature_digest,
                        )
                        if owned
                        else None
                    ),
                    dest_ref=destination_email if owned else None,
                )
                return
            if self.options.dry_run:
                self.log("info", f"Would update signature for {destination_email!r}.")
                self.progress.update("copied")
                return
            saved_signature = self._retry(
                lambda: dest_client.set_signature(destination_email, html_signature),
                dest_client,
            )
            if self.control.stopped or self.control.aborted:
                return
            saved_value = saved_signature.get("signature") or "" if isinstance(saved_signature, dict) else ""
            saved_digest = self._digest(
                json.dumps({"signature": saved_value}, sort_keys=True, separators=(",", ":"))
            )
            self._mark_ledger(
                source_key,
                db.DONE,
                match_key=self._gmail_match_key(source_signature_digest, saved_digest),
                dest_ref=destination_email,
                error=None,
            )
        else:
            text = signature.text
            html = signature.html
            if (destination.get("textSignature") or "") == (text or "") and (
                destination.get("htmlSignature") or ""
            ) == (html or ""):
                self._mark_already(source_key)
                return
            if self.options.dry_run:
                self.log("info", f"Would update signature for {destination_email!r}.")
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
        source_signature_count,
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
                lambda signature=signature: (
                    self._migrate_gmail_signature(
                        signature,
                        source_identity_count,
                        source_signature_count,
                        destination_identities,
                        dest_client,
                        dest_endpoint,
                        destination_identity_error,
                    )
                    if dest_endpoint.type == "gmail_api"
                    else self._migrate_signature(
                        signature,
                        source_identity_count,
                        destination_identities,
                        dest_client,
                        destination_identity_error,
                    )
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
            source_gmail_filters = []
            source_gmail_filter_error = None
            source_gmail_labels = []
            source_gmail_labels_error = None
            source_rules = []
            source_rule_skipped = []
            source_outlook_rules = []
            source_outlook_rule_error = None
            source_outlook_folder_maps = ({}, {})
            source_outlook_folder_error = None
            source_outlook_direct_rules = []
            source_outlook_direct_skipped = []
            managed_script_skipped = []
            source_scripts_for_gmail = source_scripts
            source_rules_for_outlook = source_scripts
            if self.options.settings_filters:
                if source_endpoint.type == "gmail_api":
                    source_gmail_filters, source_gmail_filter_error = self._capture_read(
                        lambda: self._retry(source.filters, source) or []
                    )
                    source_gmail_filters = source_gmail_filters or []
                    if source_gmail_filters and source_gmail_filter_error is None:
                        source_gmail_labels, source_gmail_labels_error = self._capture_read(
                            lambda: self._retry(source.labels, source) or []
                        )
                        source_gmail_labels = source_gmail_labels or []
                    if (
                        dest_endpoint.type in OUTLOOK_SETTINGS_TYPES
                        and source_gmail_filter_error is None
                        and source_gmail_labels_error is None
                    ):
                        source_rules, source_rule_skipped = gmail_filters_to_rules(
                            source_gmail_filters,
                            source_gmail_labels,
                            self.options,
                            self.log,
                        )
                elif source_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                    source_outlook_rules, source_outlook_rule_error = self._capture_read(
                        lambda: self._retry(source.rules, source) or []
                    )
                    source_outlook_rules = source_outlook_rules or []
                    if source_outlook_rule_error is None:
                        source_outlook_folder_maps, source_outlook_folder_error = self._capture_read(
                            lambda: self._retry(source.folders, source)
                        )
                        source_outlook_folder_maps = source_outlook_folder_maps or ({}, {})
                        ids_to_paths = (
                            source_outlook_folder_maps[0] if source_outlook_folder_error is None else {}
                        )
                        if dest_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                            (
                                source_outlook_direct_rules,
                                source_outlook_direct_skipped,
                            ) = self._direct_outlook_rules(
                                source_outlook_rules,
                                ids_to_paths,
                                destination_type=dest_endpoint.type,
                            )
                        else:
                            source_rules, source_rule_skipped = outlook_rules_to_rules(
                                source_outlook_rules,
                                self.log,
                                ids_to_paths=ids_to_paths,
                                provider_label=_outlook_provider_label(source_endpoint.type),
                            )
                            source_rules, stop_skipped = expand_stop(
                                source_rules,
                                source_rule_skipped,
                            )
                            source_rule_skipped.extend(stop_skipped)
                else:
                    source_scripts, source_script_error = self._capture_read(
                        lambda: self._read_scripts(source, source_endpoint)
                    )
                    source_scripts = source_scripts or []
                    if (
                        dest_endpoint.type in ("gmail_api", *OUTLOOK_SETTINGS_TYPES)
                        and source_script_error is None
                    ):
                        parser_scripts = []
                        source_scripts_for_gmail = []
                        for entry in source_scripts:
                            if (
                                source_endpoint.type == "jmap"
                                and entry.get("name") == "managed"
                                and self._has_capability(source, VACATIONRESPONSE)
                            ):
                                managed_script_skipped.append("managed")
                                continue
                            source_scripts_for_gmail.append(entry)
                            if entry.get("error"):
                                continue
                            script = entry["script"]
                            parser_scripts.append(script)
                        source_rules, source_rule_skipped = sieve_scripts_to_rules(
                            parser_scripts, log=self.log
                        )
                        if dest_endpoint.type == "gmail_api":
                            source_rules, stop_skipped = expand_stop(
                                source_rules,
                                source_rule_skipped,
                            )
                            source_rule_skipped.extend(stop_skipped)
                        source_rules_for_outlook = source_scripts_for_gmail

            source_vacation = None
            source_vacation_error = None
            has_vacation = self.options.settings_vacation and (
                source_endpoint.type == "gmail_api"
                or (source_endpoint.type == "jmap" and self._has_capability(source, VACATIONRESPONSE))
                or source_endpoint.type in OUTLOOK_SETTINGS_TYPES
            )
            if has_vacation:
                vacation_reader = (
                    source.vacation
                    if source_endpoint.type == "gmail_api"
                    else source.automatic_replies
                    if source_endpoint.type in OUTLOOK_SETTINGS_TYPES
                    else source.vacation_response
                )
                record, source_vacation_error = self._capture_read(
                    lambda: self._retry(vacation_reader, source)
                )
                if source_vacation_error is None:
                    if source_endpoint.type == "gmail_api":
                        source_vacation = self._gmail_vacation_from_record(record)
                    elif source_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                        source_vacation = self._graph_vacation_from_record(
                            record,
                            self.log,
                            provider_label=_outlook_provider_label(source_endpoint.type),
                        )
                    else:
                        source_vacation = self._vacation_from_record(record)

            source_identity_records = []
            source_signatures = []
            source_signature_conflicts = []
            source_identity_error = None
            skip_signatures = self.options.settings_signatures and any(
                endpoint_type in OUTLOOK_SETTINGS_TYPES
                for endpoint_type in (source_endpoint.type, dest_endpoint.type)
            )
            if skip_signatures:
                if "ews_settings" in (source_endpoint.type, dest_endpoint.type):
                    self.log(
                        "info",
                        "Exchange (EWS) signatures are not exposed by a supported API; skipped.",
                    )
                else:
                    self.log("info", "Microsoft 365 has no API for signatures; skipped.")
            if (
                self.options.settings_signatures
                and not skip_signatures
                and source_endpoint.type in ("jmap", "gmail_api")
            ):
                identity_reader = source.send_as if source_endpoint.type == "gmail_api" else source.identities
                source_identity_records, source_identity_error = self._capture_read(
                    lambda: self._retry(identity_reader, source) or []
                )
                source_identity_records = source_identity_records or []
                if source_identity_error is None:
                    if source_endpoint.type == "gmail_api":
                        source_signatures, source_signature_conflicts = self._gmail_source_signatures(
                            source_identity_records
                        )
                    else:
                        source_signatures, source_signature_conflicts = self._source_signatures(
                            source_identity_records
                        )

            need_destination_scripts = (
                self.options.settings_filters and dest_endpoint.type in ("jmap", "managesieve")
            ) or (has_vacation and dest_endpoint.type == "managesieve")
            destination_scripts = []
            destination_script_error = None
            if need_destination_scripts:
                destination_scripts, destination_script_error = self._capture_read(
                    lambda: self._read_scripts(destination, dest_endpoint)
                )
                destination_scripts = destination_scripts or []
            destination_gmail_filters = []
            destination_gmail_filter_error = None
            destination_gmail_labels = []
            destination_gmail_labels_error = None
            if self.options.settings_filters and dest_endpoint.type == "gmail_api":
                destination_gmail_filters, destination_gmail_filter_error = self._capture_read(
                    lambda: self._retry(destination.filters, destination) or []
                )
                destination_gmail_filters = destination_gmail_filters or []
                destination_gmail_labels, destination_gmail_labels_error = self._capture_read(
                    lambda: self._retry(destination.labels, destination) or []
                )
                destination_gmail_labels = destination_gmail_labels or []
            destination_outlook_rules = []
            destination_outlook_rule_error = None
            destination_outlook_folder_maps = ({}, {})
            destination_outlook_folder_error = None
            if self.options.settings_filters and dest_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                destination_outlook_rules, destination_outlook_rule_error = self._capture_read(
                    lambda: self._retry(destination.rules, destination) or []
                )
                destination_outlook_rules = destination_outlook_rules or []
                destination_outlook_folder_maps, destination_outlook_folder_error = self._capture_read(
                    lambda: self._retry(destination.folders, destination)
                )
                destination_outlook_folder_maps = destination_outlook_folder_maps or ({}, {})
            destination_identity_records = []
            destination_identity_error = None
            if source_signatures and dest_endpoint.type in ("jmap", "gmail_api"):
                identity_reader = (
                    destination.send_as if dest_endpoint.type == "gmail_api" else destination.identities
                )
                destination_identity_records, destination_identity_error = self._capture_read(
                    lambda: self._retry(identity_reader, destination) or []
                )
                destination_identity_records = destination_identity_records or []

            self._all_scripts = destination_scripts
            if not self.options.settings_filters:
                filter_total = 0
            elif source_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                filter_total = 1 if source_outlook_rule_error is not None else len(source_outlook_rules)
            elif source_endpoint.type == "gmail_api":
                filter_total = 1 if source_gmail_filter_error is not None else len(source_gmail_filters)
            elif dest_endpoint.type == "gmail_api":
                filter_total = (
                    len(source_rules)
                    + len(source_rule_skipped)
                    + sum(1 for entry in source_scripts_for_gmail if entry.get("error"))
                    + len(managed_script_skipped)
                )
                if source_script_error is not None:
                    filter_total += 1
            elif dest_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                filter_total = (
                    len(source_rules)
                    + len(source_rule_skipped)
                    + sum(1 for entry in source_rules_for_outlook if entry.get("error"))
                    + len(managed_script_skipped)
                )
                if source_script_error is not None:
                    filter_total += 1
            else:
                filter_total = len(source_scripts) + int(source_script_error is not None)
            total = filter_total
            if has_vacation:
                total += 1
            total += len(source_signatures) + len(source_signature_conflicts)
            if source_identity_error is not None:
                total += 1
            self.progress.set_total(total)

            if source_gmail_filter_error is not None:
                self._handle_item(
                    "gmail:filter-list",
                    lambda: self._raise(source_gmail_filter_error),
                )
            if source_script_error is not None:
                self._handle_item(
                    "sieve:source-list",
                    lambda: self._raise(source_script_error),
                )
            if source_outlook_rule_error is not None:
                self._handle_item(
                    "outlook:rule-list",
                    lambda: self._raise(source_outlook_rule_error),
                )

            if self.options.settings_filters and not self.control.stopped and not self.control.aborted:
                if source_endpoint.type == "gmail_api":
                    if source_gmail_filter_error is None:
                        if dest_endpoint.type == "gmail_api":
                            label_maps = self._gmail_label_maps(destination_gmail_labels)
                            self._copy_gmail_source_filters_to_gmail(
                                source_gmail_filters,
                                source_gmail_labels,
                                source_gmail_labels_error,
                                destination,
                                destination_gmail_filters,
                                destination_gmail_filter_error,
                                destination_gmail_labels_error,
                                label_maps,
                            )
                        elif dest_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                            if source_gmail_labels_error is not None:
                                for index, gmail_filter in enumerate(source_gmail_filters, 1):
                                    source_key = (
                                        f"gmail-filter:{gmail_filter.get('id') or f'unknown-{index}'}"
                                    )
                                    self._handle_item(
                                        source_key,
                                        lambda error=source_gmail_labels_error: self._raise(error),
                                    )
                            else:
                                self._copy_rules_to_outlook(
                                    source_rules,
                                    source_rule_skipped,
                                    [],
                                    destination,
                                    destination_outlook_rules,
                                    destination_outlook_rule_error,
                                    destination_outlook_folder_error,
                                    destination_outlook_folder_maps,
                                    source_label="Gmail",
                                    folders_mapped=True,
                                    destination_label=_outlook_provider_label(dest_endpoint.type),
                                )
                        else:
                            capabilities = (
                                destination.sieve_extensions()
                                if dest_endpoint.type == "jmap"
                                else getattr(destination, "sieve_capabilities", set())
                            )
                            self._copy_gmail_source_filters_to_sieve(
                                source_gmail_filters,
                                source_gmail_labels,
                                source_gmail_labels_error,
                                destination,
                                dest_endpoint,
                                destination_scripts,
                                destination_script_error,
                                capabilities,
                            )
                elif source_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                    provider_label = _outlook_provider_label(source_endpoint.type)
                    if dest_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                        self._copy_rules_to_outlook(
                            source_outlook_direct_rules,
                            source_outlook_direct_skipped,
                            [],
                            destination,
                            destination_outlook_rules,
                            destination_outlook_rule_error,
                            destination_outlook_folder_error,
                            destination_outlook_folder_maps,
                            direct=True,
                            source_label=provider_label,
                            destination_label=_outlook_provider_label(dest_endpoint.type),
                        )
                    elif dest_endpoint.type == "gmail_api":
                        self._copy_rules_to_gmail(
                            source_rules,
                            source_rule_skipped,
                            [],
                            destination,
                            destination_gmail_filters,
                            destination_gmail_filter_error,
                            destination_gmail_labels_error,
                            self._gmail_label_maps(destination_gmail_labels),
                            source_label=provider_label,
                        )
                    else:
                        capabilities = (
                            destination.sieve_extensions()
                            if dest_endpoint.type == "jmap"
                            else getattr(destination, "sieve_capabilities", set())
                        )
                        self._copy_rules_to_sieve(
                            source_rules,
                            source_rule_skipped,
                            provider_label,
                            destination,
                            dest_endpoint,
                            destination_scripts,
                            destination_script_error,
                            capabilities,
                            script_name="Outlook",
                        )
                elif dest_endpoint.type == "gmail_api":
                    if source_script_error is None:
                        for script_name in managed_script_skipped:
                            self.log(
                                "info",
                                "Skipping Stalwart's generated 'managed' vacation script; "
                                "its vacation response is copied separately.",
                            )
                            self._mark_skipped(f"sieve:{script_name}")
                        self._copy_rules_to_gmail(
                            source_rules,
                            source_rule_skipped,
                            source_scripts_for_gmail,
                            destination,
                            destination_gmail_filters,
                            destination_gmail_filter_error,
                            destination_gmail_labels_error,
                            self._gmail_label_maps(destination_gmail_labels),
                        )
                elif dest_endpoint.type in OUTLOOK_SETTINGS_TYPES:
                    if source_script_error is None:
                        for script_name in managed_script_skipped:
                            self.log(
                                "info",
                                "Skipping Stalwart's generated 'managed' vacation script; "
                                "its vacation response is copied separately.",
                            )
                            self._mark_skipped(f"sieve:{script_name}")
                        self._copy_rules_to_outlook(
                            source_rules,
                            source_rule_skipped,
                            source_rules_for_outlook,
                            destination,
                            destination_outlook_rules,
                            destination_outlook_rule_error,
                            destination_outlook_folder_error,
                            destination_outlook_folder_maps,
                            destination_label=_outlook_provider_label(dest_endpoint.type),
                        )
                else:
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
                                "Skipping Stalwart's generated 'managed' vacation script; "
                                "its vacation response is copied separately.",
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
                    or (
                        "singleton"
                        if dest_endpoint.type in ("jmap", "gmail_api", *OUTLOOK_SETTINGS_TYPES)
                        else _VACATION_SCRIPT
                    ),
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
                    len(source_signatures) + len(source_signature_conflicts),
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
            if self.control.stopped or self.control.aborted or isinstance(wrap(exc), RunStopped):
                return self._finish_stopped()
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

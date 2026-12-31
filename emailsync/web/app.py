"""FastAPI application and browser UI."""

import asyncio
import io
import json
import os
import re
import secrets
import shutil
import time
import uuid
import zipfile
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import UploadFile as StarletteUploadFile

from emailsync.accounts import ADMIN_MODES, load_accounts, resolve_endpoint, supports_act_as
from emailsync.config import Settings, load_settings
from emailsync.connectors.dav import DavClient
from emailsync.connectors.jmap import SIEVE, JmapClient
from emailsync.crypto import SecretBox
from emailsync.dav.collections import collection_rows
from emailsync.dav.ews_dest import EwsCalendarsDestination, EwsContactsDestination
from emailsync.dav.ews_source import EwsDavSource
from emailsync.dav.graph_dest import GraphCalendarsDestination, GraphContactsDestination
from emailsync.dav.graph_source import GraphSource
from emailsync.dav.jmap_dest import JmapDavDestination
from emailsync.dav.source import DavSource, check_takeout_files
from emailsync.db import Store
from emailsync.jobs.manager import (
    JobManager,
    ResetConfirmationRequired,
    _identity,
    merge_saved_settings,
    url_key,
)
from emailsync.mail.dest import make_dest
from emailsync.mail.folders import folder_rows, format_folder_map, mbox_label_rows, parse_folder_map
from emailsync.mail.mbox import MBOX_FILE_SUFFIXES
from emailsync.mail.source import make_source
from emailsync.notify.settings import (
    environment_overrides,
    load_notification_settings,
    save_notification_settings,
)
from emailsync.oauth import OAuthService, TokenManager
from emailsync.options import (
    KINDS,
    OUTLOOK_SETTINGS_TYPES,
    Endpoint,
    JobConfig,
    Options,
    act_as_error,
)
from emailsync.providers import ENDPOINT_PRESETS, GOOGLE_WORKSPACE_ADMIN_SCOPES, PROVIDER_PRESETS
from emailsync.settings.ews import EwsSettingsClient
from emailsync.settings.gmail import GmailSettingsClient
from emailsync.settings.managesieve import ManageSieveClient
from emailsync.settings.outlook import GraphSettingsClient
from emailsync.web.auth import SESSION_COOKIE, SESSION_MAX_AGE_SECONDS, WebAuth, require_auth, safe_next

PACKAGE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
ACCOUNT_TYPE_LABELS = {
    "jmap": "JMAP",
    "imap": "IMAP",
    "ews": "Exchange Web Services",
    "carddav": "CardDAV",
    "caldav": "CalDAV",
    "google": "Google",
    "google_workspace": "Google Workspace (service account)",
    "microsoft": "Microsoft 365 / Outlook",
    "microsoft_app": "Microsoft 365 (app-only)",
}
templates.env.globals["account_type_labels"] = ACCOUNT_TYPE_LABELS
templates.env.globals["endpoint_presets"] = ENDPOINT_PRESETS
templates.env.globals["supports_act_as"] = supports_act_as


def _localtime(value, iso=False):
    value = datetime.fromtimestamp(float(value)).astimezone()
    return value.isoformat(timespec="seconds") if iso else value.strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["localtime"] = _localtime
PENDING_EDIT_TTL_SECONDS = 30 * 60


@dataclass
class PendingEdit:
    job_id: int
    config: JobConfig
    upload_dirs: set[Path]
    then_run: bool
    created: float


def _format_job(job, store=None):
    config = job["config"]
    options = config.get("options") or {}
    job_config = JobConfig.from_dict(config)
    two_way_kinds = job_config.two_way_kinds()
    kind_labels = {
        "mail": "Mail",
        "contacts": "Contacts",
        "calendars": "Calendars",
        "settings": "Account settings",
    }
    endpoint_labels = {
        "imap": "IMAP",
        "gmail": "Gmail",
        "jmap": "JMAP",
        "ews": "Exchange (EWS)",
        "mbox": "Google Takeout",
        "carddav": "CardDAV",
        "caldav": "CalDAV",
        "file": "Takeout file",
        "graph": "Microsoft 365",
        "managesieve": "ManageSieve",
        "gmail_api": "Gmail",
        "graph_settings": "Microsoft 365",
        "ews_settings": "Exchange (EWS)",
    }
    summaries = []
    for kind, pair in config.get("endpoints", {}).items():
        source, dest = pair.get("source"), pair.get("dest")
        if source and dest:
            source_type = source.get("type", "?")
            dest_type = dest.get("type", "?")
            summaries.append(
                f"{kind_labels.get(kind, kind.title())}: "
                f"{endpoint_labels.get(source_type, source_type)} → "
                f"{endpoint_labels.get(dest_type, dest_type)}"
            )
    return {
        **job,
        "summary": " · ".join(summaries) or "No configured migrations",
        "dry_run": bool(options.get("dry_run")),
        "draft": job["status"] == "not_started",
        "editable": job["status"] not in ("running", "queued"),
        "two_way_enabled": bool(options.get("two_way")),
        "two_way_kinds": two_way_kinds,
        "one_way_kinds": [kind for kind in job_config.enabled_kinds() if kind not in two_way_kinds],
        "deleted_counts": store.dav_deleted_count(job["id"]) if store else {},
        "pending_deletions": (
            store.get_pending_deletions(job["id"]) if store else job.get("pending_deletions") or []
        ),
    }


def _parse_bulk_users(text):
    users = []
    errors = []
    sources = {}
    destinations = {}
    for line_number, raw_line in enumerate(str(text or "").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "->" in line or "→" in line:
            groups = re.split(r"\s*(?:->|→)\s*", line)
            if len(groups) > 2:
                errors.append(f"line {line_number}: more than two addresses.")
                continue
            if len(groups) != 2:
                errors.append(f"line {line_number}: enter a source and destination mailbox.")
                continue
            addresses = [token for group in groups for token in re.split(r"[\s,]+", group.strip()) if token]
            if len(addresses) > 2:
                errors.append(f"line {line_number}: more than two addresses.")
                continue
            if len(addresses) != 2 or any(not group.strip() for group in groups):
                errors.append(f"line {line_number}: enter a source and destination mailbox.")
                continue
            source, destination = addresses
        elif "," in line:
            groups = line.split(",")
            if len(groups) > 2:
                errors.append(f"line {line_number}: more than two addresses.")
                continue
            addresses = [token for group in groups for token in group.split()]
            if len(addresses) > 2:
                errors.append(f"line {line_number}: more than two addresses.")
                continue
            if len(groups) != 2 or len(addresses) != 2 or any(not group.strip() for group in groups):
                errors.append(f"line {line_number}: enter a source and destination mailbox.")
                continue
            source, destination = addresses
        else:
            addresses = line.split()
            if len(addresses) > 2:
                errors.append(f"line {line_number}: more than two addresses.")
                continue
            if not addresses:
                errors.append(f"line {line_number}: enter a mailbox.")
                continue
            source = addresses[0]
            destination = addresses[1] if len(addresses) == 2 else source

        for mailbox in (source, destination):
            if error := act_as_error(mailbox):
                message = f"line {line_number}: invalid act_as: {error}"
                if message not in errors:
                    errors.append(message)
        source_key, destination_key = source.casefold(), destination.casefold()
        if source_key in sources:
            errors.append(
                f"line {line_number}: source mailbox is repeated (first seen on line {sources[source_key]})."
            )
        else:
            sources[source_key] = line_number
        if destination_key in destinations:
            errors.append(
                f"line {line_number}: destination mailbox is repeated "
                f"(first seen on line {destinations[destination_key]})."
            )
        else:
            destinations[destination_key] = line_number
        users.append((line_number, source, destination))
    if not users:
        errors.append("Bulk create: enter at least one user.")
    return users, errors


def _endpoint_identities(config):
    return {
        (kind, side): _identity(endpoint)
        for kind, pair in config.endpoints.items()
        for side, endpoint in pair.items()
        if endpoint is not None
    }


def _duplicate_job(config, jobs):
    configured = [
        (kind, side, endpoint)
        for kind, pair in config.endpoints.items()
        for side, endpoint in pair.items()
        if endpoint is not None
    ]
    for job, identities in jobs:
        if configured and all(
            identities.get((kind, side)) == _identity(endpoint) for kind, side, endpoint in configured
        ):
            return job
    return None


def _config_to_values(public_config, import_dir=None):
    values = {"name": public_config.get("name", "")}
    endpoints = public_config.get("endpoints") or {}
    import_root = Path(import_dir).expanduser().resolve() if import_dir is not None else None
    endpoint_fields = (
        "type",
        "account_id",
        "host",
        "port",
        "security",
        "url",
        "username",
        "act_as",
        "ews_auth",
    )
    for kind in KINDS:
        pair = endpoints.get(kind) or {}
        for side in ("source", "dest"):
            prefix = f"{kind}_{side}_"
            endpoint = pair.get(side) or {}
            values[prefix + "type"] = endpoint.get("type") or "none"
            for field in endpoint_fields[1:]:
                value = endpoint.get(field, "")
                values[prefix + field] = "" if value is None else value
            values[prefix + "insecure_tls"] = "on" if endpoint.get("insecure_tls") else ""
            values[prefix + "files_existing"] = ", ".join(
                Path(filename).name for filename in endpoint.get("files") or []
            )
            if kind == "mail" and side == "source" and endpoint.get("type") == "mbox":
                files = endpoint.get("files") or []
                if import_root is None:
                    values[prefix + "import_files"] = files
                else:
                    import_files = []
                    kept_files = []
                    for filename in files:
                        try:
                            Path(filename).expanduser().resolve().relative_to(import_root)
                            import_files.append(filename)
                        except (OSError, RuntimeError, ValueError):
                            kept_files.append({"path": filename, "name": Path(filename).name})
                    values[prefix + "import_files"] = import_files
                    values[prefix + "kept_files"] = kept_files

    options = Options.from_dict(public_config.get("options"))
    values.update(
        {
            "workers": options.workers,
            "dedup_scope": options.dedup_scope,
            "archive_target": options.archive_target,
            "since": options.since,
            "sync_interval_minutes": options.sync_interval_minutes,
            "full_check_hours": options.full_check_hours,
            "max_deletions": options.max_deletions,
            "max_deletion_percent": options.max_deletion_percent,
            "folder_map": format_folder_map(options.folder_map),
            "exclude_folders": "\n".join(options.exclude_folders),
            "address_book_map": format_folder_map(options.address_book_map),
            "exclude_address_books": "\n".join(options.exclude_address_books),
            "calendar_map": format_folder_map(options.calendar_map),
            "exclude_calendars": "\n".join(options.exclude_calendars),
        }
    )
    for field in (
        "include_spam",
        "include_trash",
        "proton_bridge_layout",
        "skip_deleted",
        "gmail_important_as_folder",
        "dry_run",
        "verify",
        "sync_flags_labels",
        "remove_stale_labels",
        "update_changed_items",
        "two_way",
        "notify",
    ):
        if getattr(options, field):
            values[field] = "on"
    for field in ("settings_filters", "settings_vacation", "settings_signatures"):
        values[field] = "on" if getattr(options, field) else ""
    values["graph_contact_photos"] = "on" if options.graph_contact_photos else ""
    values["graph_event_attachments"] = "on" if options.graph_event_attachments else ""
    return values


def _notification_values(notification_settings):
    values = {
        name: getattr(notification_settings, name)
        for name in (
            "base_url",
            "email_enabled",
            "smtp_host",
            "smtp_port",
            "smtp_security",
            "smtp_username",
            "email_from",
            "email_to",
            "webhook_enabled",
            "webhook_format",
            "webhook_header_name",
            "on_failed",
            "on_errors",
            "on_review",
            "on_success",
            "digest",
            "digest_time",
            "digest_weekday",
        )
    }
    values["smtp_password"] = ""
    values["webhook_header_value"] = ""
    values["webhook_url"] = ""
    values["webhook_url_hint"] = _masked_webhook_url(notification_settings.webhook_url)
    values["webhook_url_saved"] = bool(notification_settings.webhook_url)
    values["smtp_password_saved"] = bool(notification_settings.smtp_password)
    values["webhook_header_value_saved"] = bool(notification_settings.webhook_header_value)
    return values


def _masked_webhook_url(value):
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme and parsed.hostname:
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            return f"{parsed.scheme}://{host}…"
    except ValueError:
        pass
    return "Saved webhook URL…"


def _notification_locked_fields(env_fields):
    locked = set(env_fields)
    if "smtp_password" in env_fields:
        locked.update({"smtp_host", "smtp_port", "smtp_security", "smtp_username"})
    if "webhook_header_value" in env_fields:
        locked.add("webhook_url")
    return locked


def _notification_settings_from_form(form, store, secretbox, env_fields):
    settings = load_notification_settings(store, secretbox, environ={})
    locked_fields = _notification_locked_fields(env_fields)
    old_smtp_target = (settings.smtp_host.lower(), settings.smtp_port, settings.smtp_security)
    old_smtp_password = settings.smtp_password
    old_webhook_url = settings.webhook_url
    old_webhook_header_value = settings.webhook_header_value
    notices = []
    for name in ("base_url", "smtp_host", "smtp_security", "smtp_username", "email_from", "email_to"):
        if name not in locked_fields:
            setattr(settings, name, str(form.get(name) or "").strip())
    if "smtp_port" not in locked_fields:
        settings.smtp_port = int(form.get("smtp_port") or 587)
    if "smtp_password" not in env_fields:
        if form.get("clear_smtp_password"):
            settings.smtp_password = ""
        elif form.get("smtp_password"):
            settings.smtp_password = str(form.get("smtp_password"))
    if (
        "smtp_password" not in env_fields
        and old_smtp_password
        and old_smtp_target != (settings.smtp_host.lower(), settings.smtp_port, settings.smtp_security)
        and not form.get("smtp_password")
    ):
        settings.smtp_password = ""
        notices.append(
            "SMTP password was cleared because the SMTP host, port or encryption changed; "
            "re-enter it to use SMTP authentication."
        )
    if "webhook_url" not in locked_fields:
        if form.get("clear_webhook_url"):
            settings.webhook_url = ""
        elif form.get("webhook_url"):
            settings.webhook_url = str(form.get("webhook_url")).strip()
    if "webhook_format" not in env_fields:
        settings.webhook_format = str(form.get("webhook_format") or "json")
    if "webhook_header_name" not in env_fields:
        settings.webhook_header_name = str(form.get("webhook_header_name") or "").strip()
    if "webhook_header_value" not in env_fields:
        if form.get("clear_webhook_header_value"):
            settings.webhook_header_value = ""
        elif form.get("webhook_header_value"):
            settings.webhook_header_value = str(form.get("webhook_header_value"))
    if (
        "webhook_header_value" not in env_fields
        and old_webhook_header_value
        and old_webhook_url != settings.webhook_url
        and not form.get("webhook_header_value")
    ):
        settings.webhook_header_value = ""
        notices.append(
            "Webhook header value was cleared because the URL changed; re-enter it for the new URL."
        )
    settings.email_enabled = bool(form.get("email_enabled"))
    settings.webhook_enabled = bool(form.get("webhook_enabled"))
    settings.on_failed = bool(form.get("on_failed"))
    settings.on_errors = bool(form.get("on_errors"))
    settings.on_review = bool(form.get("on_review"))
    settings.on_success = str(form.get("on_success") or "milestones")
    settings.digest = str(form.get("digest") or "off")
    settings.digest_time = str(form.get("digest_time") or "08:00")
    settings.digest_weekday = int(form.get("digest_weekday") or 0)
    return settings, notices


ACCOUNT_SECRET_FIELDS = (
    "password",
    "token",
    "client_secret",
    "access_token",
    "refresh_token",
    "expires_at",
    "resource_tokens",
    "service_account_key",
    "app_client_secret",
    "app_certificate_key",
)


def _microsoft_certificate_record(certificate, private_key):
    expires = certificate.not_valid_after_utc.replace(microsecond=0)
    return {
        "pem": certificate.public_bytes(serialization.Encoding.PEM).decode(),
        "key": private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        "thumbprint": certificate.fingerprint(hashes.SHA1()).hex().upper(),
        "expires": expires.isoformat().replace("+00:00", "Z"),
    }


def _validate_microsoft_certificate(cert_pem, key_pem):
    if not str(cert_pem or "").strip() or not str(key_pem or "").strip():
        raise ValueError("Paste both the certificate PEM and its private key PEM.")
    try:
        certificate = x509.load_pem_x509_certificate(str(cert_pem).encode())
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise ValueError("Enter a valid certificate PEM.") from None
    try:
        private_key = serialization.load_pem_private_key(str(key_pem).encode(), password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise ValueError("Enter a valid unencrypted private key PEM.") from None
    if not isinstance(private_key, rsa.RSAPrivateKey) or private_key.key_size < 2048:
        raise ValueError("The certificate private key must be RSA with at least 2048 bits.")
    try:
        public_key = certificate.public_key()
    except UnsupportedAlgorithm:
        raise ValueError("The certificate public key algorithm is unsupported.") from None
    if not isinstance(public_key, rsa.RSAPublicKey) or (
        public_key.public_numbers() != private_key.public_key().public_numbers()
    ):
        raise ValueError("The certificate does not match the private key.")
    now = datetime.now(UTC)
    if certificate.not_valid_after_utc <= now:
        raise ValueError("The certificate has expired.")
    if certificate.not_valid_before_utc > now:
        raise ValueError("The certificate is not valid yet.")
    return _microsoft_certificate_record(certificate, private_key)


def _generate_microsoft_certificate(account_name, validity_years):
    try:
        years = int(validity_years)
    except (TypeError, ValueError):
        raise ValueError("Choose a certificate validity of 1 or 2 years.") from None
    if years not in (1, 2):
        raise ValueError("Choose a certificate validity of 1 or 2 years.")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    common_name = f"email-sync {account_name}".encode()[:64].decode("utf-8", "ignore").rstrip()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now.replace(tzinfo=None))
        .not_valid_after((now + timedelta(days=365 * years)).replace(tzinfo=None))
        .sign(private_key, hashes.SHA256())
    )
    return _microsoft_certificate_record(certificate, private_key)


def _certificate_badge(config, now=None):
    expires = str(config.get("app_certificate_expires") or "")
    try:
        expires_at = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    except ValueError:
        return "", "queued"
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    now = now or datetime.now(UTC)
    if expires_at <= now:
        status = "failed"
    elif expires_at <= now + timedelta(days=30):
        status = "paused"
    else:
        status = "completed"
    return expires_at.date().isoformat(), status


def _validate_service_account_key(value):
    try:
        key_info = json.loads(value)
    except (TypeError, ValueError):
        raise ValueError("Enter a valid service account JSON key.") from None
    if not isinstance(key_info, dict):
        raise ValueError("Service account JSON key must be an object.")
    if key_info.get("type") != "service_account":
        raise ValueError("Service account JSON key must have type 'service_account'.")
    required = ("client_email", "client_id", "private_key_id", "private_key")
    if any(not isinstance(key_info.get(field), str) or not key_info[field].strip() for field in required):
        raise ValueError("Service account JSON key is missing required fields.")
    try:
        private_key = serialization.load_pem_private_key(
            key_info["private_key"].encode(),
            password=None,
        )
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise ValueError("Service account JSON key must contain a valid RSA private key.") from None
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise ValueError("Service account JSON key must contain a valid RSA private key.")
    return key_info


def _account_port(config):
    port = int(config.get("port") or 0)
    if config.get("type") in ("imap", "gmail"):
        return port or (993 if (config.get("security") or "ssl") == "ssl" else 143)
    return port


def _account_target(config):
    return (
        config.get("type", ""),
        url_key(config.get("url")),
        str(config.get("host") or "").lower(),
        _account_port(config),
        config.get("security") or "ssl",
        str(config.get("username") or "").lower(),
        bool(config.get("insecure_tls")),
        url_key(config.get("issuer_url")),
    )


def _safe_form_values(form):
    values = {
        key: value
        for key, value in form.items()
        if not key.endswith(("_password", "_token", "_client_secret"))
        and not isinstance(value, StarletteUploadFile)
    }
    if hasattr(form, "getlist"):
        selected = form.getlist("mail_source_import_files")
        if selected:
            values["mail_source_import_files"] = selected
        kept = form.getlist("mail_source_kept_files")
        if kept:
            values["mail_source_kept_files"] = [
                {"path": str(path), "name": Path(str(path)).name} for path in kept
            ]
        for key in form.keys():
            if key.endswith("_staged_files"):
                values[key] = [
                    {"id": str(upload_id), "name": str(upload_id).split("/", 1)[-1]}
                    for upload_id in form.getlist(key)
                ]
    values["graph_contact_photos"] = "on" if form.get("graph_contact_photos") else ""
    values["graph_event_attachments"] = "on" if form.get("graph_event_attachments") else ""
    if form.get("settings_options_present"):
        for option in ("settings_filters", "settings_vacation", "settings_signatures"):
            values[option] = "on" if form.get(option) else ""
    return values


def _reauth_account_id(job, store):
    match = re.search(r"Sign-in for account '(.+?)' has expired or was revoked", job.get("last_error") or "")
    if not match:
        return None
    account_name = match.group(1)
    for pair in job.get("config", {}).get("endpoints", {}).values():
        for endpoint in pair.values():
            if endpoint and endpoint.get("account_id"):
                account = store.get_account(endpoint["account_id"])
                if account and account["name"] == account_name:
                    return endpoint["account_id"]
    return None


def _progress(tasks):
    for task in tasks:
        done = task["already"] + task["copied"] + task["skipped"] + task["failed"]
        task["progress"] = min(100, round(done * 100 / task["total"])) if task["total"] else 0
        elapsed = max(
            1, (task.get("finished_at") or task.get("started_at") or 0) - (task.get("started_at") or 0)
        )
        task["rate"] = round(task.get("bytes", 0) / elapsed / 1024, 1)
    return tasks


def _save_upload(source, path, filename, max_bytes):
    written = 0
    with path.open("wb") as output:
        while chunk := source.read(1024 * 1024):
            written += len(chunk)
            if max_bytes is not None and written > max_bytes:
                output.close()
                path.unlink(missing_ok=True)
                raise ValueError(
                    f"{filename} is larger than the {max_bytes // (1024 * 1024)} MB upload limit"
                )
            output.write(chunk)


def _staged_upload_path(uploads_dir, value, suffixes) -> Path:
    error = "This uploaded file has expired or is invalid; choose it again."
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f-]{36}/[^/\\]+", value):
        raise ValueError(error)
    root = Path(uploads_dir).expanduser().resolve()
    try:
        path = (root / value).resolve()
        path.relative_to(root)
        if not path.is_file() or not path.name.lower().endswith(suffixes):
            raise ValueError(error)
        os.utime(path.parent)
    except (OSError, RuntimeError, ValueError):
        raise ValueError(error) from None
    return path


def _inherit_mail_settings(endpoint, mail_endpoint=None, inherit_credentials=True, accounts=None):
    account = (accounts or {}).get(int(endpoint.account_id)) if endpoint.account_id else None
    admin_mode = (account or {}).get("config", {}).get("admin_mode", "")
    if (
        mail_endpoint
        and endpoint.type in ("carddav", "caldav", "jmap", "graph", "ews", "managesieve")
        and endpoint.account_id
        and endpoint.account_id == mail_endpoint.account_id
        and not endpoint.act_as
        and admin_mode in ADMIN_MODES - {""}
    ):
        endpoint.act_as = mail_endpoint.act_as
    if (
        inherit_credentials
        and endpoint.type in ("carddav", "caldav", "jmap")
        and (not endpoint.username or not endpoint.password)
    ):
        endpoint.username = endpoint.username or (mail_endpoint.username.strip() if mail_endpoint else "")
        endpoint.password = endpoint.password or (mail_endpoint.password if mail_endpoint else "")
    if endpoint.account_id:
        endpoint.username = endpoint.password = endpoint.token = ""
    if endpoint.type == "jmap" and mail_endpoint and mail_endpoint.type == "jmap":
        endpoint.url = endpoint.url or mail_endpoint.url
        if inherit_credentials and not endpoint.password:
            endpoint.token = endpoint.token or mail_endpoint.token
    return endpoint


def _endpoint_from_form(
    form,
    kind,
    side,
    uploads_dir,
    mail_endpoint=None,
    upload_dirs=None,
    inherit_mail_credentials=True,
    import_dir=None,
    previous_endpoint=None,
    max_upload_bytes=None,
    accounts=None,
):
    prefix = f"{kind}_{side}_"
    endpoint_type = str(form.get(prefix + "type") or "").strip()
    if endpoint_type in ("", "none"):
        return None
    files = []
    staged_values = form.getlist(prefix + "staged_files")
    staged_files = []
    if staged_values:
        allowed_endpoint = (kind == "mail" and side == "source" and endpoint_type == "mbox") or (
            kind in ("contacts", "calendars") and side == "source" and endpoint_type == "file"
        )
        if not allowed_endpoint:
            raise ValueError("Files are not allowed for this endpoint.")
        suffixes = MBOX_FILE_SUFFIXES if kind == "mail" else (".vcf", ".ics", ".zip")
        staged_files = [_staged_upload_path(uploads_dir, str(value), suffixes) for value in staged_values]
    previous_files = (
        list(previous_endpoint.files or [])
        if kind == "mail" and side == "source" and endpoint_type == "mbox" and previous_endpoint
        else []
    )
    previous_dav_files = (
        list(previous_endpoint.files or [])
        if kind in ("contacts", "calendars")
        and side == "source"
        and endpoint_type == "file"
        and previous_endpoint
        and previous_endpoint.type == "file"
        else []
    )
    for value in form.getlist(prefix + "kept_files"):
        value = str(value)
        if value in previous_files and value not in files:
            files.append(value)
    upload = form.getlist(prefix + "files")
    for item in upload:
        if not isinstance(item, StarletteUploadFile) or not item.filename:
            continue
        allowed_suffixes = MBOX_FILE_SUFFIXES if kind == "mail" else (".vcf", ".ics", ".zip")
        filename = Path(str(item.filename).replace("\\", "/")).name
        if not filename.lower().endswith(allowed_suffixes):
            continue
        directory = uploads_dir / str(uuid.uuid4())
        directory.mkdir(parents=True, exist_ok=True)
        if upload_dirs is not None:
            upload_dirs.add(directory)
        path = directory / (filename or "upload")
        _save_upload(item.file, path, filename, max_upload_bytes)
        files.append(str(path))
    files.extend(str(path) for path in staged_files)
    if kind == "mail" and side == "source" and endpoint_type == "mbox" and import_dir is not None:
        import_root = Path(import_dir).expanduser().resolve()
        for value in form.getlist(prefix + "import_files"):
            try:
                path = Path(str(value)).expanduser().resolve()
                path.relative_to(import_root)
                if path.is_file() and path.name.lower().endswith(MBOX_FILE_SUFFIXES):
                    filename = str(path)
                    if filename not in files:
                        files.append(filename)
            except (OSError, RuntimeError, ValueError):
                continue
    if previous_files and not files:
        files.extend(previous_files)
    if previous_dav_files and not files:
        files.extend(previous_dav_files)
    if kind in ("contacts", "calendars") and endpoint_type == "file":
        check_takeout_files(files, kind)
    username = str(form.get(prefix + "username") or "").strip()
    password = str(form.get(prefix + "password") or "")
    token = str(form.get(prefix + "token") or "")
    url = str(form.get(prefix + "url") or "").strip()
    account_id = form.get(prefix + "account_id")
    account_id = int(account_id) if account_id and str(account_id).isdigit() else None
    files = list(dict.fromkeys(files))
    security_value = form.get(prefix + "security")
    settings_api = kind == "settings" and endpoint_type in ("gmail_api", *OUTLOOK_SETTINGS_TYPES)
    if kind == "settings":
        security = str(security_value or ("starttls" if endpoint_type == "managesieve" else "ssl"))
    else:
        security = str(security_value or "ssl")
    endpoint = Endpoint(
        type=endpoint_type,
        account_id=account_id,
        host="" if settings_api else str(form.get(prefix + "host") or "").strip(),
        port=0 if settings_api else int(form.get(prefix + "port") or 0),
        security=security,
        username="" if settings_api else username,
        password="" if settings_api else password,
        token="" if settings_api else token,
        url="" if settings_api else url,
        insecure_tls=False if settings_api else bool(form.get(prefix + "insecure_tls")),
        files=files,
        act_as=str(form.get(prefix + "act_as") or "").strip(),
        ews_auth=str(form.get(prefix + "ews_auth") or "ntlm").strip().lower(),
    )
    return _inherit_mail_settings(endpoint, mail_endpoint, inherit_mail_credentials, accounts)


async def _build_config(
    request, settings, upload_dirs=None, inherit_mail_credentials=True, previous_config=None, accounts=None
):
    form = await request.form()
    upload_dir = settings.uploads_dir
    upload_dirs = upload_dirs if upload_dirs is not None else set()
    endpoints = {kind: {"source": None, "dest": None} for kind in KINDS}
    for kind in endpoints:
        for side in ("source", "dest"):
            mail_endpoint = endpoints["mail"][side] if kind != "mail" else None
            previous_pair = previous_config.endpoints.get(kind, {}) if previous_config else {}
            endpoints[kind][side] = _endpoint_from_form(
                form,
                kind,
                side,
                upload_dir,
                mail_endpoint,
                upload_dirs,
                inherit_mail_credentials=inherit_mail_credentials,
                import_dir=settings.import_dir,
                previous_endpoint=previous_pair.get(side),
                max_upload_bytes=settings.max_upload_bytes,
                accounts=accounts,
            )
    sync_interval_minutes = int(form.get("sync_interval_minutes") or 0)
    mail_source = endpoints["mail"]["source"]
    other_sources = [endpoints[kind]["source"] for kind in ("contacts", "calendars")]
    if (
        mail_source
        and mail_source.type == "mbox"
        and all(source is None or source.type == "file" for source in other_sources)
    ):
        sync_interval_minutes = 0
    settings_options = {
        field: (
            bool(form.get(field))
            if form.get("settings_options_present")
            else getattr(previous_config.options, field)
            if previous_config
            else True
        )
        for field in ("settings_filters", "settings_vacation", "settings_signatures")
    }
    options = Options(
        workers=int(form.get("workers") or 4),
        dedup_scope=str(form.get("dedup_scope") or "folder"),
        include_spam=bool(form.get("include_spam")),
        include_trash=bool(form.get("include_trash")),
        proton_bridge_layout=bool(form.get("proton_bridge_layout"))
        and str(form.get("mail_source_type") or "").strip().lower() == "imap",
        skip_deleted=bool(form.get("skip_deleted")),
        gmail_important_as_folder=bool(form.get("gmail_important_as_folder")),
        archive_target=str(form.get("archive_target") or ""),
        folder_map=parse_folder_map(str(form.get("folder_map") or "")),
        exclude_folders=[
            line.strip() for line in str(form.get("exclude_folders") or "").splitlines() if line.strip()
        ],
        address_book_map=parse_folder_map(str(form.get("address_book_map") or "")),
        exclude_address_books=[
            line.strip() for line in str(form.get("exclude_address_books") or "").splitlines() if line.strip()
        ],
        calendar_map=parse_folder_map(str(form.get("calendar_map") or "")),
        exclude_calendars=[
            line.strip() for line in str(form.get("exclude_calendars") or "").splitlines() if line.strip()
        ],
        since=str(form.get("since") or "").strip(),
        dry_run=bool(form.get("dry_run")),
        verify=bool(form.get("verify")),
        sync_flags_labels=bool(form.get("sync_flags_labels")),
        remove_stale_labels=bool(form.get("remove_stale_labels")),
        update_changed_items=bool(form.get("update_changed_items")),
        sync_interval_minutes=sync_interval_minutes,
        full_check_hours=int(form.get("full_check_hours") or 24),
        notify=bool(form.get("notify")),
        graph_contact_photos=(
            bool(form.get("graph_contact_photos"))
            if form.get("graph_contact_photos_present")
            else previous_config.options.graph_contact_photos
            if previous_config
            else True
        ),
        graph_event_attachments=(
            bool(form.get("graph_event_attachments"))
            if form.get("graph_event_attachments_present")
            else previous_config.options.graph_event_attachments
            if previous_config
            else True
        ),
        two_way=bool(form.get("two_way")),
        **settings_options,
        max_deletions=int(form.get("max_deletions") or 50),
        max_deletion_percent=int(form.get("max_deletion_percent") or 10),
        bulk_batch=previous_config.options.bulk_batch if previous_config else "",
    )
    config = JobConfig(
        name=str(form.get("name") or ""),
        endpoints=endpoints,
        options=options,
    )
    values = _safe_form_values(form)
    return config, values, upload_dirs


def create_app(settings: Settings | None = None, store=None, manager=None):
    settings = settings or load_settings()
    store = store or Store(settings.db_path)
    secretbox = getattr(manager, "secretbox", None) or SecretBox.from_settings(
        settings.secret_key, settings.data_dir
    )
    manager = manager or JobManager(store, secretbox, settings)
    token_manager = getattr(manager, "token_manager", None) or TokenManager(store, secretbox)
    oauth = OAuthService(store, secretbox)

    @asynccontextmanager
    async def lifespan(_app):
        manager.start()
        yield
        manager.stop()

    app = FastAPI(
        title="Email Sync",
        lifespan=lifespan,
        dependencies=[Depends(require_auth)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.auth = WebAuth(settings.admin_password, settings.data_dir)
    app.state.settings = settings
    app.state.store = store
    app.state.manager = manager
    app.state.secretbox = secretbox
    app.state.oauth = oauth
    app.state.pending_edits = {}
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")

    def _remove_upload_dirs(upload_dirs):
        for directory in upload_dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def _purge_pending_edits():
        now = time.time()
        for token, pending in list(app.state.pending_edits.items()):
            if now - pending.created >= PENDING_EDIT_TTL_SECONDS:
                app.state.pending_edits.pop(token, None)
                _remove_upload_dirs(pending.upload_dirs)

    def _render_jobs(request):
        jobs = [_format_job(job) for job in store.list_jobs()]
        for job in jobs:
            job["tasks"] = _progress(store.get_tasks(job["id"]))
        return templates.TemplateResponse(request=request, name="dashboard.html", context={"jobs": jobs})

    def _render_login(request, next_path="/", error="", status_code=200):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"next": safe_next(next_path), "error": error},
            status_code=status_code,
        )

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str = "/"):
        if app.state.auth.valid_session(request.cookies.get(SESSION_COOKIE)):
            return RedirectResponse(safe_next(next), status_code=303)
        return _render_login(request, next)

    @app.post("/login", response_class=HTMLResponse)
    async def login(request: Request):
        form = await request.form()
        next_path = safe_next(form.get("next"))
        client = request.client.host if request.client else ""
        auth = app.state.auth
        if auth.login_blocked(client):
            return _render_login(
                request, next_path, "Too many failed sign-in attempts; wait a few minutes.", 429
            )
        if not auth.check_password(str(form.get("password") or "")):
            auth.record_failure(client)
            return _render_login(request, next_path, "Incorrect password.", 401)
        auth.clear_failures(client)
        response = RedirectResponse(next_path, status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            auth.issue_session(),
            max_age=SESSION_MAX_AGE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
        return response

    @app.post("/logout")
    async def logout():
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE)
        return response

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        return _render_jobs(request)

    @app.get("/jobs/fragment", response_class=HTMLResponse)
    async def jobs_fragment(request: Request):
        jobs = [_format_job(job) for job in store.list_jobs()]
        for job in jobs:
            job["tasks"] = _progress(store.get_tasks(job["id"]))
        return templates.TemplateResponse(request=request, name="job_cards.html", context={"jobs": jobs})

    @app.get("/jobs/new", response_class=HTMLResponse)
    async def new_job(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="new_job.html",
            context={
                "errors": [],
                "values": {},
                "accounts": store.list_accounts(),
                "editing": False,
                "form_action": "/jobs",
            },
        )

    @app.get("/jobs/bulk", response_class=HTMLResponse)
    async def bulk_job_form(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="new_job.html",
            context={
                "errors": [],
                "values": {},
                "accounts": store.list_accounts(),
                "editing": False,
                "bulk": True,
                "form_action": "/jobs/bulk",
            },
        )

    @app.post("/jobs/bulk", response_class=HTMLResponse)
    async def create_bulk_jobs(request: Request):
        upload_dirs = set()
        values = {}
        errors = []

        def add_error(message):
            if message not in errors:
                errors.append(message)

        try:
            form = await request.form()
            values = _safe_form_values(form)
            accounts = {int(account["id"]): account for account in store.list_accounts()}
            base_config, values, _ = await _build_config(request, settings, upload_dirs, accounts=accounts)
            base_config.name = str(values.get("name") or "").strip() or "Bulk migration"
            base_config.options.dry_run = True
            for error in base_config.validate():
                add_error(error)

            for kind, pair in base_config.endpoints.items():
                for side, endpoint in pair.items():
                    if endpoint is None:
                        continue
                    if side == "source" and endpoint.type in ("file", "mbox"):
                        add_error(f"Bulk create: {kind} source cannot use file/mbox endpoints.")
                    account = accounts.get(int(endpoint.account_id)) if endpoint.account_id else None
                    account_config = (account or {}).get("config", {})
                    if kind == "settings" and endpoint.type == "graph_settings":
                        if account_config.get("type") != "microsoft_app":
                            add_error(
                                "Bulk create: Microsoft 365 settings need an app-only account "
                                "(each row is a different mailbox)."
                            )
                    elif not supports_act_as(account_config, endpoint.type):
                        add_error(
                            f"Bulk create: {kind} {side} must use a saved account with admin access "
                            "or a Microsoft 365 account (shared mailboxes)."
                        )

            users, parse_errors = _parse_bulk_users(values.get("users", ""))
            for error in parse_errors:
                add_error(error)

            existing_jobs = [
                (job, _endpoint_identities(JobConfig.from_dict(job["config"]))) for job in store.list_jobs()
            ]
            configs = []
            preview = []
            for line_number, source, destination in users:
                config = deepcopy(base_config)
                prefix = str(values.get("name") or "").strip()
                config.name = f"{prefix}: {source} → {destination}" if prefix else f"{source} → {destination}"
                config.options.dry_run = True
                for _kind, pair in config.endpoints.items():
                    for side, endpoint in pair.items():
                        if endpoint is None:
                            continue
                        account = accounts.get(int(endpoint.account_id)) if endpoint.account_id else None
                        account_config = (account or {}).get("config", {})
                        endpoint.act_as = source if side == "source" else destination
                        mode = account_config.get("admin_mode", "")
                        if supports_act_as(account_config, endpoint.type):
                            separator = str(account_config.get("master_separator") or "*").strip() or "*"
                            if error := act_as_error(endpoint.act_as, mode, separator):
                                add_error(f"line {line_number}: invalid act_as: {error}")

                for error in manager._validate(config):
                    add_error(f"line {line_number}: {error}")
                if duplicate := _duplicate_job(config, existing_jobs):
                    add_error(f"line {line_number}: already has a migration: {duplicate['name']}")
                configs.append(config)
                preview.append({"name": config.name, "source": source, "dest": destination})

            _remove_upload_dirs(upload_dirs)
            if errors:
                return templates.TemplateResponse(
                    request=request,
                    name="new_job.html",
                    context={
                        "errors": errors,
                        "values": values,
                        "accounts": store.list_accounts(),
                        "editing": False,
                        "bulk": True,
                        "form_action": "/jobs/bulk",
                    },
                    status_code=422,
                )
            if str(values.get("confirm") or "") != "1":
                return templates.TemplateResponse(
                    request=request,
                    name="new_job.html",
                    context={
                        "errors": [],
                        "values": values,
                        "accounts": store.list_accounts(),
                        "editing": False,
                        "bulk": True,
                        "form_action": "/jobs/bulk",
                        "preview": preview,
                    },
                )

            batch = uuid.uuid4().hex
            for config in configs:
                config.options.bulk_batch = batch
            created = []
            try:
                with manager._lock:
                    try:
                        for config in configs:
                            created.append(manager.create_job(config))
                    except Exception:
                        for job_id in created:
                            try:
                                store.delete_job(job_id)
                            except Exception:
                                pass
                        raise
            except Exception as exc:
                return templates.TemplateResponse(
                    request=request,
                    name="new_job.html",
                    context={
                        "errors": [str(exc)],
                        "values": values,
                        "accounts": store.list_accounts(),
                        "editing": False,
                        "bulk": True,
                        "form_action": "/jobs/bulk",
                    },
                    status_code=422,
                )
            return RedirectResponse(f"/jobs/bulk/{batch}", status_code=303)
        except (ValueError, OSError) as exc:
            _remove_upload_dirs(upload_dirs)
            return templates.TemplateResponse(
                request=request,
                name="new_job.html",
                context={
                    "errors": [str(exc)],
                    "values": values,
                    "accounts": store.list_accounts(),
                    "editing": False,
                    "bulk": True,
                    "form_action": "/jobs/bulk",
                },
                status_code=422,
            )

    def _bulk_batch_jobs(batch):
        jobs = []
        for job in store.list_jobs():
            options = job["config"].get("options") or {}
            if options.get("bulk_batch") == batch:
                jobs.append(
                    {
                        "id": job["id"],
                        "name": job["name"],
                        "status": job["status"],
                        "dry_run": bool(options.get("dry_run")),
                    }
                )
        return sorted(jobs, key=lambda job: job["id"])

    def _bulk_batch_page(request, batch, started=None, skipped=None):
        jobs = _bulk_batch_jobs(batch)
        if not jobs:
            return HTMLResponse("Bulk migration batch not found", status_code=404)
        return templates.TemplateResponse(
            request=request,
            name="bulk_batch.html",
            context={
                "batch": batch,
                "jobs": jobs,
                "started": started,
                "skipped": skipped,
            },
        )

    @app.get("/jobs/bulk/{batch}", response_class=HTMLResponse)
    async def bulk_batch_page(request: Request, batch: str):
        return _bulk_batch_page(request, batch)

    @app.post("/jobs/bulk/{batch}/run-real", response_class=HTMLResponse)
    async def run_bulk_batch_for_real(request: Request, batch: str):
        jobs = _bulk_batch_jobs(batch)
        if not jobs:
            return HTMLResponse("Bulk migration batch not found", status_code=404)
        started = 0
        skipped = 0
        for job in jobs:
            stored = store.get_job(job["id"])
            if stored is None:
                skipped += 1
                continue
            config_options = stored["config"].get("options") or {}
            if (
                not config_options.get("dry_run")
                or stored["status"] != "completed"
                or stored.get("last_error")
            ):
                skipped += 1
                continue
            try:
                if manager.run_for_real(job["id"]):
                    started += 1
                else:
                    skipped += 1
            except (KeyError, ValueError):
                skipped += 1
        return _bulk_batch_page(request, batch, started, skipped)

    @app.post("/jobs", response_class=HTMLResponse)
    async def create_job(request: Request):
        upload_dirs = set()
        values = {}
        try:
            form = await request.form()
            draft = str(form.get("draft") or "") == "1"
            values = _safe_form_values(form)
            accounts = {int(account["id"]): account for account in store.list_accounts()}
            config, values, _upload_dirs = await _build_config(
                request, settings, upload_dirs, accounts=accounts
            )
            if not draft and (errors := config.validate()):
                for directory in upload_dirs:
                    shutil.rmtree(directory, ignore_errors=True)
                return templates.TemplateResponse(
                    request=request,
                    name="new_job.html",
                    context={"errors": errors, "values": values, "accounts": store.list_accounts()},
                    status_code=422,
                )
            job_id = manager.create_job(config, draft=True) if draft else manager.create_job(config)
        except (ValueError, OSError) as exc:
            for directory in upload_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            return templates.TemplateResponse(
                request=request,
                name="new_job.html",
                context={
                    "errors": [str(exc)],
                    "values": values,
                    "accounts": store.list_accounts(),
                    "editing": False,
                    "form_action": "/jobs",
                },
                status_code=422,
            )
        destination = f"/jobs/{job_id}/edit?saved=1" if draft else f"/jobs/{job_id}"
        return RedirectResponse(destination, status_code=303)

    @app.get("/jobs/{job_id}/edit", response_class=HTMLResponse)
    async def edit_job_form(request: Request, job_id: int):
        _purge_pending_edits()
        for token, pending in list(app.state.pending_edits.items()):
            if pending.job_id == job_id:
                app.state.pending_edits.pop(token, None)
                _remove_upload_dirs(pending.upload_dirs)
        job = store.get_job(job_id)
        if not job:
            return HTMLResponse("Job not found", status_code=404)
        formatted = _format_job(job)
        if not formatted["editable"]:
            return RedirectResponse(f"/jobs/{job_id}", status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="new_job.html",
            context={
                "errors": [],
                "values": _config_to_values(job["config"], settings.import_dir),
                "accounts": store.list_accounts(),
                "editing": True,
                "form_action": f"/jobs/{job_id}/edit",
                "job_id": job_id,
                "draft": job["status"] == "not_started",
                "saved": request.query_params.get("saved") == "1",
            },
        )

    @app.post("/jobs/{job_id}/edit", response_class=HTMLResponse)
    async def edit_job_form_post(request: Request, job_id: int):
        _purge_pending_edits()
        upload_dirs = set()
        values = {}
        form = await request.form()
        values = _safe_form_values(form)
        saved_job = store.get_job(job_id)
        if not saved_job:
            return HTMLResponse("Job not found", status_code=404)
        previous_config = manager._load_config(saved_job, resolve=False)
        context = {
            "accounts": store.list_accounts(),
            "editing": True,
            "form_action": f"/jobs/{job_id}/edit",
            "job_id": job_id,
            "draft": saved_job["status"] == "not_started",
        }
        try:
            accounts = {int(account["id"]): account for account in store.list_accounts()}
            config, values, _upload_dirs = await _build_config(
                request,
                settings,
                upload_dirs,
                inherit_mail_credentials=False,
                previous_config=previous_config,
                accounts=accounts,
            )
            form = await request.form()
            then_run = bool(form.get("then_run"))
            manager.edit_job(job_id, config)
        except ResetConfirmationRequired as exc:
            _purge_pending_edits()
            token = secrets.token_urlsafe(16)
            app.state.pending_edits[token] = PendingEdit(
                job_id, config, set(upload_dirs), then_run, time.time()
            )
            return templates.TemplateResponse(
                request=request,
                name="confirm_edit.html",
                context={
                    "job_id": job_id,
                    "token": token,
                    "kinds": exc.kinds,
                },
            )
        except KeyError:
            _remove_upload_dirs(upload_dirs)
            return HTMLResponse("Job not found", status_code=404)
        except (ValueError, OSError) as exc:
            _remove_upload_dirs(upload_dirs)
            return templates.TemplateResponse(
                request=request,
                name="new_job.html",
                context={
                    **context,
                    "errors": [str(exc)],
                    "values": values,
                },
                status_code=422,
            )
        except Exception:
            _remove_upload_dirs(upload_dirs)
            raise
        if then_run:
            try:
                manager.resume(job_id)
            except ValueError as exc:
                saved_job = store.get_job(job_id)
                return templates.TemplateResponse(
                    request=request,
                    name="new_job.html",
                    context={
                        **context,
                        "errors": [str(exc)],
                        "values": _config_to_values(saved_job["config"], settings.import_dir),
                        "draft": saved_job["status"] == "not_started",
                    },
                    status_code=422,
                )
        if saved_job["status"] == "not_started" and not then_run:
            return RedirectResponse(f"/jobs/{job_id}/edit?saved=1", status_code=303)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/edit/confirm", response_class=HTMLResponse)
    async def confirm_edit(request: Request, job_id: int):
        _purge_pending_edits()
        form = await request.form()
        token = str(form.get("token") or "")
        pending = app.state.pending_edits.pop(token, None)
        if pending is None:
            return RedirectResponse(f"/jobs/{job_id}/edit", status_code=303)
        if pending.job_id != job_id:
            _remove_upload_dirs(pending.upload_dirs)
            return RedirectResponse(f"/jobs/{job_id}/edit", status_code=303)
        try:
            manager.edit_job(job_id, pending.config, confirm_reset=True)
        except KeyError:
            _remove_upload_dirs(pending.upload_dirs)
            return HTMLResponse("Job not found", status_code=404)
        except (ValueError, OSError) as exc:
            _remove_upload_dirs(pending.upload_dirs)
            job = store.get_job(job_id)
            if not job:
                return HTMLResponse("Job not found", status_code=404)
            return templates.TemplateResponse(
                request=request,
                name="new_job.html",
                context={
                    "errors": [str(exc)],
                    "values": _config_to_values(pending.config.split()[0], settings.import_dir),
                    "accounts": store.list_accounts(),
                    "editing": True,
                    "form_action": f"/jobs/{job_id}/edit",
                    "job_id": job_id,
                },
                status_code=422,
            )
        except Exception:
            _remove_upload_dirs(pending.upload_dirs)
            raise
        if pending.then_run:
            try:
                manager.resume(job_id)
            except ValueError as exc:
                saved_job = store.get_job(job_id)
                if not saved_job:
                    return HTMLResponse("Job not found", status_code=404)
                return templates.TemplateResponse(
                    request=request,
                    name="new_job.html",
                    context={
                        "errors": [str(exc)],
                        "values": _config_to_values(saved_job["config"], settings.import_dir),
                        "accounts": store.list_accounts(),
                        "editing": True,
                        "form_action": f"/jobs/{job_id}/edit",
                        "job_id": job_id,
                        "draft": saved_job["status"] == "not_started",
                    },
                    status_code=422,
                )
        saved_job = store.get_job(job_id)
        if saved_job and saved_job["status"] == "not_started" and not pending.then_run:
            return RedirectResponse(f"/jobs/{job_id}/edit?saved=1", status_code=303)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    async def job_detail(request: Request, job_id: int):
        job = store.get_job(job_id)
        if not job:
            return HTMLResponse("Job not found", status_code=404)
        return templates.TemplateResponse(
            request=request,
            name="job_detail.html",
            context={
                "job": _format_job(job, store),
                "tasks": _progress(store.get_tasks(job_id)),
                "scopes": store.get_scopes(job_id),
                "events": store.get_events(job_id, 100),
                "failed": store.ledger_failed(job_id),
                "reauth_account_id": _reauth_account_id(job, store),
            },
        )

    @app.get("/jobs/{job_id}/fragment", response_class=HTMLResponse)
    async def job_fragment(request: Request, job_id: int):
        job = store.get_job(job_id)
        if not job:
            return HTMLResponse("Job not found", status_code=404)
        return templates.TemplateResponse(
            request=request,
            name="job_content.html",
            context={
                "job": _format_job(job, store),
                "tasks": _progress(store.get_tasks(job_id)),
                "scopes": store.get_scopes(job_id),
                "events": store.get_events(job_id, 100),
                "failed": store.ledger_failed(job_id),
                "reauth_account_id": _reauth_account_id(job, store),
            },
        )

    @app.post("/jobs/{job_id}/run-real")
    async def run_for_real(job_id: int):
        try:
            manager.run_for_real(job_id)
        except KeyError:
            return HTMLResponse("Job not found", status_code=404)
        except ValueError as exc:
            return HTMLResponse(str(exc), status_code=400)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.get("/jobs/{job_id}/deleted/{kind}")
    async def download_deleted(job_id: int, kind: str):
        if kind not in ("contacts", "calendars") or not store.get_job(job_id):
            return HTMLResponse("Not found", status_code=404)
        deleted = store.dav_deleted_list(job_id, kind)
        if not deleted:
            return HTMLResponse("No deleted items are available", status_code=404)
        archive = io.BytesIO()
        extension = ".vcf" if kind == "contacts" else ".ics"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            for item in deleted:
                safe_key = re.sub(r"[^A-Za-z0-9._-]", "_", item["key"])[:180] or "item"
                filename = f"{item['side']}-{safe_key}-{item['id']}{extension}"
                output.writestr(filename, item["data"])
        return Response(
            archive.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{kind}-deleted.zip"'},
        )

    @app.post("/jobs/{job_id}/deletions/apply")
    async def apply_deletions(job_id: int):
        job = store.get_job(job_id)
        if not job:
            return HTMLResponse("Job not found", status_code=404)
        pending = store.get_pending_deletions(job_id)
        if not pending:
            return HTMLResponse("No deletions are waiting for review", status_code=400)
        store.approve_pending_deletions(job_id)
        manager.resume(job_id)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/deletions/discard")
    async def discard_deletions(job_id: int):
        job = store.get_job(job_id)
        if not job:
            return HTMLResponse("Job not found", status_code=404)
        pending = store.get_pending_deletions(job_id)
        if not pending:
            return HTMLResponse("No deletions are waiting for review", status_code=400)
        kinds = {item["kind"] for item in pending}
        mail_pairs = store.pairs_get_all(job_id) if "mail" in kinds else {}
        dav_pairs = {
            kind: store.dav_pairs_get_all(job_id, kind) for kind in kinds if kind in ("contacts", "calendars")
        }
        mail_updates = []
        mail_remove = []
        dav_updates = {kind: [] for kind in dav_pairs}
        for item in pending:
            key = item.get("key")
            kind = item.get("kind", "mail")
            if not key:
                continue
            if kind == "mail":
                pair = mail_pairs.get(key)
                if not pair:
                    continue
                if item.get("side") == "destination":
                    mail_updates.append(
                        {
                            "key": key,
                            "state": "ignored",
                            "src_folders": [],
                            "src_flags": [],
                            "dst_folders": pair.get("dst_folders") or [],
                            "dst_flags": pair.get("dst_flags") or [],
                        }
                    )
                else:
                    mail_remove.append(key)
            elif kind in dav_pairs:
                pair = dav_pairs[kind].get(key)
                if pair:
                    dav_updates[kind].append(
                        {
                            "key": key,
                            "state": "ignored",
                            "src_hash": pair.get("src_hash"),
                            "dst_hash": pair.get("dst_hash"),
                        }
                    )
        if mail_updates:
            store.pairs_put_many(job_id, mail_updates)
        if mail_remove:
            store.pairs_delete(job_id, mail_remove)
        for kind, updates in dav_updates.items():
            if updates:
                store.dav_pairs_put_many(job_id, kind, updates)
        for kind in kinds:
            store.clear_deletions(job_id, kind)
        manager.resume(job_id)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/{action}")
    async def job_action(request: Request, job_id: int, action: str):
        try:
            if action == "pause":
                manager.pause(job_id)
            elif action in ("resume", "retry"):
                manager.resume(job_id)
            elif action == "cancel":
                manager.cancel(job_id)
            elif action == "clone":
                new_id = manager.clone(job_id)
                return RedirectResponse(f"/jobs/{new_id}", status_code=303)
            elif action == "forget":
                manager.forget_progress(job_id)
            elif action == "delete":
                manager.delete(job_id)
                return RedirectResponse("/", status_code=303)
            else:
                return HTMLResponse("Unknown action", status_code=404)
        except KeyError:
            return HTMLResponse("Job not found", status_code=404)
        except ValueError as exc:
            job = store.get_job(job_id)
            if action in ("resume", "retry") and job and job["status"] == "not_started":
                return templates.TemplateResponse(
                    request=request,
                    name="new_job.html",
                    context={
                        "errors": [str(exc)],
                        "values": _config_to_values(job["config"], settings.import_dir),
                        "accounts": store.list_accounts(),
                        "editing": True,
                        "form_action": f"/jobs/{job_id}/edit",
                        "job_id": job_id,
                        "draft": True,
                    },
                    status_code=422,
                )
            return HTMLResponse(str(exc), status_code=400)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    def _confine_request_files(endpoint, kind, side):
        if endpoint.type not in ("file", "mbox"):
            endpoint.files = []
            return
        if not endpoint.files:
            return
        if not isinstance(endpoint.files, list):
            raise ValueError("Files must be a list.")
        if endpoint.type == "file" and kind in ("contacts", "calendars") and side == "source":
            roots, suffixes = [settings.uploads_dir], (".vcf", ".ics", ".zip")
        elif endpoint.type == "mbox" and kind == "mail" and side == "source":
            roots, suffixes = [settings.uploads_dir, settings.import_dir], MBOX_FILE_SUFFIXES
        else:
            raise ValueError("Files are not allowed for this endpoint.")
        resolved_roots = [Path(root).expanduser().resolve() for root in roots]
        files = []
        for value in endpoint.files:
            path = Path(str(value)).expanduser().resolve()
            if not path.name.lower().endswith(suffixes) or not any(
                path.is_relative_to(root) for root in resolved_roots
            ):
                raise ValueError("Files must be uploaded or chosen from the import folder.")
            files.append(str(path))
        endpoint.files = files

    def _resolve_request_endpoint(body, endpoint_field, kind, side):
        raw_endpoint = body.get(endpoint_field)
        staged_values = raw_endpoint.get("staged_files", []) if isinstance(raw_endpoint, dict) else []
        if not isinstance(staged_values, list):
            raise ValueError("Staged files must be a list.")
        endpoint = Endpoint.from_dict(raw_endpoint)
        options = Options.from_dict(body.get("options"))
        if endpoint is None:
            return None, options
        accounts = load_accounts(store, secretbox)
        _confine_request_files(endpoint, kind, side)
        if staged_values:
            allowed_endpoint = (kind == "mail" and side == "source" and endpoint.type == "mbox") or (
                kind in ("contacts", "calendars") and side == "source" and endpoint.type == "file"
            )
            if not allowed_endpoint:
                raise ValueError("Files are not allowed for this endpoint.")
            suffixes = MBOX_FILE_SUFFIXES if kind == "mail" else (".vcf", ".ics", ".zip")
            endpoint.files.extend(
                str(_staged_upload_path(settings.uploads_dir, value, suffixes)) for value in staged_values
            )
        if kind == "settings" and endpoint.type == "gmail_api" and not endpoint.account_id:
            raise ValueError(
                "Gmail settings require a saved Google OAuth or Google Workspace service-account account."
            )
        if kind == "settings" and endpoint.type == "graph_settings" and not endpoint.account_id:
            raise ValueError("Microsoft 365 settings require a saved Microsoft account.")
        if kind == "settings" and endpoint.type == "ews_settings" and not endpoint.account_id:
            raise ValueError("Exchange settings require a saved EWS account.")
        endpoints = {configured_kind: {"source": None, "dest": None} for configured_kind in KINDS}
        if kind not in endpoints or side not in ("source", "dest"):
            raise ValueError("Invalid migration endpoint.")
        if body.get("job_id") is not None:
            job = store.get_job(int(body["job_id"]))
            if not job:
                raise LookupError("Job not found.")
            endpoints[kind][side] = endpoint
            test_config = JobConfig("", endpoints, options)
            merge_saved_settings(test_config, manager._load_config(job, resolve=False))
            endpoint = test_config.endpoints[kind][side]
        elif kind != "mail":
            mail_endpoints = body.get("mail_endpoints")
            mail_endpoint = (
                Endpoint.from_dict(mail_endpoints.get(side)) if isinstance(mail_endpoints, dict) else None
            )
            endpoint = _inherit_mail_settings(endpoint, mail_endpoint, accounts=accounts)
        return resolve_endpoint(
            endpoint,
            accounts,
            token_manager,
            write=(side == "dest"),
            kind=kind,
        ), options

    @app.post("/api/uploads")
    async def api_uploads(request: Request):
        form = await request.form()
        kind = str(form.get("kind") or "")
        side = str(form.get("side") or "")
        if side != "source" or kind not in ("contacts", "calendars", "mail"):
            return JSONResponse({"ok": False, "detail": "Invalid upload kind or side."}, status_code=400)
        suffixes = MBOX_FILE_SUFFIXES if kind == "mail" else (".vcf", ".ics", ".zip")
        uploads = form.getlist("files")
        if not uploads:
            return JSONResponse({"ok": False, "detail": "Choose a file first."}, status_code=400)
        directories = []
        staged = []
        try:
            for upload in uploads:
                if not isinstance(upload, StarletteUploadFile) or not upload.filename:
                    raise ValueError("Choose a file first.")
                filename = Path(str(upload.filename).replace("\\", "/")).name
                if not filename or not filename.lower().endswith(suffixes):
                    raise ValueError(f"Unsupported file type: {filename or 'upload'}.")
                directory = settings.uploads_dir / str(uuid.uuid4())
                directory.mkdir(parents=True, exist_ok=False)
                directories.append(directory)
                path = directory / filename
                await asyncio.to_thread(
                    _save_upload,
                    upload.file,
                    path,
                    filename,
                    settings.max_upload_bytes,
                )
                if kind in ("contacts", "calendars"):
                    await asyncio.to_thread(check_takeout_files, [str(path)], kind)
                staged.append(
                    {
                        "id": f"{directory.name}/{filename}",
                        "name": filename,
                        "size": path.stat().st_size,
                    }
                )
        except Exception as exc:
            for directory in directories:
                shutil.rmtree(directory, ignore_errors=True)
            detail = str(exc)
            status_code = 413 if "upload limit" in detail.lower() else 400
            return JSONResponse({"ok": False, "detail": detail}, status_code=status_code)
        return {"ok": True, "files": staged}

    @app.post("/api/test")
    async def test_endpoint(request: Request):
        body = await request.json()
        kind = body.get("kind", "mail")
        side = body.get("side", "source")
        try:
            endpoint, options = _resolve_request_endpoint(body, "endpoint", kind, side)
        except LookupError as exc:
            return JSONResponse({"ok": False, "detail": str(exc), "folders": []}, 404)
        except Exception as exc:
            return JSONResponse({"ok": False, "detail": str(exc), "folders": []}, 400)
        if endpoint is None:
            return JSONResponse({"ok": False, "detail": "Endpoint is not configured.", "folders": []}, 422)
        folders = []
        detail = "Connection successful."
        try:
            if kind == "settings" and endpoint.type == "managesieve":
                client = ManageSieveClient(endpoint)
                try:
                    client.connect()
                    scripts = client.scripts()
                    detail = f"Connection successful; found {len(scripts)} Sieve script(s)."
                finally:
                    client.close()
            elif kind == "settings" and endpoint.type == "jmap":
                client = JmapClient(endpoint)
                try:
                    client.connect(SIEVE)
                    if not client.has_capability(SIEVE):
                        raise ValueError(
                            "JMAP server does not advertise the Sieve capability required for account settings."
                        )
                finally:
                    client.close()
            elif kind == "settings" and endpoint.type == "gmail_api":
                client = GmailSettingsClient(endpoint)
                try:
                    client.connect()
                    filters = client.filters()
                    send_as = client.send_as()
                    detail = (
                        "Connection successful; found "
                        f"{len(filters)} Gmail filter(s) and {len(send_as)} sendAs address(es)."
                    )
                finally:
                    client.close()
            elif kind == "settings" and endpoint.type == "graph_settings":
                client = GraphSettingsClient(endpoint)
                try:
                    client.connect()
                    rules = client.rules()
                    detail = f"Connection successful; found {len(rules)} Microsoft 365 inbox rule(s)."
                finally:
                    client.close()
            elif kind == "settings" and endpoint.type == "ews_settings":
                client = EwsSettingsClient(endpoint)
                try:
                    client.connect()
                    rules = client.rules()
                    detail = f"Connection successful; found {len(rules)} Exchange inbox rule(s)."
                finally:
                    client.close()
            elif kind == "settings":
                raise ValueError(
                    "Account settings need a ManageSieve, JMAP, Gmail, Microsoft 365, or Exchange endpoint."
                )
            elif endpoint.type in ("imap", "gmail") and side == "source":
                source = make_source(endpoint, options)
                try:
                    source.connect()
                    scopes = source.scopes()
                    folders = [{"source": scope.name, "target": scope.target or "labels"} for scope in scopes]
                finally:
                    source.close()
            elif endpoint.type == "ews" and side == "source" and kind == "mail":
                source = make_source(endpoint, options)
                try:
                    source.connect()
                    folders = [
                        {"source": scope.name, "target": scope.target or scope.name}
                        for scope in source.scopes()
                    ]
                finally:
                    source.close()
            elif endpoint.type == "jmap" and side == "dest" and kind in ("contacts", "calendars"):
                dest = JmapDavDestination(endpoint, kind)
                try:
                    dest.connect()
                    folders = [
                        {"source": item["displayname"], "target": item["id"]} for item in dest.collections
                    ]
                finally:
                    dest.close()
            elif endpoint.type == "graph" and side == "dest" and kind in ("contacts", "calendars"):
                destination_class = (
                    GraphContactsDestination if kind == "contacts" else GraphCalendarsDestination
                )
                dest = destination_class(endpoint, kind)
                try:
                    dest.connect()
                    folders = [
                        {"source": item["displayname"], "target": item["href"]} for item in dest.collections
                    ]
                finally:
                    dest.close()
            elif endpoint.type == "ews" and side == "dest" and kind in ("contacts", "calendars"):
                destination_class = EwsContactsDestination if kind == "contacts" else EwsCalendarsDestination
                dest = destination_class(endpoint, kind)
                try:
                    dest.connect()
                    folders = [
                        {"source": item["displayname"], "target": item["href"]} for item in dest.collections
                    ]
                finally:
                    dest.close()
            elif endpoint.type == "ews" and side == "dest" and kind == "mail":
                dest = make_dest(endpoint, options)
                try:
                    dest.connect()
                    folders = [
                        {"source": folder.name, "target": folder.role or folder.name}
                        for folder in dest.folders.values()
                    ]
                finally:
                    dest.close()
            elif endpoint.type in ("imap", "jmap"):
                dest = make_dest(endpoint, options)
                try:
                    dest.connect()
                    if kind == "mail" and (side == "source" or endpoint.type == "imap"):
                        folders = [
                            {"source": folder.name, "target": folder.role or folder.name}
                            for folder in dest.folders.values()
                        ]
                finally:
                    dest.close()
            elif endpoint.type in ("carddav", "caldav"):
                client = DavClient(endpoint, endpoint.type)
                try:
                    _home, collections = client.discover()
                    folders = [
                        {"source": item["displayname"], "target": item["href"]} for item in collections
                    ]
                finally:
                    client.close()
            elif endpoint.type == "graph" and side == "source":
                source = GraphSource(endpoint, kind)
                try:
                    source.connect()
                    folders = [{"source": scope.name, "target": scope.name} for scope in source.scopes()]
                finally:
                    source.close()
            elif endpoint.type == "ews" and side == "source" and kind in ("contacts", "calendars"):
                source = EwsDavSource(endpoint, kind)
                try:
                    source.connect()
                    folders = [{"source": scope.name, "target": scope.name} for scope in source.scopes()]
                finally:
                    source.close()
            elif endpoint.type == "file":
                source = DavSource(endpoint, kind)
                scopes = source.scopes()
                folders = [{"source": scope.name, "target": scope.name} for scope in scopes]
            else:
                raise ValueError(f"Unsupported endpoint type {endpoint.type!r}")
            return {"ok": True, "detail": detail, "folders": folders}
        except Exception as exc:
            return {"ok": False, "detail": str(exc), "folders": []}

    @app.get("/api/import-files")
    async def api_import_files():
        import_root = settings.import_dir.expanduser().resolve()
        if not import_root.is_dir():
            return {"ok": False, "detail": "No import folder is mounted at /import."}
        files = []
        try:
            for path in import_root.rglob("*"):
                try:
                    resolved = path.resolve()
                    name = resolved.relative_to(import_root).as_posix()
                    if resolved.is_file() and resolved.name.lower().endswith(MBOX_FILE_SUFFIXES):
                        files.append({"path": str(resolved), "name": name, "size": resolved.stat().st_size})
                except (OSError, RuntimeError, ValueError):
                    continue
        except OSError:
            return {"ok": False, "detail": "No import folder is mounted at /import."}
        files.sort(key=lambda item: item["name"].casefold())
        return {"ok": True, "files": files}

    @app.post("/api/folders")
    async def api_folders(request: Request):
        body = await request.json()
        raw_source = body.get("source")
        gmail = bool(isinstance(raw_source, dict) and raw_source.get("type") in ("gmail", "mbox"))
        empty_response = {
            "ok": False,
            "detail": "",
            "gmail": gmail,
            "rows": [],
            "dest_folders": [],
            "dest_detail": "",
        }
        try:
            source_endpoint, options = _resolve_request_endpoint(body, "source", "mail", "source")
            if source_endpoint is None:
                return {**empty_response, "detail": "Source endpoint is not configured."}
            if source_endpoint.type == "mbox":
                gmail = True
                if not source_endpoint.files:
                    return {
                        **empty_response,
                        "gmail": True,
                        "detail": "Choose a file first.",
                    }

                def discover_mbox_labels():
                    source = make_source(source_endpoint, options, work_dir=settings.data_dir / "takeout")
                    try:
                        return source.labels()
                    finally:
                        source.close()

                labels = await asyncio.to_thread(discover_mbox_labels)
                if labels is None:
                    return {
                        **empty_response,
                        "gmail": True,
                        "detail": (
                            "Labels are listed after the file has been read once. "
                            "Start a dry run, then load labels again."
                        ),
                    }
                rows = mbox_label_rows(labels, options)
            elif source_endpoint.type in ("imap", "gmail", "ews"):
                gmail = source_endpoint.type == "gmail"

                def discover_source_folders():
                    source = make_source(source_endpoint, options)
                    try:
                        source.connect()
                        return folder_rows(source.folders(), options, gmail=gmail)
                    finally:
                        source.close()

                rows = await asyncio.to_thread(discover_source_folders)
            else:
                return {
                    **empty_response,
                    "detail": "Source must be IMAP, Gmail, EWS, or Takeout mbox.",
                }
        except Exception as exc:
            return {**empty_response, "detail": str(exc), "gmail": gmail}

        dest_folders = []
        dest_detail = ""
        if body.get("dest"):
            try:
                dest_endpoint, _dest_options = _resolve_request_endpoint(body, "dest", "mail", "dest")
                if dest_endpoint is None:
                    dest_detail = "Destination endpoint is not configured."
                elif dest_endpoint.type not in ("imap", "jmap", "ews"):
                    dest_detail = "Destination must be IMAP, JMAP or EWS."
                else:

                    def discover_destination_folders():
                        dest = make_dest(dest_endpoint, options)
                        try:
                            dest.connect()
                            if dest_endpoint.type == "jmap":
                                return sorted(set(dest.id_to_path.values()), key=str.casefold)
                            return sorted(
                                (folder.name for folder in dest.folders.values() if folder.selectable),
                                key=str.casefold,
                            )
                        finally:
                            dest.close()

                    dest_folders = await asyncio.to_thread(discover_destination_folders)
            except Exception as exc:
                dest_detail = str(exc)

        return {
            "ok": True,
            "detail": "Source folders loaded.",
            "gmail": gmail,
            "rows": rows,
            "dest_folders": dest_folders,
            "dest_detail": dest_detail,
        }

    @app.post("/api/collections")
    async def api_collections(request: Request):
        body = await request.json()
        kind = body.get("kind")
        empty_response = {
            "ok": False,
            "detail": "",
            "rows": [],
            "dest_collections": [],
            "dest_detail": "",
        }
        if kind not in ("contacts", "calendars"):
            return {**empty_response, "detail": "Kind must be contacts or calendars."}

        try:
            source_endpoint, options = _resolve_request_endpoint(body, "source", kind, "source")
            if source_endpoint is None:
                return {**empty_response, "detail": "Source endpoint is not configured."}
            expected_source_type = "carddav" if kind == "contacts" else "caldav"
            if source_endpoint.type == "file":
                if not source_endpoint.files:
                    return {
                        **empty_response,
                        "detail": "Choose a file first.",
                    }

                def discover_source_collections():
                    source = DavSource(source_endpoint, kind)
                    return [scope.name for scope in source.scopes()]

            elif source_endpoint.type == expected_source_type:

                def discover_source_collections():
                    client = DavClient(source_endpoint, expected_source_type)
                    try:
                        _home, collections = client.discover()
                        return [item["displayname"] for item in collections]
                    finally:
                        client.close()

            elif source_endpoint.type == "graph":

                def discover_source_collections():
                    source = GraphSource(source_endpoint, kind)
                    try:
                        source.connect()
                        return [scope.name for scope in source.scopes()]
                    finally:
                        source.close()

            elif source_endpoint.type == "ews":

                def discover_source_collections():
                    source = EwsDavSource(source_endpoint, kind)
                    try:
                        source.connect()
                        return [scope.name for scope in source.scopes()]
                    finally:
                        source.close()

            else:
                return {
                    **empty_response,
                    "detail": (
                        "Source must be CARDDAV/CALDAV, Microsoft 365 / Outlook, Exchange Web Services or a file source."
                    ),
                }

            names = await asyncio.to_thread(discover_source_collections)
            rows = collection_rows(kind, names, options)
        except Exception as exc:
            return {**empty_response, "detail": str(exc)}

        dest_collections = []
        dest_detail = ""
        if body.get("dest"):
            try:
                dest_endpoint, _dest_options = _resolve_request_endpoint(body, "dest", kind, "dest")
                if dest_endpoint is None:
                    dest_detail = "Destination endpoint is not configured."
                elif dest_endpoint.type == "jmap":

                    def discover_jmap_collections():
                        dest = JmapDavDestination(dest_endpoint, kind)
                        try:
                            dest.connect()
                            return [item["displayname"] for item in dest.collections]
                        finally:
                            dest.close()

                    dest_collections = await asyncio.to_thread(discover_jmap_collections)
                elif dest_endpoint.type == "graph" and kind in ("contacts", "calendars"):

                    def discover_graph_collections():
                        destination_class = (
                            GraphContactsDestination if kind == "contacts" else GraphCalendarsDestination
                        )
                        dest = destination_class(dest_endpoint, kind)
                        try:
                            dest.connect()
                            return [item["displayname"] for item in dest.collections]
                        finally:
                            dest.close()

                    dest_collections = await asyncio.to_thread(discover_graph_collections)
                elif dest_endpoint.type == "ews" and kind in ("contacts", "calendars"):

                    def discover_ews_collections():
                        destination_class = (
                            EwsContactsDestination if kind == "contacts" else EwsCalendarsDestination
                        )
                        dest = destination_class(dest_endpoint, kind)
                        try:
                            dest.connect()
                            return [item["displayname"] for item in dest.collections]
                        finally:
                            dest.close()

                    dest_collections = await asyncio.to_thread(discover_ews_collections)
                elif dest_endpoint.type == expected_source_type:

                    def discover_dav_collections():
                        client = DavClient(dest_endpoint, expected_source_type)
                        try:
                            _home, collections = client.discover()
                            return [item["displayname"] for item in collections]
                        finally:
                            client.close()

                    dest_collections = await asyncio.to_thread(discover_dav_collections)
                else:
                    dest_detail = (
                        f"Destination must be {expected_source_type.upper()}, JMAP or "
                        "Microsoft 365 / Outlook or Exchange Web Services."
                    )
            except Exception as exc:
                dest_detail = str(exc)

        return {
            "ok": True,
            "detail": "Source collections loaded.",
            "rows": rows,
            "dest_collections": dest_collections,
            "dest_detail": dest_detail,
        }

    @app.get("/api/jobs")
    async def api_jobs():
        return [manager.api_job(job["id"]) for job in store.list_jobs()]

    @app.get("/api/jobs/{job_id}")
    async def api_job(job_id: int):
        data = manager.api_job(job_id)
        return data if data else JSONResponse({"detail": "Job not found"}, 404)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    def _render_notification_settings(request, result=None, error=None, errors=None, notices=None):
        notification_settings = load_notification_settings(store, secretbox)
        recent = store.list_notifications(20)
        for item in recent:
            item["created_at_display"] = _localtime(item["created_at"])
        return templates.TemplateResponse(
            request=request,
            name="notifications.html",
            context={
                "values": _notification_values(notification_settings),
                "env_fields": notification_settings.env_overrides,
                "locked_fields": _notification_locked_fields(notification_settings.env_overrides),
                "recent": recent,
                "result": result,
                "error": error,
                "errors": errors or [],
                "notices": notices or [],
            },
        )

    @app.get("/settings/notifications", response_class=HTMLResponse)
    async def notification_settings_page(request: Request):
        return _render_notification_settings(request)

    @app.post("/settings/notifications", response_class=HTMLResponse)
    async def notification_settings_post(request: Request):
        form = await request.form()
        env_fields = set(environment_overrides())
        errors = []
        notices = []
        try:
            notification_settings, notices = _notification_settings_from_form(
                form, store, secretbox, env_fields
            )
            if not 1 <= notification_settings.smtp_port <= 65535:
                errors.append("SMTP port must be between 1 and 65535.")
            if notification_settings.smtp_security not in ("starttls", "ssl", "none"):
                errors.append("Choose STARTTLS, SSL, or no SMTP encryption.")
            if notification_settings.webhook_format not in (
                "json",
                "ntfy",
                "discord",
                "slack",
                "homeassistant",
            ):
                errors.append("Choose a supported webhook format.")
            if notification_settings.on_success not in ("off", "milestones", "every"):
                errors.append("Choose a supported success notification mode.")
            if notification_settings.digest not in ("off", "daily", "weekly"):
                errors.append("Choose a supported digest schedule.")
            try:
                datetime.strptime(notification_settings.digest_time, "%H:%M")
            except ValueError:
                errors.append("Digest time must use 24-hour HH:MM format.")
            if not 0 <= notification_settings.digest_weekday <= 6:
                errors.append("Digest weekday must be between Monday and Sunday.")
        except (TypeError, ValueError) as exc:
            errors.append(str(exc))

        if errors:
            return _render_notification_settings(request, errors=errors)
        save_notification_settings(store, secretbox, notification_settings)

        result = "Notification settings saved."
        error = None
        action = str(form.get("action") or "save")
        if action in ("test_email", "test_webhook"):
            channel = "email" if action == "test_email" else "webhook"
            try:
                result = await asyncio.to_thread(manager.notifier.send_test, channel)
            except Exception as exc:
                result = None
                error = str(exc)
        return _render_notification_settings(request, result=result, error=error, notices=notices)

    def _account_page_data(account_id):
        account = store.get_account(account_id)
        if not account:
            return None
        secrets = secretbox.decrypt(account.get("secrets_enc"))
        config = account["config"]
        return {
            "id": account["id"],
            "name": account["name"],
            "config": config,
            "has_password": bool(secrets.get("password")),
            "has_token": bool(secrets.get("token")),
            "has_client_secret": bool(secrets.get("client_secret")),
            "has_service_account_key": bool(secrets.get("service_account_key")),
            "has_app_client_secret": bool(secrets.get("app_client_secret")),
            "signed_in": bool(
                secrets.get("refresh_token")
                or (secrets.get("access_token") and float(secrets.get("expires_at", 0)) > time.time())
            ),
            "has_refresh_token": bool(secrets.get("refresh_token")),
            "no_refresh_minutes": max(1, int((float(secrets.get("expires_at", 0)) - time.time()) / 60)),
        }

    @app.get("/accounts", response_class=HTMLResponse)
    async def accounts_page(request: Request):
        accounts = []
        for account in store.list_accounts():
            secrets = secretbox.decrypt(account.get("secrets_enc"))
            config = account["config"]
            certificate_expires_date, certificate_badge = _certificate_badge(config)
            accounts.append(
                {
                    "id": account["id"],
                    "name": account["name"],
                    "type": config.get("type", ""),
                    "username": config.get("username", ""),
                    "url": config.get("url", ""),
                    "tenant": config.get("tenant", ""),
                    "auth_method": config.get("auth_method", "password"),
                    "app_credential": config.get("app_credential", "secret"),
                    "app_certificate_expires_date": certificate_expires_date,
                    "app_certificate_badge": certificate_badge,
                    "has_service_account_key": bool(secrets.get("service_account_key")),
                    "has_app_client_secret": bool(secrets.get("app_client_secret")),
                    "signed_in": bool(
                        secrets.get("refresh_token")
                        or (secrets.get("access_token") and float(secrets.get("expires_at", 0)) > time.time())
                    ),
                    "has_refresh_token": bool(secrets.get("refresh_token")),
                    "no_refresh_minutes": max(
                        1, int((float(secrets.get("expires_at", 0)) - time.time()) / 60)
                    ),
                }
            )
        return templates.TemplateResponse(
            request=request, name="accounts.html", context={"accounts": accounts}
        )

    @app.get("/accounts/new", response_class=HTMLResponse)
    async def new_account(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="account_form.html",
            context={
                "account": None,
                "error": "",
                "google_workspace_scopes": ", ".join(GOOGLE_WORKSPACE_ADMIN_SCOPES),
            },
        )

    @app.get("/accounts/{account_id}/certificate.cer")
    async def account_certificate(account_id: int):
        account = store.get_account(account_id)
        certificate = (
            (account.get("config") or {}).get("app_certificate_pem")
            if account and (account.get("config") or {}).get("app_credential") == "certificate"
            else None
        )
        if not certificate:
            return HTMLResponse("Certificate not found", status_code=404)
        return Response(
            content=certificate,
            media_type="application/x-pem-file",
            headers={
                "Content-Disposition": f'attachment; filename="email-sync-certificate-{account_id}.cer"',
                "Cache-Control": "no-store",
            },
        )

    def _save_account(form, account_id=None):
        name = str(form.get("name") or "").strip()
        account_type = str(form.get("type") or "jmap")
        preset = PROVIDER_PRESETS.get(account_type)
        service_account_key_text = str(form.get("service_account_key") or "")
        service_account_key_info = None
        if account_type == "google_workspace" and service_account_key_text.strip():
            service_account_key_info = _validate_service_account_key(service_account_key_text)
        app_client_secret_text = str(form.get("app_client_secret") or "")
        app_credential = str(form.get("app_credential") or "secret").strip()
        app_certificate_action = str(form.get("app_certificate_action") or "").strip()
        app_certificate_pem_text = str(form.get("app_certificate_pem") or "")
        app_certificate_key_text = str(form.get("app_certificate_key_pem") or "")
        config = {
            "type": account_type,
            "url": str(form.get("url") or "").strip(),
            "host": str(form.get("host") or "").strip(),
            "port": int(form.get("port") or 0),
            "security": str(form.get("security") or "ssl"),
            "username": str(form.get("username") or "").strip(),
            "insecure_tls": bool(form.get("insecure_tls")),
            "auth_method": str(form.get("auth_method") or "password"),
            "issuer_url": str(form.get("issuer_url") or "").strip(),
            "client_id": str(form.get("client_id") or "").strip(),
            "scopes": str(form.get("scopes") or "").strip(),
        }
        if account_type == "google_workspace":
            config.update(
                {
                    "url": "",
                    "host": "",
                    "port": 0,
                    "security": "ssl",
                    "username": (
                        service_account_key_info["client_email"].strip() if service_account_key_info else ""
                    ),
                    "insecure_tls": False,
                    "auth_method": "service_account",
                    "issuer_url": "",
                    "client_id": "",
                    "client_registered": False,
                    "scopes": "",
                    "tenant": "",
                    "sa_client_id": (
                        service_account_key_info["client_id"].strip() if service_account_key_info else ""
                    ),
                    "admin_mode": "google",
                    "master_separator": "",
                }
            )
        elif account_type == "microsoft_app":
            if app_credential not in ("secret", "certificate"):
                raise ValueError("Choose a client secret or certificate credential.")
            if app_certificate_action not in ("", "generate", "upload"):
                raise ValueError("Choose whether to generate or upload a certificate.")
            tenant = str(form.get("tenant") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,99}", tenant) or tenant.lower() in {
                "common",
                "organizations",
                "consumers",
            }:
                raise ValueError(
                    "Enter your tenant ID or domain; app-only access can't use common, organizations or consumers."
                )
            app_client_id = str(form.get("app_client_id") or "").strip()
            if not app_client_id:
                raise ValueError("Enter your Microsoft app's client ID.")
            config.update(
                {
                    "url": "",
                    "host": "",
                    "port": 0,
                    "security": "ssl",
                    "username": "",
                    "insecure_tls": False,
                    "auth_method": "client_credentials",
                    "issuer_url": "",
                    "client_id": "",
                    "client_registered": False,
                    "scopes": "",
                    "tenant": tenant,
                    "admin_mode": "microsoft",
                    "master_separator": "",
                    "app_client_id": app_client_id,
                    "app_credential": app_credential,
                }
            )
        else:
            admin_mode = str(form.get("admin_mode") or "").strip()
            if admin_mode not in ADMIN_MODES or admin_mode in {"google", "microsoft"}:
                raise ValueError("Unsupported admin access mode.")
            if admin_mode in {"ews_impersonation", "ews_delegate"} and account_type != "ews":
                raise ValueError("EWS impersonation and delegate access require an EWS account.")
            effective_auth_method = "password" if account_type == "ews" else config["auth_method"]
            if admin_mode and (preset or effective_auth_method != "password"):
                raise ValueError("Admin access needs a password account for this mode.")
            if account_type == "ews":
                parsed_url = urlsplit(config["url"])
                ews_auth = str(form.get("ews_auth") or "ntlm").strip().lower()
                if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc or not parsed_url.path:
                    raise ValueError("Enter the full EWS URL, including /EWS/Exchange.asmx.")
                if not config["username"]:
                    raise ValueError("EWS username is required.")
                if ews_auth not in ("ntlm", "basic"):
                    raise ValueError("EWS authentication must be NTLM or Basic.")
                config.update(
                    {
                        "host": "",
                        "port": 0,
                        "security": "ssl",
                        "auth_method": "password",
                        "ews_auth": ews_auth,
                    }
                )
            master_separator = str(form.get("master_separator") or "").strip() or "*"
            if admin_mode == "master" and (
                len(master_separator) > 3
                or "%" in master_separator
                or any(not char.isprintable() or char.isspace() for char in master_separator)
            ):
                raise ValueError(
                    "Master user separator must be 1–3 non-whitespace characters and must not contain '%'."
                )
            config["admin_mode"] = admin_mode
            config["master_separator"] = master_separator if admin_mode == "master" else ""
        if preset:
            if account_type == "microsoft":
                tenant = str(form.get("tenant") or "").strip() or "common"
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,99}", tenant):
                    raise ValueError(
                        "Enter a valid Microsoft tenant: common, organizations, consumers, a tenant ID or a domain."
                    )
                config["tenant"] = tenant
                config["issuer_url"] = preset["issuer_url"].format(tenant=tenant)
            else:
                config["issuer_url"] = preset["issuer_url"]
            config.update(
                {
                    "auth_method": "oauth",
                    "url": "",
                    "host": "",
                    "port": 0,
                    "scopes": (
                        preset["scopes"]
                        if account_type == "microsoft"
                        else config["scopes"] or preset["scopes"]
                    ),
                    "client_registered": False,
                    "insecure_tls": False,
                }
            )
            if not config["client_id"] and preset["default_client_id_env"]:
                config["client_id"] = os.environ.get(preset["default_client_id_env"], "").strip()
        if not name:
            raise ValueError("Account name is required.")
        allowed_auth_methods = (
            ("service_account",)
            if account_type == "google_workspace"
            else ("client_credentials",)
            if account_type == "microsoft_app"
            else ("password", "token", "oauth")
        )
        if config["auth_method"] not in allowed_auth_methods:
            raise ValueError("Unsupported authentication method.")
        if config["auth_method"] == "token" and config["type"] == "imap":
            raise ValueError("IMAP accounts cannot use static-token authentication.")
        with token_manager.account_lock(account_id) if account_id else nullcontext():
            current = store.get_account(account_id) if account_id else None
            secrets = secretbox.decrypt(current.get("secrets_enc")) if current else {}
            old_config = current.get("config", {}) if current else {}
            if (
                current
                and old_config.get("type") == "microsoft"
                and account_type == "microsoft"
                and old_config.get("issuer_url", "") == config["issuer_url"]
                and old_config.get("client_id", "") == config["client_id"]
            ):
                config["scopes"] = old_config.get("scopes", config["scopes"])
            app_identity_changed = bool(
                current
                and old_config.get("type") == "microsoft_app"
                and account_type == "microsoft_app"
                and (
                    old_config.get("tenant") != config["tenant"]
                    or old_config.get("app_client_id") != config["app_client_id"]
                )
            )
            if app_identity_changed and app_credential == "secret" and not app_client_secret_text:
                raise ValueError(
                    "Enter a new client secret because the tenant or application client ID changed."
                )
            if account_type == "google_workspace":
                if service_account_key_info:
                    config["username"] = service_account_key_info["client_email"].strip()
                    config["sa_client_id"] = service_account_key_info["client_id"].strip()
                elif current and old_config.get("type") == "google_workspace":
                    config["username"] = old_config.get("username", "")
                    config["sa_client_id"] = old_config.get("sa_client_id", "")
            config["client_registered"] = (
                False
                if preset or account_type == "google_workspace"
                else bool(old_config.get("client_registered"))
            )
            if config["client_id"] and config["client_id"] != old_config.get("client_id"):
                config["client_registered"] = False
            issuer_changed = old_config.get("issuer_url", "") != config["issuer_url"] or (
                not old_config.get("issuer_url")
                and not config["issuer_url"]
                and old_config.get("url", "") != config["url"]
            )
            identity_changed = (
                issuer_changed
                or old_config.get("client_id", "") != config["client_id"]
                or old_config.get("scopes", "") != config["scopes"]
            )
            if identity_changed:
                for field in ("access_token", "refresh_token", "expires_at", "resource_tokens"):
                    secrets.pop(field, None)
            target_changed = current is not None and _account_target(old_config) != _account_target(config)
            dropped = [field for field in ACCOUNT_SECRET_FIELDS if target_changed and secrets.get(field)]
            for field in dropped:
                secrets.pop(field, None)
            if account_type == "google_workspace":
                if service_account_key_info:
                    secrets["service_account_key"] = service_account_key_text
                if not secrets.get("service_account_key"):
                    raise ValueError("Paste the service account's JSON key.")
            if account_type == "microsoft_app":
                if app_credential == "secret":
                    secrets.pop("app_certificate_key", None)
                    if app_client_secret_text:
                        secrets["app_client_secret"] = app_client_secret_text
                    if not secrets.get("app_client_secret"):
                        raise ValueError("Enter the Microsoft app's client secret.")
                else:
                    secrets.pop("app_client_secret", None)
                    certificate_record = None
                    if app_certificate_action == "generate":
                        certificate_record = _generate_microsoft_certificate(
                            name,
                            form.get("app_certificate_years") or "1",
                        )
                    elif app_certificate_action == "upload":
                        certificate_record = _validate_microsoft_certificate(
                            app_certificate_pem_text,
                            app_certificate_key_text,
                        )
                    elif (
                        current
                        and old_config.get("type") == "microsoft_app"
                        and old_config.get("app_credential", "secret") == "certificate"
                        and old_config.get("app_certificate_pem")
                        and secrets.get("app_certificate_key")
                    ):
                        certificate_record = {
                            "pem": old_config["app_certificate_pem"],
                            "key": secrets["app_certificate_key"],
                            "thumbprint": old_config.get("app_certificate_thumbprint", ""),
                            "expires": old_config.get("app_certificate_expires", ""),
                        }
                    if not certificate_record:
                        raise ValueError("Generate or upload a certificate for this Microsoft app.")
                    config.update(
                        {
                            "app_certificate_pem": certificate_record["pem"],
                            "app_certificate_thumbprint": certificate_record["thumbprint"],
                            "app_certificate_expires": certificate_record["expires"],
                        }
                    )
                    secrets["app_certificate_key"] = certificate_record["key"]
            elif account_type != "microsoft_app":
                secrets.pop("app_certificate_key", None)
                secrets.pop("app_client_secret", None)
            if (
                issuer_changed
                and old_config.get("client_registered")
                and config["client_id"] == old_config.get("client_id")
                and not preset
            ):
                config["client_id"] = ""
                config["client_registered"] = False
                secrets.pop("client_secret", None)
            if account_type not in ("google_workspace", "microsoft_app"):
                for field in ("password", "token", "client_secret"):
                    value = str(form.get(field) or "")
                    if value:
                        secrets[field] = value
            if account_type == "ews" and not secrets.get("password"):
                raise ValueError("EWS password is required.")
            cleared = any(field not in secrets for field in dropped)
            if preset and (
                not config["client_id"]
                or (preset["client_secret_required"] and not secrets.get("client_secret"))
            ):
                if cleared and preset["client_secret_required"]:
                    raise ValueError(
                        "Enter the client secret again because the server, username or connection security changed."
                    )
                raise ValueError(preset["client_required"])
            encrypted = secretbox.encrypt(secrets) if secrets else None
            if current:
                store.update_account(account_id, name, config, encrypted)
                return account_id, cleared
            return store.create_account(name, config, encrypted), False

    @app.post("/accounts")
    async def create_account(request: Request):
        form = await request.form()
        try:
            account_id, _cleared = _save_account(form)
        except (ValueError, OSError) as exc:
            return templates.TemplateResponse(
                request=request,
                name="account_form.html",
                context={
                    "account": None,
                    "error": str(exc),
                    "google_workspace_scopes": ", ".join(GOOGLE_WORKSPACE_ADMIN_SCOPES),
                },
                status_code=422,
            )
        return RedirectResponse(f"/accounts/{account_id}", status_code=303)

    @app.get("/accounts/{account_id}", response_class=HTMLResponse)
    async def account_detail(request: Request, account_id: int, error: str = "", message: str = ""):
        account = _account_page_data(account_id)
        if not account:
            return HTMLResponse("Account not found", status_code=404)
        return templates.TemplateResponse(
            request=request,
            name="account_form.html",
            context={
                "account": account,
                "error": error,
                "message": message,
                "google_workspace_scopes": ", ".join(GOOGLE_WORKSPACE_ADMIN_SCOPES),
            },
        )

    @app.post("/accounts/{account_id}")
    async def update_account(request: Request, account_id: int):
        form = await request.form()
        if not store.get_account(account_id):
            return HTMLResponse("Account not found", status_code=404)
        try:
            _account_id, cleared = _save_account(form, account_id)
        except (ValueError, OSError) as exc:
            return RedirectResponse(
                f"/accounts/{account_id}?error={urlencode({'error': str(exc)})[6:]}",
                status_code=303,
            )
        message = "Account saved"
        if cleared:
            message = (
                "Account saved. Saved credentials and sign-in were cleared because the account "
                "connection changed; enter them again or sign in again."
            )
        return RedirectResponse(f"/accounts/{account_id}?{urlencode({'message': message})}", status_code=303)

    @app.post("/accounts/{account_id}/delete")
    async def delete_account(account_id: int):
        try:
            store.delete_account(account_id)
        except ValueError as exc:
            return RedirectResponse(
                f"/accounts/{account_id}?error={urlencode({'error': str(exc)})[6:]}",
                status_code=303,
            )
        return RedirectResponse("/accounts", status_code=303)

    @app.get("/accounts/{account_id}/signin")
    async def account_signin(account_id: int):
        try:
            return RedirectResponse(oauth.start(account_id), status_code=303)
        except Exception as exc:
            return RedirectResponse(
                f"/accounts/{account_id}?error={urlencode({'error': str(exc)})[6:]}",
                status_code=303,
            )

    @app.get("/oauth/callback", response_class=HTMLResponse)
    async def oauth_callback(request: Request):
        try:
            account = oauth.complete(str(request.url))
            return RedirectResponse(f"/accounts/{account['id']}?message=Sign-in%20complete", status_code=303)
        except Exception as exc:
            return templates.TemplateResponse(
                request=request,
                name="oauth_result.html",
                context={"error": str(exc), "account_id": None},
                status_code=400,
            )

    @app.post("/oauth/complete")
    async def oauth_complete(request: Request):
        form = await request.form()
        callback = str(form.get("callback") or "")
        try:
            account = oauth.complete(callback)
        except Exception as exc:
            return templates.TemplateResponse(
                request=request,
                name="oauth_result.html",
                context={"error": str(exc), "account_id": None},
                status_code=400,
            )
        return RedirectResponse(f"/accounts/{account['id']}?message=Sign-in%20complete", status_code=303)

    return app


_app: FastAPI | None = None


def __getattr__(name: str):
    # Lazily build the ASGI app for `uvicorn emailsync.web.app:app` so importing this module has no side effects.
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(name)

"""Notification settings persistence and environment overrides."""

import json
import os
from dataclasses import dataclass, field, fields

SETTING_KEY = "notifications"

ENV_FIELDS = {
    "base_url": "EMAIL_SYNC_BASE_URL",
    "smtp_host": "EMAIL_SYNC_SMTP_HOST",
    "smtp_port": "EMAIL_SYNC_SMTP_PORT",
    "smtp_security": "EMAIL_SYNC_SMTP_SECURITY",
    "smtp_username": "EMAIL_SYNC_SMTP_USERNAME",
    "smtp_password": "EMAIL_SYNC_SMTP_PASSWORD",
    "email_from": "EMAIL_SYNC_SMTP_FROM",
    "email_to": "EMAIL_SYNC_SMTP_TO",
    "webhook_url": "EMAIL_SYNC_WEBHOOK_URL",
    "webhook_format": "EMAIL_SYNC_WEBHOOK_FORMAT",
    "webhook_header_name": "EMAIL_SYNC_WEBHOOK_HEADER_NAME",
    "webhook_header_value": "EMAIL_SYNC_WEBHOOK_HEADER_VALUE",
}


@dataclass
class NotificationSettings:
    base_url: str = ""
    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: str = "starttls"
    smtp_username: str = ""
    smtp_password: str = field(default="", repr=False)
    email_from: str = ""
    email_to: str = ""
    webhook_enabled: bool = False
    webhook_url: str = ""
    webhook_format: str = "json"
    webhook_header_name: str = ""
    webhook_header_value: str = field(default="", repr=False)
    on_failed: bool = True
    on_errors: bool = True
    on_review: bool = True
    on_success: str = "milestones"
    digest: str = "off"
    digest_time: str = "08:00"
    digest_weekday: int = 0
    last_digest_at: float | None = field(default=None, repr=False)
    last_digest_slot: str | None = field(default=None, repr=False)
    env_overrides: set[str] = field(default_factory=set, repr=False, compare=False)

    @property
    def email_configured(self) -> bool:
        return bool(self.email_enabled and self.smtp_host and self.email_from and self.email_to)

    @property
    def webhook_configured(self) -> bool:
        return bool(self.webhook_enabled and self.webhook_url)

    def enabled_channels(self) -> list[str]:
        channels = []
        if self.email_configured:
            channels.append("email")
        if self.webhook_configured:
            channels.append("webhook")
        return channels


def environment_overrides(environ=None) -> dict[str, str]:
    environ = os.environ if environ is None else environ
    return {
        field_name: environ[env_name] for field_name, env_name in ENV_FIELDS.items() if environ.get(env_name)
    }


def load_notification_settings(store, secretbox, environ=None) -> NotificationSettings:
    environ = os.environ if environ is None else environ
    raw = store.get_setting(SETTING_KEY)
    stored = json.loads(raw) if raw else {}
    secret_values = secretbox.decrypt(stored.get("secrets_enc"))
    allowed = {item.name for item in fields(NotificationSettings)} - {"env_overrides"}
    values = {key: value for key, value in stored.items() if key in allowed}
    values.pop("secrets_enc", None)
    values["smtp_password"] = secret_values.get("smtp_password", "")
    values["webhook_header_value"] = secret_values.get("webhook_header_value", "")
    values["webhook_url"] = secret_values.get("webhook_url", values.get("webhook_url", ""))
    settings = NotificationSettings(**values)

    overrides = environment_overrides(environ)
    for field_name, value in overrides.items():
        if field_name == "smtp_port":
            settings.smtp_port = int(value)
        else:
            setattr(settings, field_name, value)
    settings.env_overrides = set(overrides)
    if environ.get(ENV_FIELDS["smtp_host"]):
        settings.email_enabled = True
    if environ.get(ENV_FIELDS["webhook_url"]):
        settings.webhook_enabled = True
    return settings


def save_notification_settings(store, secretbox, settings: NotificationSettings) -> None:
    values = {
        item.name: getattr(settings, item.name)
        for item in fields(NotificationSettings)
        if item.name not in {"smtp_password", "webhook_header_value", "webhook_url", "env_overrides"}
    }
    values["secrets_enc"] = secretbox.encrypt(
        {
            "smtp_password": settings.smtp_password,
            "webhook_header_value": settings.webhook_header_value,
            "webhook_url": settings.webhook_url,
        }
    )
    store.set_setting(SETTING_KEY, json.dumps(values))


def save_digest_marker(store, value: float, slot_key: str | None = None) -> None:
    with store.write() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (SETTING_KEY,)).fetchone()
        settings = json.loads(row["value"]) if row else {}
        settings["last_digest_at"] = value
        if slot_key is not None:
            settings["last_digest_slot"] = slot_key
        conn.execute(
            "INSERT INTO settings(key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SETTING_KEY, json.dumps(settings)),
        )

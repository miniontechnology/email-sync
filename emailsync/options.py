"""Job configuration: endpoints (where to read/write) and migration options."""

import unicodedata
from dataclasses import asdict, dataclass, field, fields
from typing import Any

SECRET_FIELDS = ("password", "token")
KINDS = ("mail", "contacts", "calendars", "settings")

MAIL_SOURCE_TYPES = ("imap", "gmail", "ews")
MAIL_TWO_WAY_SOURCE_TYPES = ("imap", "gmail")
MAIL_DEST_TYPES = ("imap", "jmap", "ews")
MAIL_TWO_WAY_DEST_TYPES = ("imap", "jmap")
CONTACTS_SOURCE_TYPES = ("carddav", "file", "graph", "ews")
CALENDARS_SOURCE_TYPES = ("caldav", "file", "graph", "ews")
CONTACTS_DEST_TYPES = ("carddav", "jmap", "graph", "ews")
CALENDARS_DEST_TYPES = ("caldav", "jmap", "graph", "ews")
CONTACTS_TWO_WAY_SOURCE_TYPES = ("carddav",)
CONTACTS_TWO_WAY_DEST_TYPES = ("carddav",)
CALENDARS_TWO_WAY_SOURCE_TYPES = ("caldav",)
CALENDARS_TWO_WAY_DEST_TYPES = ("caldav",)
OUTLOOK_SETTINGS_TYPES = ("graph_settings", "ews_settings")
SETTINGS_SOURCE_TYPES = ("managesieve", "jmap", "gmail_api", *OUTLOOK_SETTINGS_TYPES)
SETTINGS_DEST_TYPES = ("managesieve", "jmap", "gmail_api", *OUTLOOK_SETTINGS_TYPES)


def act_as_error(act_as: str, admin_mode: str = "", master_separator: str = "*") -> str | None:
    if (
        len(act_as) > 254
        or "%" in act_as
        or any(char.isspace() or unicodedata.category(char) == "Cc" for char in act_as)
    ):
        return (
            "Act as mailbox must be at most 254 characters and contain no whitespace, "
            "control characters, or '%'."
        )
    if admin_mode == "master" and master_separator and master_separator in act_as:
        return f"Act as mailbox must not contain the master user separator '{master_separator}'."
    return None


@dataclass
class Endpoint:
    type: str
    account_id: int | None = None
    host: str = ""
    port: int = 0
    security: str = "ssl"  # ssl | starttls | none
    username: str = ""
    password: str = ""
    token: str = ""  # JMAP bearer token (alternative to password)
    url: str = ""  # JMAP / DAV base URL
    insecure_tls: bool = False
    files: list[str] = field(default_factory=list)  # uploaded or mounted source file paths
    act_as: str = ""
    token_provider = None
    login_username = ""
    authzid = ""
    microsoft_app_only = False
    google_workspace = False
    ews_auth: str = "ntlm"
    ews_access_type: str = ""

    def __post_init__(self):
        self.act_as = str(self.act_as or "").strip()

    @classmethod
    def from_dict(cls, data: dict | None) -> "Endpoint | None":
        if not data or not data.get("type"):
            return None
        known = {f.name for f in fields(cls)}
        ep = cls(**{k: v for k, v in data.items() if k in known})
        ep.port = int(ep.port or 0)
        return ep

    def to_dict(self) -> dict:
        return asdict(self)

    def public_dict(self) -> dict:
        d = self.to_dict()
        for k in SECRET_FIELDS:
            d.pop(k, None)
        return d

    def describe(self) -> str:
        username = self.act_as or self.username
        if self.type == "graph":
            return f"Microsoft 365 / Outlook {username}".strip()
        if self.type in ("imap", "gmail"):
            return f"{self.type.upper()} {username}@{self.host}:{self.effective_port()}"
        if self.type == "managesieve":
            return f"ManageSieve {username}@{self.host}:{self.effective_port()}"
        if self.type == "gmail_api":
            return f"Gmail settings {username}".strip()
        if self.type == "graph_settings":
            return f"Microsoft 365 settings {username}".strip()
        if self.type == "ews_settings":
            return f"Exchange settings {username}".strip()
        if self.type == "mbox":
            return f"{len(self.files)} Takeout file(s)"
        if self.type == "file":
            return f"{len(self.files)} uploaded file(s)"
        return f"{self.type.upper()} {username} @ {self.url}"

    def effective_port(self) -> int:
        if self.port:
            return self.port
        if self.type == "managesieve":
            return 4190
        return 993 if self.security == "ssl" else 143


@dataclass
class Options:
    workers: int = 4
    dedup_scope: str = "folder"  # folder | account
    include_spam: bool = False
    include_trash: bool = False
    proton_bridge_layout: bool = False
    skip_deleted: bool = True  # skip messages flagged \Deleted on the source
    archive_target: str = "@archive"  # Gmail messages without a user label
    gmail_important_as_folder: bool = False
    folder_map: dict[str, str] = field(default_factory=dict)  # source folder/label -> dest path ("" = skip)
    exclude_folders: list[str] = field(default_factory=list)
    exclude_address_books: list[str] = field(default_factory=list)
    address_book_map: dict[str, str] = field(default_factory=dict)
    exclude_calendars: list[str] = field(default_factory=list)
    calendar_map: dict[str, str] = field(default_factory=dict)
    since: str = ""  # YYYY-MM-DD, only messages on/after this date
    dry_run: bool = False
    verify: bool = True
    sync_flags_labels: bool = True
    remove_stale_labels: bool = False
    update_changed_items: bool = True
    sync_interval_minutes: int = 0
    notify: bool = True
    dav_match_fingerprint: bool = True
    graph_contact_photos: bool = True
    graph_event_attachments: bool = True
    settings_filters: bool = True
    settings_vacation: bool = True
    settings_signatures: bool = True
    two_way: bool = False
    max_deletions: int = 50
    max_deletion_percent: int = 10
    full_check_hours: int = 24
    bulk_batch: str = ""

    def __post_init__(self):
        self.max_deletions = max(0, int(self.max_deletions))
        self.max_deletion_percent = max(0, min(100, int(self.max_deletion_percent)))
        self.full_check_hours = max(0, int(self.full_check_hours or 0))

    @classmethod
    def from_dict(cls, data: dict | None) -> "Options":
        data = data or {}
        known = {f.name for f in fields(cls)}
        opts = cls(**{k: v for k, v in data.items() if k in known})
        opts.workers = max(1, min(int(opts.workers), 16))
        opts.sync_interval_minutes = max(0, int(opts.sync_interval_minutes or 0))
        if opts.dedup_scope not in ("folder", "account"):
            opts.dedup_scope = "folder"
        return opts

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class JobConfig:
    name: str
    endpoints: dict[str, dict[str, Endpoint | None]]  # kind -> {"source": ep, "dest": ep}
    options: Options

    def __post_init__(self):
        for kind in KINDS:
            pair = self.endpoints.setdefault(kind, {})
            pair.setdefault("source", None)
            pair.setdefault("dest", None)

    @classmethod
    def from_dict(cls, data: dict, secrets: dict | None = None) -> "JobConfig":
        secrets = secrets or {}
        endpoints: dict[str, dict[str, Endpoint | None]] = {}
        for kind in KINDS:
            pair = (data.get("endpoints") or {}).get(kind) or {}
            endpoints[kind] = {}
            for side in ("source", "dest"):
                raw = dict(pair.get(side) or {})
                raw.update(secrets.get(f"{kind}.{side}", {}))
                endpoints[kind][side] = Endpoint.from_dict(raw)
        return cls(
            name=data.get("name", ""), endpoints=endpoints, options=Options.from_dict(data.get("options"))
        )

    def enabled_kinds(self) -> list[str]:
        return [k for k in KINDS if self.endpoints[k]["source"] and self.endpoints[k]["dest"]]

    def two_way_kinds(self) -> list[str]:
        if not self.options.two_way:
            return []
        kinds = []
        mail_source, mail_dest = self.endpoints["mail"]["source"], self.endpoints["mail"]["dest"]
        if (
            mail_source
            and mail_dest
            and mail_source.type in MAIL_TWO_WAY_SOURCE_TYPES
            and mail_dest.type in MAIL_TWO_WAY_DEST_TYPES
        ):
            kinds.append("mail")
        contacts_source, contacts_dest = (
            self.endpoints["contacts"]["source"],
            self.endpoints["contacts"]["dest"],
        )
        if (
            contacts_source
            and contacts_source.type in CONTACTS_TWO_WAY_SOURCE_TYPES
            and contacts_dest
            and contacts_dest.type in CONTACTS_TWO_WAY_DEST_TYPES
        ):
            kinds.append("contacts")
        calendars_source, calendars_dest = (
            self.endpoints["calendars"]["source"],
            self.endpoints["calendars"]["dest"],
        )
        if (
            calendars_source
            and calendars_source.type in CALENDARS_TWO_WAY_SOURCE_TYPES
            and calendars_dest
            and calendars_dest.type in CALENDARS_TWO_WAY_DEST_TYPES
        ):
            kinds.append("calendars")
        return kinds

    def split(self) -> tuple[dict, dict]:
        """Return (public config, secrets) so credentials can be stored encrypted."""
        public: dict[str, Any] = {"name": self.name, "options": self.options.to_dict(), "endpoints": {}}
        secrets: dict[str, dict] = {}
        for kind, pair in self.endpoints.items():
            public["endpoints"][kind] = {}
            for side, ep in pair.items():
                if ep is None:
                    public["endpoints"][kind][side] = None
                    continue
                public["endpoints"][kind][side] = ep.public_dict()
                secret = {k: getattr(ep, k) for k in SECRET_FIELDS if getattr(ep, k)}
                if secret:
                    secrets[f"{kind}.{side}"] = secret
        return public, secrets

    def validate(self) -> list[str]:
        errors = []
        if not self.name.strip():
            errors.append("Name is required.")
        if not self.enabled_kinds():
            errors.append(
                "Configure a source and a destination for at least one of mail, contacts, calendars "
                "or account settings."
            )
        if self.options.two_way and self.options.proton_bridge_layout:
            errors.append("The Proton Bridge folder layout is supported for one-way mail only.")
        if self.options.two_way:
            mail = self.endpoints["mail"]
            if self.options.sync_interval_minutes <= 0:
                errors.append("Two-way sync requires a sync interval greater than zero.")
            if mail["source"] and mail["dest"]:
                if mail["source"].type not in MAIL_TWO_WAY_SOURCE_TYPES:
                    errors.append("Two-way sync requires an IMAP or Gmail mail source.")
                if mail["dest"].type not in MAIL_TWO_WAY_DEST_TYPES:
                    errors.append("Two-way sync requires an IMAP or JMAP mail destination.")
            if not self.two_way_kinds():
                errors.append(
                    "Two-way sync needs mail, or contacts/calendars over CardDAV/CalDAV on both sides."
                )
        allowed = {
            "mail": (MAIL_SOURCE_TYPES + ("mbox",), MAIL_DEST_TYPES),
            "contacts": (CONTACTS_SOURCE_TYPES, CONTACTS_DEST_TYPES),
            "calendars": (CALENDARS_SOURCE_TYPES, CALENDARS_DEST_TYPES),
            "settings": (SETTINGS_SOURCE_TYPES, SETTINGS_DEST_TYPES),
        }
        for kind in KINDS:
            for side, idx in (("source", 0), ("dest", 1)):
                ep = self.endpoints[kind][side]
                if ep is None:
                    continue
                if ep.act_as and not ep.account_id:
                    if error := act_as_error(ep.act_as):
                        errors.append(f"{kind.capitalize()} {side}: {error}")
                    if ep.type != "ews":
                        errors.append(
                            f"{kind.capitalize()} {side}: Act as mailbox needs a saved account with admin access."
                        )
                if ep.type not in allowed[kind][idx]:
                    errors.append(f"{kind} {side}: unsupported type {ep.type!r}.")
                    continue
                if kind == "settings" and ep.type == "gmail_api" and not ep.account_id:
                    errors.append(
                        f"{kind.capitalize()} {side}: Gmail settings require a saved Google OAuth "
                        "or Google Workspace service-account account."
                    )
                if kind == "settings" and ep.type == "graph_settings" and not ep.account_id:
                    errors.append(
                        f"{kind.capitalize()} {side}: Microsoft 365 settings require a saved "
                        "Microsoft 365 OAuth or app-only account."
                    )
                if kind == "settings" and ep.type == "ews_settings" and not ep.account_id:
                    errors.append(
                        f"{kind.capitalize()} {side}: Exchange settings require a saved EWS account."
                    )
                if ep.type == "graph" and side == "source" and not ep.account_id:
                    errors.append(
                        "Microsoft 365 / Outlook contacts and calendars need a saved "
                        "Microsoft 365 / Outlook account."
                    )
                if (
                    ep.type == "graph"
                    and side == "dest"
                    and kind in ("contacts", "calendars")
                    and not ep.account_id
                ):
                    errors.append(
                        f"Microsoft 365 / Outlook {kind} destination needs a saved "
                        "Microsoft 365 / Outlook account."
                    )
                label = f"{kind.capitalize()} {side}"
                if not ep.account_id:
                    if ep.type in ("imap", "gmail", "managesieve") and not ep.host:
                        errors.append(f"{label}: host is required.")
                    if ep.type in ("jmap", "carddav", "caldav") and not ep.url:
                        errors.append(f"{label}: URL is required.")
                    if ep.type == "ews" and not ep.url:
                        errors.append(f"{label}: EWS URL is required.")
                if ep.type in ("file", "mbox") and not ep.files:
                    detail = (
                        "upload or pick at least one file"
                        if ep.type == "mbox"
                        else "upload at least one file"
                    )
                    errors.append(f"{label}: {detail}.")
                if (
                    ep.type not in ("file", "mbox", "graph")
                    and not ep.username
                    and not ep.token
                    and not ep.account_id
                ):
                    errors.append(f"{label}: username is required.")
        if self.options.since:
            import datetime as dt

            try:
                dt.date.fromisoformat(self.options.since)
            except ValueError:
                errors.append("'Since' must be a date like 2020-01-31.")
        return errors

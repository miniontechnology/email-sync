"""Saved account lookup and endpoint resolution."""

from emailsync.errors import AuthError, PermanentError
from emailsync.options import Endpoint, act_as_error
from emailsync.providers import (
    GOOGLE_WORKSPACE_ENDPOINTS,
    GOOGLE_WORKSPACE_SCOPES,
    MICROSOFT_APP_ENDPOINTS,
    MICROSOFT_APP_SCOPES,
    PROVIDER_PRESETS,
)

ACCOUNT_CONNECTION_FIELDS = (
    "url",
    "host",
    "port",
    "security",
    "username",
    "insecure_tls",
    "ews_auth",
)
ADMIN_MODES = {
    "",
    "stalwart",
    "master",
    "authzid",
    "google",
    "microsoft",
    "ews_impersonation",
    "ews_delegate",
}
ADMIN_ENDPOINT_TYPES = {
    "stalwart": {"imap", "jmap", "carddav", "caldav", "ews", "ews_settings", "managesieve"},
    "master": {"imap", "managesieve"},
    "authzid": {"imap", "managesieve"},
    "google": {"gmail", "imap", "gmail_api", "carddav", "caldav"},
    "microsoft": {"imap", "graph", "graph_settings"},
    "ews_impersonation": {"ews", "ews_settings"},
    "ews_delegate": {"ews", "ews_settings"},
}


def supports_act_as(account_config, endpoint_type=None) -> bool:
    admin_mode = account_config.get("admin_mode", "")
    if admin_mode in ADMIN_MODES - {""}:
        return True
    return (
        account_config.get("type") == "microsoft"
        and account_config.get("auth_method") == "oauth"
        and endpoint_type in (None, "imap", "graph")
    )


def load_accounts(store, secretbox):
    accounts = {}
    for account in store.list_accounts():
        account["secrets"] = secretbox.decrypt(account.get("secrets_enc"))
        accounts[int(account["id"])] = account
    return accounts


def check_account_compat(endpoint: Endpoint, account, *, kind=None) -> str | None:
    config = account.get("config", {})
    name = account.get("name", "Unknown")
    auth_method = config.get("auth_method", "password")
    preset = PROVIDER_PRESETS.get(config.get("type"))
    admin_mode = config.get("admin_mode", "")
    if endpoint.type == "graph_settings":
        if config.get("type") not in ("microsoft", "microsoft_app"):
            return (
                f"Account '{name}' is not compatible with Microsoft 365 settings; "
                "use a Microsoft 365 OAuth or app-only account."
            )
        if config.get("type") == "microsoft" and endpoint.act_as:
            return (
                "Microsoft 365 shared-mailbox settings need an app-only account "
                "(Graph has no delegated permission for another mailbox's settings)."
            )
    if endpoint.type == "gmail_api" and config.get("type") not in ("google", "google_workspace"):
        return (
            f"Account '{name}' is not compatible with Gmail settings; use a Google OAuth "
            "or Google Workspace service-account account."
        )
    if (
        kind == "settings"
        and endpoint.type in ("managesieve", "jmap")
        and config.get("type")
        in (
            "ews",
            "google",
            "google_workspace",
            "microsoft",
            "microsoft_app",
        )
    ):
        return (
            f"Account '{name}' is not compatible with ManageSieve or JMAP account settings; "
            "use a generic password account."
        )
    if admin_mode not in ADMIN_MODES:
        return f"Account '{name}' has an unsupported admin access mode."
    if config.get("type") == "google_workspace" and admin_mode != "google":
        return f"Account '{name}' has an unsupported admin access mode."
    if config.get("type") == "microsoft_app" and admin_mode != "microsoft":
        return f"Account '{name}' has an unsupported admin access mode."
    if admin_mode in ("ews_impersonation", "ews_delegate") and config.get("type") != "ews":
        return f"Account '{name}' has an unsupported admin access mode."
    if admin_mode == "google" and (
        config.get("type") != "google_workspace" or auth_method != "service_account"
    ):
        return f"Account '{name}' has an unsupported admin access mode."
    if admin_mode == "microsoft" and (
        config.get("type") != "microsoft_app" or auth_method != "client_credentials"
    ):
        return f"Account '{name}' has an unsupported admin access mode."
    if endpoint.act_as:
        if error := act_as_error(
            endpoint.act_as,
            admin_mode,
            str(config.get("master_separator") or "*").strip() or "*",
        ):
            return error
    if endpoint.type in ("ews", "ews_settings") and config.get("type") != "ews":
        return f"Account '{name}' is not an EWS account."
    if config.get("type") == "ews" and endpoint.type not in ("ews", "ews_settings"):
        return f"Account '{name}' is an EWS account and can only be used for EWS."
    if admin_mode:
        if admin_mode in ("google", "microsoft"):
            if endpoint.type not in ADMIN_ENDPOINT_TYPES[admin_mode]:
                return (
                    f"Account '{name}' uses {admin_mode} admin access, which can't be used "
                    f"for {endpoint.type.upper()}."
                )
            if not endpoint.act_as:
                return f"Account '{name}' has admin access; enter the mailbox to act as."
            return None
        if preset or auth_method != "password":
            return "Admin access needs a password account for this mode."
        if endpoint.type not in ADMIN_ENDPOINT_TYPES[admin_mode]:
            return (
                f"Account '{name}' uses {admin_mode} admin access, which can't be used "
                f"for {endpoint.type.upper()}."
            )
        if not endpoint.act_as:
            return f"Account '{name}' has admin access; enter the mailbox to act as."
        separator = str(config.get("master_separator") or "*").strip() or "*"
        if admin_mode == "master" and (
            len(separator) > 3
            or "%" in separator
            or any(not char.isprintable() or char.isspace() for char in separator)
        ):
            return f"Account '{name}' has an invalid master user separator."
    elif (
        endpoint.act_as
        and endpoint.type not in ("ews", "ews_settings")
        and not supports_act_as(config, endpoint.type)
    ):
        return "Act as mailbox needs a saved account with admin access."
    if preset:
        if endpoint.type not in preset["endpoints"]:
            return (
                f"Account '{name}' is a {preset['label']} account and can't be used for "
                f"{endpoint.type.upper()}"
            )
        if auth_method != "oauth":
            return f"Account '{name}' is a {preset['label']} account and requires OAuth authentication"
        return None
    if endpoint.type == "graph":
        return (
            f"Account '{name}' can't be used for Microsoft 365 / Outlook contacts and calendars; "
            "choose a Microsoft 365 / Outlook account"
        )
    if endpoint.type in ("imap", "gmail") and auth_method == "token":
        return f"Account '{name}' uses a static token, which IMAP can't use; use a password or OAuth"
    if endpoint.type in ("imap", "gmail") and not config.get("host"):
        return f"Account '{name}' is missing a host required by IMAP"
    if endpoint.type == "managesieve" and not (endpoint.host or config.get("host")):
        return f"Account '{name}' is missing a host required by ManageSieve"
    if endpoint.type == "jmap" and not (endpoint.url or config.get("url")):
        return f"Account '{name}' is missing a URL required by JMAP"
    if endpoint.type in ("jmap", "carddav", "caldav") and not config.get("url") and not endpoint.url:
        return f"Account '{name}' is missing a URL required by {endpoint.type.upper()}"
    return None


def resolve_endpoint(
    endpoint: Endpoint | None, accounts, token_manager=None, *, write=False, kind=None
) -> Endpoint | None:
    if endpoint is None:
        return None
    if endpoint.account_id is None:
        endpoint.login_username = ""
        endpoint.authzid = ""
        endpoint.microsoft_app_only = False
        return endpoint
    account = accounts.get(int(endpoint.account_id))
    if account is None:
        raise AuthError(f"Saved account {endpoint.account_id} no longer exists.")
    if error := check_account_compat(endpoint, account, kind=kind):
        raise PermanentError(error)
    config = account.get("config", {})
    secrets = account.get("secrets", {})
    settings_managesieve = kind == "settings" and endpoint.type == "managesieve"
    settings_api = kind == "settings" and endpoint.type in ("gmail_api", "graph_settings", "ews_settings")
    if settings_managesieve:
        if not endpoint.host:
            endpoint.host = config.get("host", "")
        for field in ("username", "ews_auth"):
            if field in config:
                setattr(endpoint, field, config[field])
        endpoint.security = endpoint.security or "starttls"
    else:
        connection_overrides = {}
        if kind == "settings" and not settings_api:
            for field in ("host", "port", "security", "url", "insecure_tls"):
                value = getattr(endpoint, field)
                if field == "insecure_tls" or value not in ("", 0, None):
                    connection_overrides[field] = value
        for field in ACCOUNT_CONNECTION_FIELDS:
            if field in config:
                setattr(endpoint, field, config[field])
        for field, value in connection_overrides.items():
            setattr(endpoint, field, value)
    preset = PROVIDER_PRESETS.get(config.get("type"))
    if preset:
        for field, value in preset["endpoints"][endpoint.type].items():
            setattr(endpoint, field, value)
        endpoint.insecure_tls = False
    auth_method = config.get("auth_method", "password")
    endpoint.password = secrets.get("password", "") if auth_method == "password" else ""
    endpoint.token = secrets.get("token", "") if auth_method == "token" else ""
    endpoint.token_provider = None
    admin_mode = config.get("admin_mode", "")
    endpoint.login_username = ""
    endpoint.authzid = ""
    endpoint.microsoft_app_only = admin_mode == "microsoft"
    endpoint.ews_auth = config.get("ews_auth", "ntlm")
    endpoint.ews_access_type = ""
    endpoint.google_workspace = admin_mode == "google"
    if admin_mode in ("google", "microsoft"):
        endpoint_config = (
            GOOGLE_WORKSPACE_ENDPOINTS[endpoint.type]
            if admin_mode == "google"
            else MICROSOFT_APP_ENDPOINTS[endpoint.type]
        )
        for field, value in endpoint_config.items():
            setattr(endpoint, field, value)
        endpoint.insecure_tls = False
        endpoint.password = ""
        endpoint.token = ""
        endpoint.username = endpoint.act_as
        if token_manager is None:
            if admin_mode == "google":
                raise AuthError(
                    f"Google Workspace service-account access for account '{account['name']}' is unavailable."
                )
            raise AuthError(f"Microsoft app-only access for account '{account['name']}' is unavailable.")
        if admin_mode == "google":
            endpoint.token_provider = token_manager.service_account_provider(
                int(endpoint.account_id),
                endpoint.act_as,
                GOOGLE_WORKSPACE_SCOPES[endpoint.type],
            )
        else:
            endpoint.token_provider = token_manager.app_token_provider(
                int(endpoint.account_id),
                MICROSOFT_APP_SCOPES[endpoint.type],
            )
    elif admin_mode in ("ews_impersonation", "ews_delegate"):
        endpoint.username = str(config.get("username") or "")
        endpoint.login_username = endpoint.username
        endpoint.ews_access_type = "impersonation" if admin_mode == "ews_impersonation" else "delegate"
    elif admin_mode:
        admin = str(config.get("username") or "")
        if admin_mode == "stalwart":
            endpoint.login_username = f"{endpoint.act_as}%{admin}"
        elif admin_mode == "master":
            separator = str(config.get("master_separator") or "*").strip() or "*"
            endpoint.login_username = f"{endpoint.act_as}{separator}{admin}"
        else:
            endpoint.login_username = admin
            endpoint.authzid = endpoint.act_as
        endpoint.username = endpoint.act_as
    elif config.get("type") == "microsoft" and auth_method == "oauth" and endpoint.act_as:
        if endpoint.type == "imap":
            endpoint.username = endpoint.act_as
    if auth_method == "oauth":
        if token_manager is None:
            raise AuthError(f"OAuth sign-in for account '{account['name']}' is unavailable.")
        token_scopes = preset.get("token_scopes", {}) if preset else {}
        resource = endpoint.type if endpoint.type in token_scopes else None
        if config.get("type") == "microsoft" and endpoint.type == "graph":
            if write:
                resource = "graph_shared_write" if endpoint.act_as else "graph_write"
            elif endpoint.act_as:
                resource = "graph_shared"
        if resource is not None:
            endpoint.token_provider = token_manager.provider(int(endpoint.account_id), resource=resource)
        else:
            endpoint.token_provider = token_manager.provider(int(endpoint.account_id))
    return endpoint

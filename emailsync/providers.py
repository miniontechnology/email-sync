"""Built-in provider connection presets."""

GOOGLE_IMAP = {"host": "imap.gmail.com", "port": 993, "security": "ssl"}
GOOGLE_CLIENT_REQUIRED = (
    "Google sign-in needs your own OAuth client ID and secret from Google Cloud; see the README."
)
PROVIDER_PRESETS = {
    "google": {
        "label": "Google",
        "issuer_url": "https://accounts.google.com",
        "scopes": (
            "openid email https://mail.google.com/ "
            "https://www.googleapis.com/auth/gmail.settings.basic "
            "https://www.googleapis.com/auth/carddav https://www.googleapis.com/auth/calendar"
        ),
        "legacy_scopes": [
            (
                "openid email https://mail.google.com/ "
                "https://www.googleapis.com/auth/carddav https://www.googleapis.com/auth/calendar"
            )
        ],
        "auth_params": {"access_type": "offline", "prompt": "consent"},
        "replace_username_on_sign_in": True,
        "client_secret_required": True,
        "client_required": GOOGLE_CLIENT_REQUIRED,
        "default_client_id_env": None,
        "oidc_discovery": False,
        "endpoints": {
            "gmail": GOOGLE_IMAP,
            "imap": GOOGLE_IMAP,
            "gmail_api": {"url": "https://gmail.googleapis.com"},
            "carddav": {"url": "https://www.googleapis.com/.well-known/carddav"},
            "caldav": {"url": "https://apidata.googleusercontent.com/caldav/v2/"},
        },
    },
    "microsoft": {
        "label": "Microsoft 365 / Outlook",
        "issuer_url": "https://login.microsoftonline.com/{tenant}/v2.0",
        "scopes": (
            "openid email profile offline_access https://outlook.office.com/IMAP.AccessAsUser.All "
            "https://graph.microsoft.com/Contacts.Read https://graph.microsoft.com/Calendars.Read "
            "https://graph.microsoft.com/Contacts.Read.Shared https://graph.microsoft.com/Calendars.Read.Shared "
            "https://graph.microsoft.com/Contacts.ReadWrite "
            "https://graph.microsoft.com/Calendars.ReadWrite "
            "https://graph.microsoft.com/Contacts.ReadWrite.Shared "
            "https://graph.microsoft.com/Calendars.ReadWrite.Shared "
            "https://graph.microsoft.com/MailboxSettings.ReadWrite "
            "https://graph.microsoft.com/Mail.ReadWrite"
        ),
        "token_scopes": {
            "imap": "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
            "graph": (
                "https://graph.microsoft.com/Contacts.Read https://graph.microsoft.com/Calendars.Read "
                "offline_access"
            ),
            "graph_shared": (
                "https://graph.microsoft.com/Contacts.Read.Shared "
                "https://graph.microsoft.com/Calendars.Read.Shared offline_access"
            ),
            "graph_write": (
                "https://graph.microsoft.com/Contacts.ReadWrite "
                "https://graph.microsoft.com/Calendars.ReadWrite offline_access"
            ),
            "graph_shared_write": (
                "https://graph.microsoft.com/Contacts.ReadWrite.Shared "
                "https://graph.microsoft.com/Calendars.ReadWrite.Shared offline_access"
            ),
            "graph_settings": (
                "https://graph.microsoft.com/MailboxSettings.ReadWrite "
                "https://graph.microsoft.com/Mail.ReadWrite offline_access"
            ),
        },
        "auth_params": {},
        "replace_username_on_sign_in": False,
        "client_secret_required": False,
        "client_required": (
            "Microsoft sign-in needs the client ID of your Microsoft Entra app registration; see the README."
        ),
        "default_client_id_env": "EMAIL_SYNC_MICROSOFT_CLIENT_ID",
        "oidc_discovery": True,
        "endpoints": {
            "imap": {"host": "outlook.office365.com", "port": 993, "security": "ssl"},
            "graph": {"url": "https://graph.microsoft.com/v1.0"},
            "graph_settings": {"url": "https://graph.microsoft.com/v1.0"},
        },
    },
}

GOOGLE_WORKSPACE_ENDPOINTS = {
    endpoint_type: dict(endpoint)
    for endpoint_type, endpoint in PROVIDER_PRESETS["google"]["endpoints"].items()
}
GOOGLE_WORKSPACE_SCOPES = {
    "gmail": "https://www.googleapis.com/auth/gmail.imap_admin",
    "imap": "https://www.googleapis.com/auth/gmail.imap_admin",
    "gmail_api": (
        "https://www.googleapis.com/auth/gmail.settings.basic https://www.googleapis.com/auth/gmail.labels"
    ),
    "carddav": "https://www.googleapis.com/auth/carddav",
    "caldav": "https://www.googleapis.com/auth/calendar",
}
GOOGLE_WORKSPACE_ADMIN_SCOPES = tuple(
    dict.fromkeys(scope for scopes in GOOGLE_WORKSPACE_SCOPES.values() for scope in scopes.split())
)

MICROSOFT_APP_ENDPOINTS = {
    endpoint_type: dict(endpoint)
    for endpoint_type, endpoint in PROVIDER_PRESETS["microsoft"]["endpoints"].items()
}
MICROSOFT_APP_SCOPES = {
    "imap": "https://outlook.office365.com/.default",
    "graph": "https://graph.microsoft.com/.default",
    "graph_settings": "https://graph.microsoft.com/.default",
}

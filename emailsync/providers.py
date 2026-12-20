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


def _imap_preset(
    preset_id, label, group, host, hint, *, port=993, security="ssl", insecure_tls=False, options=None
):
    fields = {"host": host, "port": port, "security": security}
    if insecure_tls:
        fields["insecure_tls"] = True
    preset = {"id": preset_id, "label": label, "group": group, "fields": fields, "hint": hint}
    if options:
        preset["options"] = options
    return preset


def _url_preset(preset_id, label, group, url, hint):
    return {
        "id": preset_id,
        "label": label,
        "group": group,
        "fields": {"url": url},
        "hint": hint,
    }


ENDPOINT_PRESETS: dict[str, list[dict]] = {
    "imap": [
        _imap_preset(
            "gmail",
            "Gmail",
            "Google",
            "imap.gmail.com",
            "Use the Gmail source type or a saved Google account for labels and OAuth",
        ),
        _imap_preset(
            "outlook",
            "Outlook.com / Microsoft 365",
            "Microsoft",
            "outlook.office365.com",
            "Needs a saved Microsoft account; passwords are not accepted",
        ),
        _imap_preset(
            "icloud",
            "iCloud",
            "Apple",
            "imap.mail.me.com",
            "Use an app-specific password from account.apple.com",
        ),
        _imap_preset("yahoo", "Yahoo", "Yahoo", "imap.mail.yahoo.com", "Use an app password"),
        _imap_preset("aol", "AOL", "AOL", "imap.aol.com", "Use an app password"),
        _imap_preset("fastmail", "Fastmail", "Fastmail", "imap.fastmail.com", "Use an app password"),
        _imap_preset(
            "zoho-personal-com",
            "Zoho Mail personal (zoho.com)",
            "Zoho",
            "imap.zoho.com",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "zoho-custom-domain-com",
            "Zoho Mail custom domain (zoho.com)",
            "Zoho",
            "imappro.zoho.com",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "zoho-personal-eu",
            "Zoho Mail personal (zoho.eu)",
            "Zoho",
            "imap.zoho.eu",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "zoho-custom-domain-eu",
            "Zoho Mail custom domain (zoho.eu)",
            "Zoho",
            "imappro.zoho.eu",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "zoho-personal-in",
            "Zoho Mail personal (zoho.in)",
            "Zoho",
            "imap.zoho.in",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "zoho-custom-domain-in",
            "Zoho Mail custom domain (zoho.in)",
            "Zoho",
            "imappro.zoho.in",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "zoho-personal-com-au",
            "Zoho Mail personal (zoho.com.au)",
            "Zoho",
            "imap.zoho.com.au",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "zoho-custom-domain-com-au",
            "Zoho Mail custom domain (zoho.com.au)",
            "Zoho",
            "imappro.zoho.com.au",
            "Turn on IMAP in Zoho Mail settings, and use the server Zoho shows if it differs",
        ),
        _imap_preset(
            "gmx-net",
            "GMX (.net, .de, .at, .ch)",
            "GMX",
            "imap.gmx.net",
            "Turn on IMAP in GMX settings",
        ),
        _imap_preset(
            "gmx-com",
            "GMX (.com, .co.uk, .fr, .es)",
            "GMX",
            "imap.gmx.com",
            "Turn on IMAP in GMX settings",
        ),
        _imap_preset("webde", "WEB.DE", "WEB.DE", "imap.web.de", "Turn on IMAP in WEB.DE settings"),
        _imap_preset(
            "proton-bridge",
            "Proton Mail Bridge",
            "Proton",
            "127.0.0.1",
            "Use the Bridge password; in Docker, the container must be able to reach Bridge (see Providers guide)",
            port=1143,
            security="starttls",
            insecure_tls=True,
            options={"proton_bridge_layout": True},
        ),
    ],
    "jmap": [
        _url_preset(
            "stalwart",
            "Stalwart",
            "Stalwart",
            "https://mail.example.com",
            "Replace the host with your server",
        ),
        _url_preset(
            "fastmail",
            "Fastmail",
            "Fastmail",
            "https://api.fastmail.com",
            "Put an API token in Access token",
        ),
    ],
    "carddav": [
        _url_preset(
            "stalwart",
            "Stalwart",
            "Stalwart",
            "https://dav.example.com/dav/card/",
            "Replace the host with your server",
        ),
        _url_preset(
            "icloud",
            "iCloud",
            "Apple",
            "https://contacts.icloud.com/",
            "Use an app-specific password",
        ),
        _url_preset(
            "fastmail",
            "Fastmail",
            "Fastmail",
            "https://carddav.fastmail.com/",
            "Use an app password",
        ),
        _url_preset(
            "yahoo",
            "Yahoo",
            "Yahoo",
            "https://carddav.address.yahoo.com/",
            "Yahoo contacts sync is unreliable",
        ),
        _url_preset(
            "zoho-com",
            "Zoho (zoho.com)",
            "Zoho",
            "https://contacts.zoho.com/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "zoho-eu",
            "Zoho (zoho.eu)",
            "Zoho",
            "https://contacts.zoho.eu/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "zoho-in",
            "Zoho (zoho.in)",
            "Zoho",
            "https://contacts.zoho.in/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "zoho-com-au",
            "Zoho (zoho.com.au)",
            "Zoho",
            "https://contacts.zoho.com.au/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "gmx-net",
            "GMX (.net)",
            "GMX",
            "https://carddav.gmx.net/",
            "Use the host for your GMX account domain",
        ),
        _url_preset(
            "gmx-com",
            "GMX (.com)",
            "GMX",
            "https://carddav.gmx.com/",
            "Use the host for your GMX account domain",
        ),
        _url_preset("webde", "WEB.DE", "WEB.DE", "https://carddav.web.de/", "Use your WEB.DE credentials"),
    ],
    "caldav": [
        _url_preset(
            "stalwart",
            "Stalwart",
            "Stalwart",
            "https://dav.example.com/dav/cal/",
            "Replace the host with your server",
        ),
        _url_preset(
            "icloud",
            "iCloud",
            "Apple",
            "https://caldav.icloud.com/",
            "Use an app-specific password",
        ),
        _url_preset(
            "fastmail",
            "Fastmail",
            "Fastmail",
            "https://caldav.fastmail.com/",
            "Use an app password",
        ),
        _url_preset(
            "yahoo-aol",
            "Yahoo / AOL",
            "Yahoo / AOL",
            "https://caldav.calendar.yahoo.com/",
            "AOL uses Yahoo's CalDAV service",
        ),
        _url_preset(
            "zoho-com",
            "Zoho (zoho.com)",
            "Zoho",
            "https://calendar.zoho.com/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "zoho-eu",
            "Zoho (zoho.eu)",
            "Zoho",
            "https://calendar.zoho.eu/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "zoho-in",
            "Zoho (zoho.in)",
            "Zoho",
            "https://calendar.zoho.in/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "zoho-com-au",
            "Zoho (zoho.com.au)",
            "Zoho",
            "https://calendar.zoho.com.au/",
            "Use the service URL for your Zoho data centre",
        ),
        _url_preset(
            "gmx-net",
            "GMX (.net)",
            "GMX",
            "https://caldav.gmx.net/",
            "Use the host for your GMX account domain",
        ),
        _url_preset(
            "gmx-com",
            "GMX (.com)",
            "GMX",
            "https://caldav.gmx.com/",
            "Use the host for your GMX account domain",
        ),
        _url_preset("webde", "WEB.DE", "WEB.DE", "https://caldav.web.de/", "Use your WEB.DE credentials"),
    ],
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

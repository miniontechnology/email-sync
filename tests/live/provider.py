"""Provider endpoint and IMAP connection helpers shared by the seeder and live tests."""

import secrets
import ssl
from contextlib import contextmanager
from pathlib import Path

from imapclient import IMAPClient

from emailsync.accounts import resolve_endpoint
from emailsync.config import Settings
from emailsync.connectors.imap import ssl_context
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.oauth import TokenManager
from emailsync.options import Endpoint
from emailsync.providers import PROVIDER_PRESETS
from tests.live.accounts import LiveAccounts

GMAIL_IMAP_HOST = "imap.gmail.com"
GMAIL_IMAP_PORT = 993


def save_gmail_oauth_account(store: Store, secretbox: SecretBox, accounts: LiveAccounts) -> int:
    config = {
        "type": "google",
        "url": "",
        "host": "",
        "port": 0,
        "security": "ssl",
        "username": accounts.gmail_user,
        "insecure_tls": False,
        "auth_method": "oauth",
        "issuer_url": "https://accounts.google.com",
        "client_id": accounts.gmail_client_id,
        "client_registered": False,
        "scopes": list(PROVIDER_PRESETS["google"]["scopes"]),
    }
    secret = {
        "refresh_token": accounts.gmail_refresh_token,
        "client_secret": accounts.gmail_client_secret,
    }
    return store.create_account("Live Gmail OAuth", config, secretbox.encrypt(secret))


@contextmanager
def gmail_endpoint(accounts: LiveAccounts, work_dir: Path, endpoint_type: str = "gmail"):
    if not accounts.gmail_user:
        raise ValueError("EMAILSYNC_LIVE_GMAIL_USER is required.")
    if accounts.gmail_oauth_ready:
        work_dir = work_dir / "gmail-oauth"
        work_dir.mkdir(parents=True, exist_ok=True)
        settings = Settings(work_dir, secrets.token_urlsafe(32), 1, True, "WARNING")
        store = Store(settings.db_path)
        secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
        account_id = save_gmail_oauth_account(store, secretbox, accounts)
        account = store.get_account(account_id)
        account["secrets"] = secretbox.decrypt(account.get("secrets_enc"))
        token_manager = TokenManager(store, secretbox)
        endpoint = resolve_endpoint(
            Endpoint(endpoint_type, account_id=account_id),
            {account_id: account},
            token_manager,
        )
        yield endpoint
        return
    if not accounts.gmail_app_password:
        raise ValueError(
            "Configure Gmail OAuth client/refresh-token credentials or EMAILSYNC_LIVE_GMAIL_APP_PASSWORD."
        )
    yield Endpoint(
        endpoint_type,
        host=GMAIL_IMAP_HOST,
        port=GMAIL_IMAP_PORT,
        security="ssl",
        username=accounts.gmail_user,
        password=accounts.gmail_app_password,
    )


def _loopback(host: str) -> bool:
    import ipaddress

    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def proton_endpoint(accounts: LiveAccounts) -> Endpoint:
    if not accounts.proton_user or not accounts.proton_bridge_password:
        raise ValueError("Proton Bridge credentials are not configured.")
    if not _loopback(accounts.proton_bridge_host):
        raise ValueError("Unverified Proton Bridge TLS is permitted only for loopback hosts.")
    return Endpoint(
        "imap",
        host=accounts.proton_bridge_host,
        port=accounts.proton_bridge_port,
        security="starttls",
        username=accounts.proton_user,
        password=accounts.proton_bridge_password,
        insecure_tls=True,
    )


@contextmanager
def imap_client(provider: str, accounts: LiveAccounts, work_dir: Path, endpoint: Endpoint | None = None):
    if provider == "gmail":
        with gmail_endpoint(accounts, work_dir) as endpoint:
            client = IMAPClient(
                endpoint.host,
                port=endpoint.effective_port(),
                ssl=endpoint.security == "ssl",
                ssl_context=ssl_context(endpoint.insecure_tls),
                timeout=120,
            )
            try:
                if endpoint.token_provider is not None:
                    client.oauth2_login(endpoint.username, endpoint.token_provider.token(), mech="XOAUTH2")
                else:
                    client.login(endpoint.username, endpoint.password)
                yield client
            finally:
                try:
                    client.logout()
                except Exception:
                    client.shutdown()
        return

    if provider == "proton":
        endpoint = proton_endpoint(accounts)
    elif provider == "imap":
        endpoint = endpoint or Endpoint(
            "imap",
            host=accounts.imap_host,
            port=accounts.imap_port,
            security=accounts.imap_security,
            username=accounts.imap_user,
            password=accounts.imap_password,
            insecure_tls=False,
        )
        if not _loopback(endpoint.host):
            raise ValueError("Generic IMAP seeding is restricted to loopback hosts.")
    else:
        raise ValueError(f"Unknown provider {provider!r}.")

    client = IMAPClient(
        endpoint.host,
        port=endpoint.effective_port(),
        ssl=endpoint.security == "ssl",
        ssl_context=ssl_context(endpoint.insecure_tls),
        timeout=120,
    )
    try:
        if endpoint.security == "starttls":
            context = (
                ssl_context(endpoint.insecure_tls) if endpoint.insecure_tls else ssl.create_default_context()
            )
            client.starttls(ssl_context=context)
        client.login(endpoint.username, endpoint.password)
        yield client
    finally:
        try:
            client.logout()
        except Exception:
            client.shutdown()

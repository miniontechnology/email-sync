"""Live-test account configuration loaded from the environment or a local env file."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

LIVE_ENV_PATH = Path(__file__).with_name(".env.live")


@dataclass(frozen=True)
class LiveAccounts:
    gmail_user: str = ""
    gmail_client_id: str = ""
    gmail_client_secret: str = ""
    gmail_refresh_token: str = ""
    gmail_app_password: str = ""
    proton_user: str = ""
    proton_bridge_password: str = ""
    proton_bridge_host: str = "127.0.0.1"
    proton_bridge_port: int = 1143
    imap_host: str = "127.0.0.1"
    imap_port: int = 3143
    imap_user: str = "alice"
    imap_password: str = "sourcepass"
    imap_security: str = "none"

    @property
    def gmail_oauth_ready(self) -> bool:
        return bool(self.gmail_client_id and self.gmail_client_secret and self.gmail_refresh_token)

    @property
    def gmail_ready(self) -> bool:
        return bool(self.gmail_user and (self.gmail_oauth_ready or self.gmail_app_password))

    @property
    def proton_ready(self) -> bool:
        return bool(self.proton_user and self.proton_bridge_password)


def _read_env_file(path: Path) -> dict[str, str]:
    values = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load_accounts(
    environ: Mapping[str, str] | None = None,
    env_path: Path = LIVE_ENV_PATH,
) -> LiveAccounts:
    """Load live credentials, preferring the process environment over the optional env file."""
    values = _read_env_file(env_path)
    values.update(os.environ if environ is None else environ)
    return LiveAccounts(
        gmail_user=values.get("EMAILSYNC_LIVE_GMAIL_USER", ""),
        gmail_client_id=values.get("EMAILSYNC_LIVE_GMAIL_CLIENT_ID", ""),
        gmail_client_secret=values.get("EMAILSYNC_LIVE_GMAIL_CLIENT_SECRET", ""),
        gmail_refresh_token=values.get("EMAILSYNC_LIVE_GMAIL_REFRESH_TOKEN", ""),
        gmail_app_password=values.get("EMAILSYNC_LIVE_GMAIL_APP_PASSWORD", ""),
        proton_user=values.get("EMAILSYNC_LIVE_PROTON_USER", ""),
        proton_bridge_password=values.get("EMAILSYNC_LIVE_PROTON_BRIDGE_PASSWORD", ""),
        proton_bridge_host=values.get("EMAILSYNC_LIVE_PROTON_BRIDGE_HOST", "127.0.0.1"),
        proton_bridge_port=int(values.get("EMAILSYNC_LIVE_PROTON_BRIDGE_PORT", "1143")),
        imap_host=values.get("EMAILSYNC_LIVE_IMAP_HOST", "127.0.0.1"),
        imap_port=int(values.get("EMAILSYNC_LIVE_IMAP_PORT", "3143")),
        imap_user=values.get("EMAILSYNC_LIVE_IMAP_USER", "alice"),
        imap_password=values.get("EMAILSYNC_LIVE_IMAP_PASSWORD", "sourcepass"),
        imap_security=values.get("EMAILSYNC_LIVE_IMAP_SECURITY", "none"),
    )

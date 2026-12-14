"""Shared connection and error handling for Exchange Web Services."""

from urllib.parse import urlsplit

from exchangelib import (
    BASIC,
    DELEGATE,
    IMPERSONATION,
    NTLM,
    Account,
    Configuration,
    Credentials,
)
from exchangelib.errors import (
    ErrorAccessDenied,
    ErrorImpersonateUserDenied,
    ErrorItemNotFound,
    ErrorNonExistentMailbox,
    ErrorServerBusy,
    ErrorTimeoutExpired,
    TransportError,
    UnauthorizedError,
)
from exchangelib.protocol import BaseProtocol, FailFast, NoVerifyHTTPAdapter, Protocol
from requests import ConnectionError as RequestsConnectionError
from requests import Timeout as RequestsTimeout

from emailsync.errors import AuthError, PermanentError, TransientError

_AUTH_TYPES = {"ntlm": NTLM, "basic": BASIC}
_ACCESS_TYPES = {"delegate": DELEGATE, "impersonation": IMPERSONATION}


def map_ews_error(exc):
    if isinstance(exc, ErrorImpersonateUserDenied):
        return AuthError(
            "EWS impersonation was denied; assign the ApplicationImpersonation role to the admin account."
        )
    if isinstance(exc, UnauthorizedError):
        return AuthError("EWS authentication failed; check the username and password.")
    if isinstance(exc, ErrorNonExistentMailbox):
        return PermanentError("The requested EWS mailbox does not exist.")
    if isinstance(exc, ErrorAccessDenied):
        return AuthError("EWS access was denied; check the mailbox permissions.")
    if isinstance(
        exc,
        (ErrorServerBusy, ErrorTimeoutExpired, TransportError, RequestsConnectionError, RequestsTimeout),
    ):
        return TransientError(f"Temporary EWS connection error: {exc}")
    return None


def call_ews(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except ErrorItemNotFound:
        raise
    except Exception as exc:
        mapped = map_ews_error(exc)
        if mapped is None:
            raise
        raise mapped from exc


def make_ews_account(endpoint):
    parsed = urlsplit(endpoint.url or "")
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.path:
        raise PermanentError("Enter the full EWS URL, including /EWS/Exchange.asmx.")
    auth_type = _AUTH_TYPES.get((endpoint.ews_auth or "ntlm").lower())
    if auth_type is None:
        raise PermanentError("EWS authentication must be NTLM or Basic.")
    access_type = DELEGATE
    if endpoint.ews_access_type:
        access_type = _ACCESS_TYPES.get(endpoint.ews_access_type)
        if access_type is None:
            raise PermanentError("Unsupported EWS mailbox access type.")
    login = endpoint.login_username or endpoint.username
    if endpoint.ews_access_type and not endpoint.act_as:
        raise PermanentError("Enter the mailbox address to act as for EWS admin access.")
    mailbox = endpoint.act_as or (endpoint.username if "@" in endpoint.username else "")
    if not login or not endpoint.password:
        raise AuthError("EWS username and password are required.")
    if not mailbox:
        raise PermanentError("Enter a mailbox address or use an email address as the EWS username.")
    if endpoint.insecure_tls:
        # exchangelib's adapter class is process-global; insecure TLS affects all EWS connections in this process.
        BaseProtocol.HTTP_ADAPTER_CLS = NoVerifyHTTPAdapter
    credentials = Credentials(username=login, password=endpoint.password)
    config = Configuration(
        service_endpoint=endpoint.url,
        credentials=credentials,
        auth_type=auth_type,
        retry_policy=FailFast(),
    )
    try:
        cached_protocol, _cached_at = Protocol[config]
    except KeyError:
        pass
    else:
        if isinstance(cached_protocol, Exception) or cached_protocol.auth_type != auth_type:
            del Protocol[config]
    return Account(
        primary_smtp_address=mailbox,
        config=config,
        autodiscover=False,
        access_type=access_type,
    )

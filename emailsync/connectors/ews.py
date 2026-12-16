"""Shared connection and error handling for Exchange Web Services."""

import math
import threading
from urllib.parse import urlsplit

from exchangelib import (
    BASIC,
    DELEGATE,
    IMPERSONATION,
    NTLM,
    Account,
    Configuration,
    Credentials,
    ExtendedProperty,
    Message,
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
from exchangelib.fields import InvalidField
from exchangelib.protocol import BaseProtocol, FailFast, Protocol
from requests import ConnectionError as RequestsConnectionError
from requests import Timeout as RequestsTimeout
from requests.adapters import HTTPAdapter

from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError

_AUTH_TYPES = {"ntlm": NTLM, "basic": BASIC}
_ACCESS_TYPES = {"delegate": DELEGATE, "impersonation": IMPERSONATION}
_insecure_origins: set[tuple[str, str, int]] = set()
_insecure_origins_lock = threading.Lock()
_ews_protocol_refcounts = {}
_ews_protocol_refcounts_lock = threading.Lock()


class EwsFlagStatus(ExtendedProperty):
    property_tag = 0x1090
    property_type = "Integer"


class EwsMessageFlags(ExtendedProperty):
    property_tag = 0x0E07
    property_type = "Integer"


class EwsDeliveryTime(ExtendedProperty):
    property_tag = 0x0E06
    property_type = "SystemTime"


class EwsLastVerbExecuted(ExtendedProperty):
    property_tag = 0x1081
    property_type = "Integer"


for _field_name, _field in (
    ("ews_flag_status", EwsFlagStatus),
    ("ews_message_flags", EwsMessageFlags),
    ("ews_delivery_time", EwsDeliveryTime),
    ("ews_last_verb_executed", EwsLastVerbExecuted),
):
    try:
        Message.get_field_by_fieldname(_field_name)
    except InvalidField:
        Message.register(_field_name, _field)


def _origin(url):
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if not host or scheme not in ("http", "https"):
            return None
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, host, port


def _set_insecure_origin(origin, insecure):
    with _insecure_origins_lock:
        if insecure:
            _insecure_origins.add(origin)
        else:
            _insecure_origins.discard(origin)


class _EwsHTTPAdapter(HTTPAdapter):
    def send(self, request, **kwargs):
        origin = _origin(request.url)
        if origin is not None:
            with _insecure_origins_lock:
                insecure = origin in _insecure_origins
            if insecure:
                kwargs["verify"] = False
        return super().send(request, **kwargs)


BaseProtocol.HTTP_ADAPTER_CLS = _EwsHTTPAdapter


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
    if isinstance(exc, ErrorServerBusy):
        try:
            back_off = float(exc.back_off)
        except (TypeError, ValueError):
            back_off = None
        if back_off is not None and (back_off <= 0 or not math.isfinite(back_off)):
            back_off = None
        return ThrottledError(f"Exchange server busy: {exc}", back_off)
    if isinstance(exc, (ErrorTimeoutExpired, TransportError, RequestsConnectionError, RequestsTimeout)):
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
    origin = _origin(endpoint.url or "")
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.path or origin is None:
        raise PermanentError("Enter the full EWS URL, including /EWS/Exchange.asmx.")
    auth_type = _AUTH_TYPES.get((endpoint.ews_auth or "ntlm").lower())
    if auth_type is None:
        raise PermanentError("EWS authentication must be NTLM or Basic.")
    access_type = DELEGATE
    if endpoint.ews_access_type:
        access_type = _ACCESS_TYPES.get(endpoint.ews_access_type)
        if access_type is None:
            raise PermanentError("Unsupported EWS mailbox access type.")
    _set_insecure_origin(origin, bool(endpoint.insecure_tls))
    login = endpoint.login_username or endpoint.username
    if endpoint.ews_access_type and not endpoint.act_as:
        raise PermanentError("Enter the mailbox address to act as for EWS admin access.")
    mailbox = endpoint.act_as or (endpoint.username if "@" in endpoint.username else "")
    if not login or not endpoint.password:
        raise AuthError("EWS username and password are required.")
    if not mailbox:
        raise PermanentError("Enter a mailbox address or use an email address as the EWS username.")
    credentials = Credentials(username=login, password=endpoint.password)
    config = Configuration(
        service_endpoint=endpoint.url,
        credentials=credentials,
        auth_type=auth_type,
        retry_policy=FailFast(),
    )
    cache_key = (config.service_endpoint, config.credentials)
    with _ews_protocol_refcounts_lock:
        with Protocol._protocol_cache_lock:
            try:
                cached_protocol, _cached_at = Protocol[config]
            except KeyError:
                pass
            else:
                if isinstance(cached_protocol, Exception) or cached_protocol.auth_type != auth_type:
                    try:
                        del Protocol[config]
                    except KeyError:
                        pass
        _ews_protocol_refcounts[cache_key] = _ews_protocol_refcounts.get(cache_key, 0) + 1
    try:
        account = Account(
            primary_smtp_address=mailbox,
            config=config,
            autodiscover=False,
            access_type=access_type,
        )
    except Exception:
        with _ews_protocol_refcounts_lock:
            users = _ews_protocol_refcounts.get(cache_key, 0) - 1
            if users > 0:
                _ews_protocol_refcounts[cache_key] = users
            else:
                _ews_protocol_refcounts.pop(cache_key, None)
                _evict_protocol(cache_key)
        raise
    return account


def _evict_protocol(cache_key, expected=None):
    with Protocol._protocol_cache_lock:
        try:
            cached_protocol, _cached_at = Protocol._protocol_cache[cache_key]
        except KeyError:
            cached_protocol = None
        if expected is not None and cached_protocol is not expected:
            expected.close()
            return
        if cached_protocol is not None:
            Protocol._protocol_cache.pop(cache_key, None)
            if not isinstance(cached_protocol, Exception):
                cached_protocol.close()
        elif expected is not None:
            expected.close()


def release_ews_account(account):
    if account is None:
        return
    with _ews_protocol_refcounts_lock:
        if getattr(account, "_emailsync_ews_released", False):
            return
        protocol = account.protocol
        cache_key = (protocol.service_endpoint, protocol.credentials)
        account._emailsync_ews_released = True
        users = _ews_protocol_refcounts.get(cache_key, 0)
        if users <= 0:
            return
        if users > 1:
            _ews_protocol_refcounts[cache_key] = users - 1
            return
        del _ews_protocol_refcounts[cache_key]
        _evict_protocol(cache_key, expected=protocol)

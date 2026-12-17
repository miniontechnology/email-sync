"""OAuth authorization-code flows and refreshable bearer tokens."""

import base64
import hashlib
import inspect
import json
import os
import secrets
import threading
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from emailsync.errors import (
    AuthError,
    PermanentError,
    ReauthRequired,
    ThrottledError,
    TransientError,
    retry_after_seconds,
)
from emailsync.providers import (
    GOOGLE_WORKSPACE_ADMIN_SCOPES,
    PROVIDER_PRESETS,
)

DEFAULT_SCOPES = ("openid", "offline_access", "email", "profile")
MIGRATION_SCOPES = (
    "openid",
    "offline_access",
    "urn:ietf:params:oauth:scope:mail",
    "urn:ietf:params:oauth:scope:contacts",
    "urn:ietf:params:oauth:scope:calendars",
)
PENDING_TTL = 15 * 60
GOOGLE_SERVICE_ACCOUNT_TOKEN_URL = "https://oauth2.googleapis.com/token"
MICROSOFT_APP_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"


def _base64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _service_account_assertion(key_info, subject, scope, now):
    try:
        private_key = serialization.load_pem_private_key(
            str(key_info.get("private_key") or "").encode(),
            password=None,
        )
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise PermanentError("Saved Google Workspace service-account key is invalid.") from None
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise PermanentError("Saved Google Workspace service-account key is not an RSA key.")

    header = {"alg": "RS256", "typ": "JWT", "kid": key_info.get("private_key_id", "")}
    issued_at = int(now)
    claims = {
        "iss": key_info.get("client_email", ""),
        "sub": subject,
        "scope": scope,
        "aud": GOOGLE_SERVICE_ACCOUNT_TOKEN_URL,
        "iat": issued_at,
        "exp": issued_at + 3600,
    }
    encoded_header = _base64url(json.dumps(header, separators=(",", ":")).encode())
    encoded_claims = _base64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{encoded_header}.{encoded_claims}"
    signature = private_key.sign(
        signing_input.encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return f"{signing_input}.{_base64url(signature)}"


def microsoft_client_assertion(tenant, client_id, cert_pem, key_pem, now=None):
    try:
        certificate_data = cert_pem.encode() if isinstance(cert_pem, str) else bytes(cert_pem)
        private_key_data = key_pem.encode() if isinstance(key_pem, str) else bytes(key_pem)
        certificate = x509.load_pem_x509_certificate(certificate_data)
        private_key = serialization.load_pem_private_key(private_key_data, password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise PermanentError("Saved Microsoft app certificate or private key is invalid.") from None
    if not isinstance(private_key, rsa.RSAPrivateKey) or private_key.key_size < 2048:
        raise PermanentError("Saved Microsoft app private key must be RSA with at least 2048 bits.")
    try:
        public_key = certificate.public_key()
    except UnsupportedAlgorithm:
        raise PermanentError("Saved Microsoft app certificate public key algorithm is unsupported.") from None
    if not isinstance(public_key, rsa.RSAPublicKey) or (
        public_key.public_numbers() != private_key.public_key().public_numbers()
    ):
        raise PermanentError("Saved Microsoft app certificate does not match its private key.")

    if now is None:
        issued_at = int(time.time())
    elif hasattr(now, "timestamp"):
        issued_at = int(now.timestamp())
    else:
        issued_at = int(now)
    token_url = MICROSOFT_APP_TOKEN_URL.format(tenant=tenant)
    header = {
        "alg": "PS256",
        "typ": "JWT",
        "x5t#S256": _base64url(certificate.fingerprint(hashes.SHA256())),
    }
    claims = {
        "aud": token_url,
        "iss": client_id,
        "sub": client_id,
        "jti": str(uuid.uuid4()),
        "nbf": issued_at,
        "iat": issued_at,
        "exp": issued_at + 600,
    }
    encoded_header = _base64url(json.dumps(header, separators=(",", ":")).encode())
    encoded_claims = _base64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{encoded_header}.{encoded_claims}"
    signature = private_key.sign(
        signing_input.encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
        hashes.SHA256(),
    )
    return f"{signing_input}.{_base64url(signature)}"


def _rebase(url, base):
    source, target = urlsplit(url), urlsplit(base)
    return urlunsplit((target.scheme, target.netloc, source.path, source.query, source.fragment))


def _request_error(response, context):
    if response.status_code == 429:
        raise ThrottledError(
            f"{context} returned HTTP {response.status_code}",
            retry_after_seconds(response.headers.get("Retry-After")),
        )
    if response.status_code == 503:
        retry_after = retry_after_seconds(response.headers.get("Retry-After"))
        if retry_after is not None:
            raise ThrottledError(f"{context} returned HTTP {response.status_code}", retry_after)
    if response.status_code >= 500:
        raise TransientError(f"{context} returned HTTP {response.status_code}")
    if response.status_code in (401, 403):
        raise AuthError(f"{context} returned HTTP {response.status_code}")
    if response.status_code >= 400:
        try:
            payload = response.json()
            detail = payload.get("error_description") or payload.get("error") or response.text
        except ValueError:
            detail = response.text
        raise PermanentError(f"{context}: {detail}")


def _metadata_url(url, oidc=False):
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if oidc:
        return url.rstrip("/") + "/.well-known/openid-configuration"
    return urlunsplit(
        (parsed.scheme, parsed.netloc, "/.well-known/oauth-authorization-server" + path, "", "")
    )


def discover(url_or_issuer, insecure_tls=False, rebase_to=None, transport=None, oidc_only=False):
    """Discover OAuth metadata, preserving its advertised issuer for validation."""
    issuer_url = url_or_issuer.rstrip("/")
    try:
        with httpx.Client(
            verify=not insecure_tls, follow_redirects=True, timeout=30, transport=transport
        ) as client:
            metadata_url = _metadata_url(issuer_url, oidc=True) if oidc_only else _metadata_url(issuer_url)
            response = client.get(metadata_url)
            if not oidc_only and response.status_code == 404:
                response = client.get(_metadata_url(issuer_url, oidc=True))
            _request_error(response, "OAuth metadata discovery")
            metadata = response.json()
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        raise TransientError(f"OAuth metadata discovery failed: {exc}") from exc
    except ValueError as exc:
        raise PermanentError("OAuth metadata endpoint returned invalid JSON") from exc
    if not isinstance(metadata, dict) or not metadata.get("issuer"):
        raise PermanentError("OAuth metadata is missing an issuer")
    if rebase_to:
        configured_host = (urlsplit(rebase_to).hostname or "").casefold()
        advertised_host = (urlsplit(metadata["issuer"]).hostname or "").casefold()
        if configured_host and advertised_host and configured_host != advertised_host:
            for key in (
                "authorization_endpoint",
                "token_endpoint",
                "registration_endpoint",
                "userinfo_endpoint",
                "device_authorization_endpoint",
            ):
                if metadata.get(key):
                    metadata[key] = _rebase(metadata[key], rebase_to)
    return metadata


def register_client(metadata, redirect_uri, insecure_tls=False, transport=None, scopes=None):
    endpoint = metadata.get("registration_endpoint")
    if not endpoint:
        raise PermanentError("This server doesn't support automatic registration; enter a client ID")
    payload = {
        "client_name": "email-sync",
        "redirect_uris": [redirect_uri],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if scopes:
        payload["scope"] = " ".join(scopes)
    try:
        with httpx.Client(
            verify=not insecure_tls, follow_redirects=True, timeout=30, transport=transport
        ) as client:
            response = client.post(endpoint, json=payload)
            _request_error(response, "OAuth client registration")
            result = response.json()
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        raise TransientError(f"OAuth client registration failed: {exc}") from exc
    except ValueError as exc:
        raise PermanentError("OAuth registration endpoint returned invalid JSON") from exc
    if not result.get("client_id"):
        raise PermanentError("OAuth registration response did not include a client ID")
    return result


def default_scopes(metadata):
    supported = metadata.get("scopes_supported")
    if not isinstance(supported, list):
        return list(DEFAULT_SCOPES)
    scopes = [scope for scope in MIGRATION_SCOPES if scope in supported]
    if not scopes:
        scopes = [scope for scope in DEFAULT_SCOPES if scope in supported]
    if not scopes:
        raise PermanentError("The server lists no usable scopes; enter scopes on the account.")
    return scopes


def _oauth_post(url, data, config, client_secret, *, insecure_tls=False, refresh=False, transport=None):
    methods = config.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    auth = None
    if client_secret and "client_secret_basic" in methods:
        auth = (data.get("client_id") or config.get("client_id", ""), client_secret)
        data = {key: value for key, value in data.items() if key not in ("client_id", "client_secret")}
    elif client_secret and "client_secret_post" in methods:
        data = {**data, "client_secret": client_secret}
    try:
        with httpx.Client(
            verify=not insecure_tls, follow_redirects=True, timeout=30, transport=transport
        ) as client:
            response = client.post(url, data=data, auth=auth)
            if refresh and response.status_code == 400:
                try:
                    if response.json().get("error") == "invalid_grant":
                        return {"error": "invalid_grant"}
                except ValueError:
                    pass
            _request_error(response, "OAuth token endpoint")
            return response.json()
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        raise TransientError(f"OAuth token request failed: {exc}") from exc
    except ValueError as exc:
        raise PermanentError("OAuth token endpoint returned invalid JSON") from exc


def _query_params(value):
    if "://" in value:
        query = urlsplit(value).query
    else:
        query = value.lstrip("?")
    return {key: values[-1] for key, values in parse_qs(query, keep_blank_values=True).items()}


def _id_token_email(value):
    try:
        payload = value.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        email = claims.get("email")
        if isinstance(email, str) and email:
            return email
        username = claims.get("preferred_username", "")
        return username if isinstance(username, str) and "@" in username else ""
    except (IndexError, ValueError, TypeError):
        return ""


class OAuthService:
    def __init__(self, store, secretbox, redirect_uri=None, transport=None):
        self.store = store
        self.secretbox = secretbox
        self.transport = transport
        self.redirect_uri = redirect_uri or os.environ.get(
            "EMAIL_SYNC_OAUTH_REDIRECT_URI", "http://127.0.0.1:8080/oauth/callback"
        )
        self.pending = {}
        self.lock = threading.Lock()

    def _account(self, account_id):
        account = self.store.get_account(account_id)
        if not account:
            raise PermanentError(f"Saved account {account_id} was not found.")
        account["secrets"] = self.secretbox.decrypt(account.get("secrets_enc"))
        return account

    def _save(self, account):
        self.store.update_account_config(account["id"], account["name"], account["config"])
        self.store.update_account_secrets(
            account["id"],
            self.secretbox.encrypt(account["secrets"]) if account["secrets"] else None,
        )

    def start(self, account):
        if isinstance(account, dict):
            account_id = account.get("id")
        else:
            account_id = getattr(account, "id", account)
        if account_id is None:
            raise PermanentError("Saved account was not found.")
        account = self._account(account_id)
        config, secret = account["config"], account["secrets"]
        if config.get("auth_method") != "oauth":
            raise PermanentError("Select OAuth as the account authentication method first.")
        preset = PROVIDER_PRESETS.get(config.get("type"))
        if preset and not config.get("client_id"):
            raise PermanentError(preset["client_required"])
        changed = False
        if preset and preset.get("token_scopes") and config.get("scopes") != preset["scopes"]:
            config["scopes"] = preset["scopes"]
            changed = True
        issuer_url = config.get("issuer_url") or config.get("url") or ""
        metadata = discover(
            issuer_url,
            bool(config.get("insecure_tls")),
            rebase_to=None if config.get("issuer_url") else config.get("url"),
            transport=self.transport,
            oidc_only=bool(preset and preset.get("oidc_discovery")),
        )
        scopes = str(config.get("scopes") or "").split()
        if preset:
            scope_set = set(scopes)
            if any(scope_set == set(legacy.split()) for legacy in preset.get("legacy_scopes", [])):
                scopes = preset["scopes"].split()
                config["scopes"] = " ".join(scopes)
                changed = True
        if not scopes:
            scopes = preset["scopes"].split() if preset else default_scopes(metadata)
            config["scopes"] = " ".join(scopes)
            changed = True
        if not config.get("client_id"):
            registration = register_client(
                metadata,
                self.redirect_uri,
                bool(config.get("insecure_tls")),
                transport=self.transport,
                scopes=scopes,
            )
            config["client_id"] = registration["client_id"]
            config["client_registered"] = True
            if registration.get("client_secret"):
                secret["client_secret"] = registration["client_secret"]
            changed = True
        if changed:
            self._save(account)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        state = secrets.token_urlsafe(32)
        expires = time.time() + PENDING_TTL
        with self.lock:
            self.pending = {key: flow for key, flow in self.pending.items() if flow["expires"] > time.time()}
            self.pending[state] = {
                "account_id": account_id,
                "metadata": metadata,
                "verifier": verifier,
                "expires": expires,
                "scopes": scopes,
                "redirect_uri": self.redirect_uri,
            }
        query_params = {
            "response_type": "code",
            "client_id": config["client_id"],
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if preset:
            query_params.update(preset["auth_params"])
        query = urlencode(query_params)
        return (
            metadata["authorization_endpoint"]
            + ("&" if "?" in metadata["authorization_endpoint"] else "?")
            + query
        )

    def complete(self, callback_url_or_query):
        params = _query_params(callback_url_or_query)
        state = params.get("state", "")
        with self.lock:
            flow = self.pending.pop(state, None)
        if not flow:
            raise PermanentError("OAuth sign-in state is unknown, expired, or already used.")
        if flow["expires"] < time.time():
            raise PermanentError("OAuth sign-in state has expired. Start sign-in again.")
        if params.get("error"):
            detail = params.get("error_description") or params["error"]
            raise PermanentError(f"OAuth sign-in failed: {detail}")
        if not params.get("code"):
            raise PermanentError("OAuth callback did not include an authorization code.")
        account = self._account(flow["account_id"])
        config, secret, metadata = account["config"], account["secrets"], flow["metadata"]
        if metadata.get("authorization_response_iss_parameter_supported") and params.get("iss"):
            if params["iss"] != metadata["issuer"]:
                raise PermanentError("OAuth callback issuer does not match the discovered issuer.")
        preset = PROVIDER_PRESETS.get(config.get("type"))
        token_scopes = preset.get("token_scopes", {}) if preset else {}
        token_data = {
            "grant_type": "authorization_code",
            "code": params["code"],
            "redirect_uri": flow["redirect_uri"],
            "code_verifier": flow["verifier"],
            "client_id": config["client_id"],
        }
        if token_scopes:
            token_data["scope"] = next(iter(token_scopes.values()))
        result = _oauth_post(
            metadata["token_endpoint"],
            token_data,
            metadata,
            secret.get("client_secret", ""),
            insecure_tls=bool(config.get("insecure_tls")),
            transport=self.transport,
        )
        if result.get("error"):
            raise PermanentError(f"OAuth token exchange failed: {result['error']}")
        if not result.get("access_token"):
            raise PermanentError("OAuth token response did not include an access token.")
        secret["access_token"] = result["access_token"]
        if result.get("refresh_token"):
            secret["refresh_token"] = result["refresh_token"]
        else:
            secret.pop("refresh_token", None)
        secret.pop("resource_tokens", None)
        secret["expires_at"] = time.time() + int(result.get("expires_in", 3600))
        preset = PROVIDER_PRESETS.get(config.get("type"))
        id_token_email = _id_token_email(result.get("id_token", ""))
        if id_token_email and (
            not config.get("username") or (preset and preset.get("replace_username_on_sign_in"))
        ):
            config["username"] = id_token_email
        self._save(account)
        return account


class TokenManager:
    def __init__(self, store, secretbox, transport=None):
        self.store = store
        self.secretbox = secretbox
        self.transport = transport
        self._providers = {}
        self._locks = {}
        self._service_account_providers = {}
        self._service_account_tokens = {}
        self._service_account_locks = {}
        self._app_token_providers = {}
        self._app_tokens = {}
        self._app_locks = {}
        self._lock = threading.Lock()

    def provider(self, account_id, resource=None):
        key = (account_id, resource)
        with self._lock:
            if key not in self._providers:
                self._providers[key] = _TokenProvider(self, account_id, resource)
                self._locks.setdefault(account_id, threading.Lock())
            return self._providers[key]

    def service_account_provider(self, account_id, subject, scope):
        key = (int(account_id), str(subject).lower(), str(scope))
        with self._lock:
            if key not in self._service_account_providers:
                self._service_account_providers[key] = _ServiceAccountTokenProvider(
                    self,
                    key[0],
                    str(subject),
                    key[2],
                )
                self._service_account_locks.setdefault(key, threading.Lock())
            return self._service_account_providers[key]

    def app_token_provider(self, account_id, scope):
        key = (int(account_id), str(scope))
        with self._lock:
            if key not in self._app_token_providers:
                self._app_token_providers[key] = _AppTokenProvider(self, key[0], key[1])
                self._app_locks.setdefault(key, threading.Lock())
            return self._app_token_providers[key]

    def account_lock(self, account_id):
        with self._lock:
            return self._locks.setdefault(account_id, threading.Lock())

    def _service_account_token(self, account_id, subject, scope, force_refresh=False, rejected_token=None):
        cache_key = (int(account_id), str(subject).lower(), str(scope))
        with self._lock:
            mint_lock = self._service_account_locks.setdefault(cache_key, threading.Lock())

        with mint_lock:
            account = self.store.get_account(account_id)
            if not account:
                raise AuthError(f"Saved account {account_id} no longer exists.")
            config = account.get("config") or {}
            secret = self.secretbox.decrypt(account.get("secrets_enc"))
            raw_key = secret.get("service_account_key")
            try:
                key_info = json.loads(raw_key) if raw_key else None
            except (TypeError, ValueError):
                key_info = None
            if (
                config.get("type") != "google_workspace"
                or config.get("auth_method") != "service_account"
                or not isinstance(key_info, dict)
                or key_info.get("type") != "service_account"
                or not key_info.get("client_email")
                or not key_info.get("private_key_id")
                or not key_info.get("private_key")
            ):
                raise AuthError(f"Saved account {account_id} has no valid service-account key.")

            fingerprint = (key_info["client_email"], key_info["private_key_id"])
            cached = self._service_account_tokens.get(cache_key)
            now = time.time()
            if cached and cached["fingerprint"] == fingerprint:
                if force_refresh and rejected_token is not None and cached["access_token"] != rejected_token:
                    return cached["access_token"]
                if not force_refresh and float(cached["expires_at"]) >= now + 60:
                    return cached["access_token"]

            assertion = _service_account_assertion(key_info, subject, scope, now)
            try:
                with httpx.Client(transport=self.transport, timeout=30) as client:
                    response = client.post(
                        GOOGLE_SERVICE_ACCOUNT_TOKEN_URL,
                        data={
                            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                            "assertion": assertion,
                        },
                    )
            except httpx.TransportError:
                raise TransientError("Google service-account token request failed.") from None

            if response.status_code == 429:
                raise ThrottledError(
                    f"Google service-account token request failed with HTTP {response.status_code}.",
                    retry_after_seconds(response.headers.get("Retry-After")),
                )
            if response.status_code == 503:
                retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                if retry_after is not None:
                    raise ThrottledError(
                        f"Google service-account token request failed with HTTP {response.status_code}.",
                        retry_after,
                    )
            if response.status_code >= 500:
                raise TransientError(
                    f"Google service-account token request failed with HTTP {response.status_code}."
                )
            try:
                result = response.json()
            except ValueError:
                result = {}
            if not isinstance(result, dict):
                result = {}

            error = result.get("error")
            if error in ("unauthorized_client", "access_denied"):
                scopes = ", ".join(GOOGLE_WORKSPACE_ADMIN_SCOPES)
                raise AuthError(
                    f"Google refused the service account for {scope}. In the Admin console, "
                    f"authorise client ID {config.get('sa_client_id', '')} for domain-wide "
                    f"delegation with these scopes: {scopes}."
                )
            if error == "invalid_grant":
                description = result.get("error_description") or "Google rejected the grant."
                raise AuthError(f"Google refused access to {subject}: {description}")
            if response.status_code >= 400:
                raise PermanentError(
                    f"Google service-account token request failed with HTTP {response.status_code}."
                )
            if not result.get("access_token"):
                raise PermanentError("Google service-account response did not include an access token.")
            try:
                expires_in = max(0, int(result.get("expires_in", 3600)))
            except (TypeError, ValueError):
                raise PermanentError(
                    "Google service-account response had an invalid token lifetime."
                ) from None

            access_token = result["access_token"]
            self._service_account_tokens[cache_key] = {
                "fingerprint": fingerprint,
                "access_token": access_token,
                "expires_at": time.time() + expires_in,
            }
            return access_token

    def _app_token(self, account_id, scope, force_refresh=False, rejected_token=None):
        cache_key = (int(account_id), str(scope))
        with self._lock:
            mint_lock = self._app_locks.setdefault(cache_key, threading.Lock())

        with mint_lock:
            account = self.store.get_account(account_id)
            if not account:
                raise AuthError(f"Saved account {account_id} no longer exists.")
            config = account.get("config") or {}
            secret = self.secretbox.decrypt(account.get("secrets_enc"))
            client_secret = secret.get("app_client_secret") or ""
            app_credential = config.get("app_credential") or "secret"
            certificate_pem = config.get("app_certificate_pem") or ""
            certificate_key = secret.get("app_certificate_key") or ""
            credential_ready = (
                bool(certificate_pem and certificate_key)
                if app_credential == "certificate"
                else bool(client_secret)
            )
            if (
                config.get("type") != "microsoft_app"
                or config.get("admin_mode") != "microsoft"
                or config.get("auth_method") != "client_credentials"
                or not config.get("tenant")
                or not config.get("app_client_id")
                or app_credential not in ("secret", "certificate")
                or not credential_ready
            ):
                raise AuthError(f"Saved account {account_id} has no valid Microsoft app credentials.")

            fingerprint = (
                str(config["tenant"]),
                str(config["app_client_id"]),
                app_credential,
                hashlib.sha256(
                    certificate_key.encode() if app_credential == "certificate" else client_secret.encode()
                ).hexdigest(),
                hashlib.sha256(certificate_pem.encode()).hexdigest() if certificate_pem else "",
            )
            cached = self._app_tokens.get(cache_key)
            now = time.time()
            if cached and cached["fingerprint"] == fingerprint:
                if force_refresh and rejected_token is not None and cached["access_token"] != rejected_token:
                    return cached["access_token"]
                if not force_refresh and float(cached["expires_at"]) >= now + 60:
                    return cached["access_token"]

            token_url = MICROSOFT_APP_TOKEN_URL.format(tenant=config["tenant"])
            token_data = {
                "grant_type": "client_credentials",
                "client_id": config["app_client_id"],
                "scope": scope,
            }
            client_assertion = ""
            if app_credential == "certificate":
                client_assertion = microsoft_client_assertion(
                    config["tenant"],
                    config["app_client_id"],
                    certificate_pem,
                    certificate_key,
                )
                token_data.update(
                    {
                        "client_assertion_type": ("urn:ietf:params:oauth:client-assertion-type:jwt-bearer"),
                        "client_assertion": client_assertion,
                    }
                )
            else:
                token_data["client_secret"] = client_secret
            try:
                with httpx.Client(transport=self.transport, timeout=30) as client:
                    response = client.post(token_url, data=token_data)
            except httpx.TransportError:
                raise TransientError("Microsoft app token request failed.") from None

            if response.status_code == 429:
                raise ThrottledError(
                    f"Microsoft app token request failed with HTTP {response.status_code}.",
                    retry_after_seconds(response.headers.get("Retry-After")),
                )
            if response.status_code == 503:
                retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                if retry_after is not None:
                    raise ThrottledError(
                        f"Microsoft app token request failed with HTTP {response.status_code}.",
                        retry_after,
                    )
            if response.status_code >= 500:
                raise TransientError(f"Microsoft app token request failed with HTTP {response.status_code}.")
            try:
                result = response.json()
            except ValueError:
                result = {}
            if not isinstance(result, dict):
                result = {}

            error = result.get("error")
            lines = str(result.get("error_description") or "").splitlines()
            description = (lines[0] if lines else "")[:300]
            if client_secret:
                description = description.replace(client_secret, "[redacted]")
            if client_assertion:
                description = description.replace(client_assertion, "[redacted]")
            certificate_error = f"{error or ''} {description}".casefold()
            if app_credential == "certificate" and (
                "aadsts700027" in certificate_error
                or "aadsts700024" in certificate_error
                or (
                    "aadsts" in certificate_error
                    and any(word in certificate_error for word in ("certificate", "assertion"))
                    and any(
                        word in certificate_error for word in ("invalid", "expired", "not valid", "rejected")
                    )
                )
            ):
                raise AuthError(
                    "Certificate rejected or expired: upload this account's certificate to the Entra "
                    "app (Certificates & secrets), or generate a new one."
                )
            if error == "invalid_client":
                if app_credential == "certificate":
                    raise AuthError(
                        f"Microsoft rejected the app's client ID or certificate for tenant "
                        f"{config['tenant']}. Check the client ID and certificate registration."
                    )
                raise AuthError(
                    f"Microsoft rejected the app's client ID or secret for tenant {config['tenant']}. "
                    "Check the client ID, or create a new client secret (secrets expire)."
                )
            if response.status_code >= 400 and error:
                detail = f": {description}" if description else ""
                raise AuthError(f"Microsoft app token request failed ({error}){detail}.")
            if response.status_code >= 400:
                raise PermanentError(f"Microsoft app token request failed with HTTP {response.status_code}.")
            if not result.get("access_token"):
                raise PermanentError("Microsoft app token response did not include an access token.")
            try:
                expires_in = max(0, int(result.get("expires_in", 3600)))
            except (TypeError, ValueError):
                raise PermanentError("Microsoft app token response had an invalid token lifetime.") from None

            access_token = result["access_token"]
            self._app_tokens[cache_key] = {
                "fingerprint": fingerprint,
                "access_token": access_token,
                "expires_at": time.time() + expires_in,
            }
            return access_token

    def _token(self, account_id, force_refresh=False, rejected_token=None, resource=None):
        previous_access = None
        if force_refresh and rejected_token is None:
            current = self.store.get_account(account_id)
            if current:
                current_secret = self.secretbox.decrypt(current.get("secrets_enc"))
                current_config = current.get("config", {})
                current_preset = PROVIDER_PRESETS.get(current_config.get("type"))
                token_scopes = current_preset.get("token_scopes", {}) if current_preset else {}
                first_resource = next(iter(token_scopes), None)
                is_default = resource is None or resource == first_resource or resource not in token_scopes
                if is_default:
                    previous_access = current_secret.get("access_token")
                else:
                    previous_access = (
                        current_secret.get("resource_tokens", {}).get(resource, {}).get("access_token")
                    )
        with self.account_lock(account_id):
            account = self.store.get_account(account_id)
            if not account:
                raise ReauthRequired(f"account {account_id}")
            config = account["config"]
            secret = self.secretbox.decrypt(account.get("secrets_enc"))
            preset = PROVIDER_PRESETS.get(config.get("type"))
            token_scopes = preset.get("token_scopes", {}) if preset else {}
            first_resource = next(iter(token_scopes), None)
            is_default = resource is None or resource == first_resource or resource not in token_scopes
            token_resource = resource if resource in token_scopes else first_resource
            if is_default:
                token_data = secret
            else:
                token_data = secret.get("resource_tokens", {}).get(resource, {})
            rejected = rejected_token or previous_access
            if (
                force_refresh
                and token_data.get("access_token")
                and token_data.get("access_token") != rejected
            ):
                return token_data["access_token"]
            if (
                not force_refresh
                and token_data.get("access_token")
                and float(token_data.get("expires_at", 0)) >= time.time() + 60
            ):
                return token_data["access_token"]
            refresh_token = secret.get("refresh_token")
            if not refresh_token:
                raise ReauthRequired(account["name"])
            issuer_url = config.get("issuer_url") or config.get("url") or ""
            metadata = discover(
                issuer_url,
                bool(config.get("insecure_tls")),
                rebase_to=None if config.get("issuer_url") else config.get("url"),
                transport=self.transport,
                oidc_only=bool(preset and preset.get("oidc_discovery")),
            )
            refresh_data = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": config.get("client_id", ""),
            }
            if token_scopes:
                refresh_data["scope"] = token_scopes[token_resource]
            result = _oauth_post(
                metadata["token_endpoint"],
                refresh_data,
                metadata,
                secret.get("client_secret", ""),
                insecure_tls=bool(config.get("insecure_tls")),
                refresh=True,
                transport=self.transport,
            )
            if result.get("error") == "invalid_grant":
                raise ReauthRequired(account["name"])
            if not result.get("access_token"):
                raise PermanentError("OAuth refresh response did not include an access token.")
            if is_default:
                token_data = secret
            else:
                resource_tokens = secret.setdefault("resource_tokens", {})
                token_data = resource_tokens.setdefault(resource, {})
            token_data["access_token"] = result["access_token"]
            token_data["expires_at"] = time.time() + int(result.get("expires_in", 3600))
            secret["refresh_token"] = result.get("refresh_token") or refresh_token
            self.store.update_account_secrets(account_id, self.secretbox.encrypt(secret))
            return token_data["access_token"]


class _TokenProvider:
    def __init__(self, manager, account_id, resource=None):
        self.manager = manager
        self.account_id = account_id
        self.resource = resource

    def token(self, force_refresh=False, rejected_token=None):
        return self.manager._token(self.account_id, force_refresh, rejected_token, self.resource)


class _ServiceAccountTokenProvider:
    def __init__(self, manager, account_id, subject, scope):
        self.manager = manager
        self.account_id = account_id
        self.subject = subject
        self.scope = scope

    def token(self, force_refresh=False, rejected_token=None):
        return self.manager._service_account_token(
            self.account_id,
            self.subject,
            self.scope,
            force_refresh,
            rejected_token,
        )


class _AppTokenProvider:
    def __init__(self, manager, account_id, scope):
        self.manager = manager
        self.account_id = account_id
        self.scope = scope

    def token(self, force_refresh=False, rejected_token=None):
        return self.manager._app_token(
            self.account_id,
            self.scope,
            force_refresh,
            rejected_token,
        )


class OAuthBearerAuth(httpx.Auth):
    requires_response_body = True

    def __init__(self, provider):
        self.provider = provider

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.provider.token()}"
        response = yield request
        if response.status_code == 401:
            response.read()
            rejected = request.headers.get("Authorization", "").removeprefix("Bearer ")
            request.headers["Authorization"] = f"Bearer {refresh_after_rejection(self.provider, rejected)}"
            yield request


class StaticBearerAuth(httpx.Auth):
    def __init__(self, token):
        self.value = f"Bearer {token}"

    def auth_flow(self, request):
        request.headers["Authorization"] = self.value
        yield request


def refresh_after_rejection(provider, rejected_token):
    method = provider.token
    if "rejected_token" in inspect.signature(method).parameters:
        return method(force_refresh=True, rejected_token=rejected_token)
    return method(force_refresh=True)

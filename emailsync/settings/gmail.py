"""Gmail API client for account settings migrations."""

import datetime as dt
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError, wrap
from emailsync.oauth import refresh_after_rejection
from emailsync.options import Endpoint

GMAIL_API_ROOT = "https://gmail.googleapis.com"


def _response_payload(response):
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _response_message(response, payload=None):
    payload = payload if payload is not None else _response_payload(response)
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if message:
            return str(message)
    return response.text or response.reason_phrase


def _error_reasons(payload):
    error = payload.get("error")
    if not isinstance(error, dict):
        return set()
    reasons = set()
    if error.get("reason"):
        reasons.add(str(error["reason"]))
    for key in ("errors", "details"):
        values = error.get(key)
        if isinstance(values, list):
            reasons.update(
                str(item["reason"]) for item in values if isinstance(item, dict) and item.get("reason")
            )
    return reasons


def _retry_after(value):
    if not value:
        return 30.0
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=dt.UTC)
            return max(0.0, (retry_at - dt.datetime.now(dt.UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 30.0


class GmailConflictError(PermanentError):
    pass


class GmailSettingsClient:
    def __init__(self, endpoint: Endpoint, transport=None):
        self.endpoint = endpoint
        self.base = f"{(endpoint.url or GMAIL_API_ROOT).rstrip('/')}/gmail/v1/users/me"
        self.http = httpx.Client(
            verify=True,
            timeout=httpx.Timeout(60, connect=30),
            follow_redirects=False,
            transport=transport,
        )

    def connect(self):
        if self.endpoint.token_provider is None and not self.endpoint.token:
            raise AuthError("Sign in to the Google account first.")
        return self

    def close(self):
        self.http.close()

    def _token(self):
        provider = self.endpoint.token_provider
        return provider.token() if provider is not None else self.endpoint.token

    def _send(self, method, path, body=None):
        provider = self.endpoint.token_provider
        token = self._token()
        try:
            response = self.http.request(
                method,
                self.base + path,
                json=body,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            if method == "POST":
                raise PermanentError("Gmail POST outcome is unknown after a transport error.") from exc
            raise wrap(exc) from exc

        if response.status_code == 401 and provider is not None:
            token = refresh_after_rejection(provider, token)
            try:
                response = self.http.request(
                    method,
                    self.base + path,
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if method == "POST":
                    raise PermanentError("Gmail POST outcome is unknown after a transport error.") from exc
                raise wrap(exc) from exc
        return response

    def _request(self, method, path, body=None):
        response = self._send(method, path, body)
        payload = _response_payload(response)
        status = response.status_code
        message = _response_message(response, payload)
        if status == 401:
            raise AuthError("Gmail rejected the sign-in; sign in again on the account page.")
        if status == 403 and _error_reasons(payload) & {
            "insufficientPermissions",
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
        }:
            if getattr(self.endpoint, "google_workspace", False):
                raise AuthError("Add gmail.settings.basic and gmail.labels to the domain-wide delegation.")
            raise AuthError(
                "Sign in again on the account page to grant Gmail settings access (gmail.settings.basic)."
            )
        if status == 429:
            raise ThrottledError(
                f"Gmail API returned HTTP {status}: {message}",
                _retry_after(response.headers.get("Retry-After")),
            )
        if status >= 500:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                raise ThrottledError(
                    f"Gmail API returned HTTP {status}: {message}", _retry_after(retry_after)
                )
            raise TransientError(f"Gmail API returned HTTP {status}: {message}")
        if status == 409:
            raise GmailConflictError(f"Gmail API returned HTTP 409: {message}")
        if status >= 400:
            raise PermanentError(f"Gmail API returned HTTP {status}: {message}")
        if status == 204 or not response.content:
            return {}
        if not isinstance(payload, dict):
            raise TransientError("Gmail API returned an unexpected JSON value")
        return payload

    def filters(self):
        payload = self._request("GET", "/settings/filters")
        result = payload.get("filter", [])
        if not isinstance(result, list):
            raise TransientError("Gmail API filter response did not include a filter list.")
        return result

    def create_filter(self, criteria, action):
        result = self._request("POST", "/settings/filters", {"criteria": criteria, "action": action})
        filter_id = result.get("id")
        if not filter_id:
            raise PermanentError("Gmail API create filter response did not include an ID.")
        return str(filter_id)

    def delete_filter(self, filter_id):
        self._request("DELETE", f"/settings/filters/{quote(str(filter_id), safe='')}")
        return True

    def labels(self):
        payload = self._request("GET", "/labels")
        result = payload.get("labels", [])
        if not isinstance(result, list):
            raise TransientError("Gmail API label response did not include a labels list.")
        return [
            {"id": item.get("id"), "name": item.get("name"), "type": item.get("type")}
            for item in result
            if isinstance(item, dict)
        ]

    def create_label(self, name):
        try:
            result = self._request("POST", "/labels", {"name": name})
        except GmailConflictError:
            existing = next((label for label in self.labels() if label.get("name") == name), None)
            if existing and existing.get("id"):
                return str(existing["id"])
            raise
        label_id = result.get("id")
        if not label_id:
            raise PermanentError("Gmail API create label response did not include an ID.")
        return str(label_id)

    def vacation(self):
        return self._request("GET", "/settings/vacation")

    def set_vacation(self, values):
        self._request("PUT", "/settings/vacation", values)
        return True

    def send_as(self):
        payload = self._request("GET", "/settings/sendAs")
        result = payload.get("sendAs", [])
        if not isinstance(result, list):
            raise TransientError("Gmail API sendAs response did not include a sendAs list.")
        return result

    def set_signature(self, send_as_email, html):
        self._request(
            "PATCH",
            f"/settings/sendAs/{quote(str(send_as_email), safe='')}",
            {"signature": html},
        )
        return True

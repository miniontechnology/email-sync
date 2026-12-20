"""Gmail API client for account settings migrations."""

from urllib.parse import quote

import httpx

from emailsync.errors import (
    AuthError,
    DailyLimitError,
    PermanentError,
    ThrottledError,
    TransientError,
    retry_after_seconds,
    wrap,
)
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


class GmailConflictError(PermanentError):
    pass


class GmailSettingsClient:
    def __init__(self, endpoint: Endpoint, transport=None):
        self.endpoint = endpoint
        self.transport = transport
        self.base = f"{(endpoint.url or GMAIL_API_ROOT).rstrip('/')}/gmail/v1/users/me"
        self.http = self._new_http()

    def _new_http(self):
        return httpx.Client(
            verify=True,
            timeout=httpx.Timeout(60, connect=30),
            follow_redirects=False,
            transport=self.transport,
        )

    def connect(self):
        if self.endpoint.token_provider is None and not self.endpoint.token:
            raise AuthError("Sign in to the Google account first.")
        if self.http.is_closed:
            self.http = self._new_http()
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
        error_reasons = _error_reasons(payload)
        retry_after = retry_after_seconds(response.headers.get("Retry-After"))
        api_error = f"Gmail API returned HTTP {status}: {message}"
        if error_reasons & {"dailyLimitExceeded", "quotaExceeded"}:
            raise DailyLimitError(api_error, retry_after)
        if error_reasons & {"rateLimitExceeded", "userRateLimitExceeded"}:
            raise ThrottledError(api_error, retry_after)
        if status == 403 and error_reasons & {
            "insufficientPermissions",
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
        }:
            if getattr(self.endpoint, "google_workspace", False):
                raise AuthError("Add gmail.settings.basic and gmail.labels to the domain-wide delegation.")
            raise AuthError(
                "Sign in again on the account page to grant Gmail settings access (gmail.settings.basic)."
            )
        if status == 429:
            raise ThrottledError(api_error, retry_after)
        if status >= 500:
            if retry_after is not None:
                raise ThrottledError(api_error, retry_after)
            raise TransientError(api_error)
        if status == 409:
            raise GmailConflictError(api_error)
        if status >= 400:
            raise PermanentError(api_error)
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
        return result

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
        return self._request(
            "PATCH",
            f"/settings/sendAs/{quote(str(send_as_email), safe='')}",
            {"signature": html},
        )

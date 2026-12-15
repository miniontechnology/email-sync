"""Microsoft Graph HTTP client for contacts and calendar access."""

import datetime as dt
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx

from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError, wrap
from emailsync.oauth import OAuthBearerAuth

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
THROTTLED_STATUSES = (429, 503, 504)


class GraphNotFoundError(PermanentError):
    status_code = 404


class GraphForbiddenError(PermanentError):
    status_code = 403


class GraphBadRequestError(PermanentError):
    status_code = 400


class GraphPreconditionFailedError(PermanentError):
    status_code = 412


def _response_message(response):
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
    return response.text or response.reason_phrase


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


class GraphClient:
    def __init__(self, endpoint, transport=None):
        self.endpoint = endpoint
        self.base = (endpoint.url or GRAPH_BASE).rstrip("/")
        if endpoint.token_provider is None:
            raise AuthError("Sign in to the Microsoft 365 / Outlook account first.")
        self.auth = OAuthBearerAuth(endpoint.token_provider)
        self.http = httpx.Client(timeout=60, follow_redirects=False, transport=transport)
        self.upload_http = httpx.Client(timeout=60, follow_redirects=False, transport=transport)

    def close(self):
        self.http.close()
        self.upload_http.close()

    def _url(self, path_or_url):
        parts = urlsplit(path_or_url)
        if parts.scheme or parts.netloc:
            if (parts.hostname or "").casefold() != "graph.microsoft.com":
                raise PermanentError("Microsoft Graph nextLink must use graph.microsoft.com.")
            return path_or_url
        return urljoin(f"{self.base}/", path_or_url.lstrip("/"))

    def _send_request(self, method, path_or_url, params=None, json_body=None, content=None, headers=None):
        url = self._url(path_or_url)
        try:
            response = self.http.request(
                method,
                url,
                params=params,
                json=json_body,
                content=content,
                headers=headers,
                auth=self.auth,
            )
        except Exception as exc:
            wrapped = wrap(exc)
            if method == "POST" and isinstance(wrapped, TransientError):
                raise PermanentError(
                    "Microsoft Graph POST outcome is unknown after a transport error."
                ) from exc
            raise wrapped from exc

        return response

    def _raise_for_status(self, response, method):
        status = response.status_code
        message = _response_message(response)
        if status == 401:
            raise AuthError("Microsoft Graph rejected the sign-in; sign in again")
        if status == 403:
            raise GraphForbiddenError(f"Microsoft Graph refused access (HTTP 403): {message}")
        if status == 404:
            raise GraphNotFoundError(f"Microsoft Graph returned HTTP 404: {message}")
        if status == 400:
            raise GraphBadRequestError(f"Microsoft Graph returned HTTP 400: {message}")
        if status == 412:
            raise GraphPreconditionFailedError(f"Microsoft Graph returned HTTP 412: {message}")
        if method == "POST" and status in (429, 503):
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                raise ThrottledError(
                    f"Microsoft Graph returned HTTP {status}: {message}",
                    _retry_after(retry_after),
                )
            raise PermanentError(
                f"Microsoft Graph POST returned HTTP {status} without Retry-After: {message}"
            )
        if method == "POST" and status >= 500:
            raise PermanentError(f"Microsoft Graph POST outcome is unknown (HTTP {status}): {message}")
        if status in THROTTLED_STATUSES:
            raise ThrottledError(
                f"Microsoft Graph returned HTTP {status}: {message}",
                _retry_after(response.headers.get("Retry-After")),
            )
        if status >= 500:
            raise TransientError(f"Microsoft Graph returned HTTP {status}: {message}")
        if status >= 400:
            raise PermanentError(f"Microsoft Graph returned HTTP {status}: {message}")

    def _request(self, method, path_or_url, params=None, json_body=None, headers=None) -> dict:
        response = self._send_request(
            method,
            path_or_url,
            params=params,
            json_body=json_body,
            headers=headers,
        )
        self._raise_for_status(response, method)
        status = response.status_code
        if status == 204 or (method != "GET" and not response.content):
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            if method == "POST":
                raise PermanentError("Microsoft Graph POST outcome is unknown after invalid JSON.") from exc
            raise TransientError("Microsoft Graph returned invalid JSON") from exc
        if not isinstance(payload, dict):
            if method == "POST":
                raise PermanentError("Microsoft Graph POST outcome is unknown after an invalid response.")
            raise TransientError("Microsoft Graph returned an unexpected JSON value")
        return payload

    def get(self, path_or_url, params=None, headers=None) -> dict:
        return self._request("GET", path_or_url, params=params, headers=headers)

    def post(self, path, json) -> dict:
        return self._request("POST", path, json_body=json)

    def patch(self, path, json, headers=None) -> dict:
        return self._request("PATCH", path, json_body=json, headers=headers)

    def delete(self, path) -> dict:
        return self._request("DELETE", path)

    def get_bytes(self, path_or_url) -> tuple[bytes, str] | None:
        try:
            response = self._send_request("GET", path_or_url)
            self._raise_for_status(response, "GET")
        except GraphNotFoundError:
            return None
        return response.content, response.headers.get("Content-Type", "application/octet-stream")

    def put_bytes(self, path, data, content_type) -> dict:
        response = self._send_request(
            "PUT",
            path,
            content=data,
            headers={"Content-Type": content_type},
        )
        self._raise_for_status(response, "PUT")
        return {}

    def upload_session_put(self, url, chunk, start, total):
        headers = {
            "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{total}",
            "Content-Length": str(len(chunk)),
            "Content-Type": "application/octet-stream",
        }
        for attempt in range(3):
            try:
                response = self.upload_http.put(url, content=chunk, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == 2:
                    raise wrap(exc) from exc
                continue
            if 500 <= response.status_code < 600:
                if attempt == 2:
                    raise TransientError(
                        f"Microsoft Graph upload session returned HTTP {response.status_code}: "
                        f"{_response_message(response)}"
                    )
                continue
            if response.status_code >= 400:
                raise PermanentError(
                    f"Microsoft Graph upload session returned HTTP {response.status_code}: "
                    f"{_response_message(response)}"
                )
            return {}

    def iter_values(self, path, params=None, headers=None):
        url = path
        query = params
        while url:
            payload = self.get(url, params=query, headers=headers)
            values = payload.get("value", [])
            if not isinstance(values, list):
                raise TransientError("Microsoft Graph response did not include a value list")
            yield from values
            url = payload.get("@odata.nextLink")
            query = None

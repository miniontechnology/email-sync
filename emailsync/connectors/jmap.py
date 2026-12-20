"""Minimal JMAP client for importing messages, contacts, and calendar events."""

from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from emailsync.errors import (
    AuthError,
    PermanentError,
    SyncError,
    ThrottledError,
    TransientError,
    format_message_size,
    wrap,
)
from emailsync.mail.state import normalize_flags
from emailsync.oauth import OAuthBearerAuth
from emailsync.options import Endpoint

CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
CONTACTS = "urn:ietf:params:jmap:contacts"
CALENDARS = "urn:ietf:params:jmap:calendars"
CONTACTS_PARSE = "urn:ietf:params:jmap:contacts:parse"
CALENDARS_PARSE = "urn:ietf:params:jmap:calendars:parse"
SIEVE = "urn:ietf:params:jmap:sieve"
VACATIONRESPONSE = "urn:ietf:params:jmap:vacationresponse"
SUBMISSION = "urn:ietf:params:jmap:submission"
EMAIL_INDEX_PROPERTIES = [
    "id",
    "messageId",
    "mailboxIds",
    "keywords",
    "sentAt",
    "from",
    "to",
    "subject",
]

FLAG_TO_KEYWORD = {
    "\\seen": "$seen",
    "\\flagged": "$flagged",
    "\\answered": "$answered",
    "\\draft": "$draft",
    "$forwarded": "$forwarded",
    "$junk": "$junk",
    "$notjunk": "$notjunk",
    "$phishing": "$phishing",
    "$mdnsent": "$mdnsent",
}
_KEYWORD_FORBIDDEN = set('()"{]%*\\ ')


def flags_to_keywords(flags) -> dict[str, bool]:
    out = {}
    for f in flags or ():
        lowered = str(f).lower()
        if lowered in FLAG_TO_KEYWORD:
            out[FLAG_TO_KEYWORD[lowered]] = True
        elif lowered.startswith("\\"):
            continue
        elif lowered and not (set(lowered) & _KEYWORD_FORBIDDEN) and len(lowered) <= 255:
            out[lowered] = True
    return out


def keywords_to_flags(keywords) -> frozenset[str]:
    system_flags = {keyword: flag for flag, keyword in FLAG_TO_KEYWORD.items() if flag.startswith("\\")}
    flags = []
    for keyword in keywords or {}:
        lowered = str(keyword).lower()
        flags.append(system_flags.get(lowered, lowered))
    return normalize_flags(flags)


def _rebase(url: str, base: str) -> str:
    """Point a session URL at the host the user configured (servers often advertise an internal name)."""
    u, b = urlsplit(url), urlsplit(base)
    return urlunsplit((b.scheme, b.netloc, u.path, u.query, u.fragment))


class JmapError(SyncError):
    pass


class JmapClient:
    def __init__(self, endpoint: Endpoint, timeout: float = 120.0):
        self.endpoint = endpoint
        self.timeout = timeout
        base = endpoint.url.strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        self.base = base
        self.http = self._new_http()
        self.session: dict = {}
        self.account_id = ""
        self.capability = ""
        self.primary_accounts: dict = {}
        self.api_url = ""
        self.upload_url = ""
        self.download_url = ""
        self.max_objects_in_get = 500
        self.max_calls = 16
        self.max_size_upload: int | None = None

    def _new_http(self):
        endpoint = self.endpoint
        auth = None
        headers = {"Accept": "application/json"}
        if endpoint.token_provider is not None:
            auth = OAuthBearerAuth(endpoint.token_provider)
        elif endpoint.token:
            headers["Authorization"] = f"Bearer {endpoint.token}"
        else:
            auth = (endpoint.login_username or endpoint.username, endpoint.password)
        return httpx.Client(
            auth=auth,
            headers=headers,
            verify=not endpoint.insecure_tls,
            timeout=httpx.Timeout(self.timeout, connect=30.0),
            follow_redirects=True,
        )

    def connect(self, capability=MAIL) -> "JmapClient":
        try:
            r = self.http.get(self.base + "/.well-known/jmap")
            if r.status_code == 404:
                r = self.http.get(self.base + "/jmap/session")
        except Exception as exc:
            raise wrap(exc) from exc
        if r.status_code in (401, 403):
            raise AuthError(f"JMAP login failed for {self.endpoint.username} (HTTP {r.status_code})")
        try:
            r.raise_for_status()
            self.session = r.json()
        except httpx.HTTPStatusError as exc:
            raise wrap(exc) from exc
        except ValueError as exc:
            raise PermanentError(f"{self.base} did not return a JMAP session document") from exc
        accounts = self.session.get("primaryAccounts", {})
        if capability == SIEVE and capability not in self.session.get("capabilities", {}):
            raise PermanentError(
                "JMAP server does not advertise the Sieve capability required for account settings"
            )
        if capability not in accounts:
            label = {
                MAIL: "mail",
                CONTACTS: "contacts",
                CALENDARS: "calendars",
                SIEVE: "Sieve/account settings",
            }.get(capability, capability)
            raise PermanentError(f"JMAP server does not offer {label} for this account")
        self.primary_accounts = accounts
        self.capability = capability
        self.account_id = accounts[capability]
        self.api_url = _rebase(self.session["apiUrl"], self.base)
        self.upload_url = _rebase(self.session["uploadUrl"], self.base)
        download_url = self.session.get("downloadUrl")
        self.download_url = _rebase(download_url, self.base) if download_url else ""
        core = self.session.get("capabilities", {}).get(CORE, {})
        self.max_objects_in_get = int(core.get("maxObjectsInGet", 500) or 500)
        self.max_calls = int(core.get("maxCallsInRequest", 16) or 16)
        max_size_upload = core.get("maxSizeUpload")
        self.max_size_upload = int(max_size_upload) if max_size_upload is not None else None
        return self

    def close(self) -> None:
        self.http.close()

    def reconnect(self) -> "JmapClient":
        capability = self.capability or MAIL
        self.close()
        self.http = self._new_http()
        return self.connect(capability)

    # -- core --------------------------------------------------------------------------------
    def call(self, calls: list[list], using=(CORE, MAIL)) -> list[list]:
        try:
            r = self.http.post(self.api_url, json={"using": list(using), "methodCalls": calls})
            r.raise_for_status()
            data = r.json()
        except httpx.HTTPStatusError as exc:
            raise wrap(exc) from exc
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise TransientError(f"JMAP request failed: {exc}") from exc
        except ValueError as exc:
            raise TransientError("JMAP returned invalid JSON") from exc
        if "methodResponses" not in data:
            raise PermanentError(f"JMAP request error: {data.get('type') or data}")
        for name, args, _ in data["methodResponses"]:
            if name == "error":
                kind = args.get("type", "")
                msg = f"JMAP {kind}: {args.get('description', '')}".strip()
                if kind in ("rateLimit", "tooManyRequests"):
                    raise ThrottledError(msg, None)
                if kind in ("serverUnavailable", "serverFail"):
                    raise TransientError(msg)
                raise JmapError(msg)
        return data["methodResponses"]

    def upload(self, data: bytes, content_type: str = "message/rfc822") -> str:
        size = len(data)
        if self.max_size_upload is not None and size > self.max_size_upload:
            raise PermanentError(
                f"Message is {format_message_size(size)}; the destination accepts at most "
                f"{format_message_size(self.max_size_upload)}"
            )
        url = self.upload_url.replace("{accountId}", self.account_id)
        try:
            r = self.http.post(url, content=data, headers={"Content-Type": content_type})
            r.raise_for_status()
            return r.json()["blobId"]
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 413:
                detail = exc.response.text.strip() or f"HTTP {exc.response.status_code}"
                raise PermanentError(
                    f"Destination rejected the message as too large ({format_message_size(size)}): {detail}"
                ) from exc
            raise wrap(exc) from exc
        except Exception as exc:
            raise wrap(exc) from exc

    def download(
        self, blob_id: str, content_type: str = "message/rfc822", name: str = "message.eml"
    ) -> bytes:
        url = self.download_url
        if not url:
            raise PermanentError("JMAP session did not provide a download URL")
        for key, value in (
            ("accountId", self.account_id),
            ("blobId", blob_id),
            ("type", content_type),
            ("name", name),
        ):
            url = url.replace("{" + key + "}", quote(str(value), safe=""))
        try:
            response = self.http.get(url)
            response.raise_for_status()
            return response.content
        except Exception as exc:
            raise wrap(exc) from exc

    def has_capability(self, capability: str) -> bool:
        return capability in self.session.get("capabilities", {})

    def sieve_extensions(self) -> list[str]:
        account_id = self._account_for(SIEVE)
        account_capabilities = self.session.get("accountCapabilities", {}).get(account_id, {})
        sieve = account_capabilities.get(SIEVE, {})
        if "sieveExtensions" in sieve:
            extensions = sieve["sieveExtensions"]
        else:
            extensions = self.session.get("capabilities", {}).get(SIEVE, {}).get("sieveExtensions", [])
        if not isinstance(extensions, list):
            return []
        return [str(extension) for extension in extensions if isinstance(extension, str)]

    def _account_for(self, capability: str) -> str:
        account_id = self.primary_accounts.get(capability)
        if not account_id and self.capability == capability:
            account_id = self.account_id
        if not account_id:
            raise PermanentError(f"JMAP server does not offer {capability} for this account")
        return account_id

    @staticmethod
    def _set_error(operation: str, item_id: str, error: dict) -> PermanentError:
        detail = " ".join(
            part for part in (str(error.get("type", "")), str(error.get("description", ""))) if part
        )
        return PermanentError(f"JMAP {operation} failed for {item_id!r}: {detail}".rstrip())

    def sieve_scripts(self) -> list[dict]:
        account_id = self._account_for(SIEVE)
        response = self.call(
            [
                [
                    "SieveScript/get",
                    {
                        "accountId": account_id,
                        "ids": None,
                        "properties": ["id", "name", "blobId", "isActive"],
                    },
                    "0",
                ]
            ],
            using=(CORE, SIEVE),
        )
        scripts = []
        for item in response[0][1].get("list", []):
            script = dict(item)
            blob_id = script.get("blobId")
            if blob_id:
                try:
                    script["content"] = self.download(
                        blob_id,
                        content_type="application/sieve",
                        name=f"{script.get('name') or script.get('id') or 'script'}.sieve",
                    ).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise PermanentError("JMAP returned non-UTF-8 Sieve script content") from exc
            else:
                raise PermanentError(f"JMAP Sieve script {script.get('name')!r} has no blobId")
            scripts.append(script)
        return scripts

    def set_sieve_script(
        self, name: str, content: str, script_id: str | None = None, activate: bool = False
    ) -> str:
        account_id = self._account_for(SIEVE)
        blob_id = self.upload(content.encode("utf-8"), "application/sieve")
        args = {"accountId": account_id}
        creation_id = "script"
        if script_id is None:
            args["create"] = {creation_id: {"name": name, "blobId": blob_id}}
        else:
            args["update"] = {script_id: {"name": name, "blobId": blob_id}}
        if activate:
            args["onSuccessActivateScript"] = f"#{creation_id}" if script_id is None else script_id
        response = self.call([["SieveScript/set", args, "0"]], using=(CORE, SIEVE))
        result = response[0][1]
        if script_id is None:
            created = (result.get("created") or {}).get(creation_id)
            if created:
                if activate and not created.get("isActive"):
                    raise PermanentError(f"JMAP did not activate Sieve script {name!r}")
                return created["id"]
            error = (result.get("notCreated") or {}).get(creation_id)
            if error:
                raise self._set_error("SieveScript/set", name, error)
        else:
            updated = result.get("updated") or {}
            if script_id in updated:
                details = updated[script_id]
                if activate and isinstance(details, dict) and details.get("isActive") is False:
                    raise PermanentError(f"JMAP did not activate Sieve script {name!r}")
                return script_id
            error = (result.get("notUpdated") or {}).get(script_id)
            if error:
                raise self._set_error("SieveScript/set", name, error)
        raise PermanentError(f"JMAP did not create or update Sieve script {name!r}")

    def activate_sieve_script(self, script_id: str) -> bool:
        account_id = self._account_for(SIEVE)
        response = self.call(
            [
                [
                    "SieveScript/set",
                    {"accountId": account_id, "onSuccessActivateScript": script_id},
                    "0",
                ]
            ],
            using=(CORE, SIEVE),
        )
        result = response[0][1]
        updated = (result.get("updated") or {}).get(script_id)
        if not (isinstance(updated, dict) and updated.get("isActive") is False):
            if script_id in (result.get("updated") or {}):
                return True
        confirmation = self.call(
            [
                [
                    "SieveScript/get",
                    {
                        "accountId": account_id,
                        "ids": [script_id],
                        "properties": ["isActive"],
                    },
                    "1",
                ]
            ],
            using=(CORE, SIEVE),
        )
        scripts = confirmation[0][1].get("list", [])
        if any(item.get("id") == script_id and item.get("isActive") is True for item in scripts):
            return True
        raise PermanentError(f"JMAP did not activate Sieve script {script_id!r}")

    def deactivate_sieve_script(self) -> bool:
        account_id = self._account_for(SIEVE)
        self.call(
            [
                [
                    "SieveScript/set",
                    {"accountId": account_id, "onSuccessDeactivateScript": True},
                    "0",
                ]
            ],
            using=(CORE, SIEVE),
        )
        return True

    def vacation_response(self) -> dict:
        if not self.has_capability(VACATIONRESPONSE):
            raise PermanentError("JMAP server does not advertise VacationResponse support")
        account_id = self._account_for(VACATIONRESPONSE)
        response = self.call(
            [
                [
                    "VacationResponse/get",
                    {
                        "accountId": account_id,
                        "ids": ["singleton"],
                        "properties": [
                            "id",
                            "isEnabled",
                            "subject",
                            "textBody",
                            "htmlBody",
                            "fromDate",
                            "toDate",
                        ],
                    },
                    "0",
                ]
            ],
            using=(CORE, VACATIONRESPONSE),
        )
        items = response[0][1].get("list", [])
        if items:
            return items[0]
        return {
            "id": "singleton",
            "isEnabled": False,
            "subject": None,
            "textBody": None,
            "htmlBody": None,
            "fromDate": None,
            "toDate": None,
        }

    def set_vacation_response(self, values: dict) -> bool:
        if not self.has_capability(VACATIONRESPONSE):
            raise PermanentError("JMAP server does not advertise VacationResponse support")
        account_id = self._account_for(VACATIONRESPONSE)
        properties = ("isEnabled", "subject", "textBody", "htmlBody", "fromDate", "toDate")
        update = {key: values[key] for key in properties if key in values}
        response = self.call(
            [
                [
                    "VacationResponse/set",
                    {"accountId": account_id, "update": {"singleton": update}},
                    "0",
                ]
            ],
            using=(CORE, VACATIONRESPONSE),
        )
        error = (response[0][1].get("notUpdated") or {}).get("singleton")
        if error:
            raise self._set_error("VacationResponse/set", "singleton", error)
        if "singleton" not in (response[0][1].get("updated") or {}):
            raise PermanentError("JMAP did not update VacationResponse")
        return True

    def identities(self) -> list[dict]:
        account_id = self._account_for(SUBMISSION)
        response = self.call(
            [
                [
                    "Identity/get",
                    {
                        "accountId": account_id,
                        "ids": None,
                        "properties": ["id", "name", "email", "textSignature", "htmlSignature"],
                    },
                    "0",
                ]
            ],
            using=(CORE, SUBMISSION),
        )
        return response[0][1].get("list", [])

    def set_identity_signatures(self, identity_id: str, text_signature: str, html_signature: str) -> bool:
        account_id = self._account_for(SUBMISSION)
        response = self.call(
            [
                [
                    "Identity/set",
                    {
                        "accountId": account_id,
                        "update": {
                            identity_id: {
                                "textSignature": text_signature,
                                "htmlSignature": html_signature,
                            }
                        },
                    },
                    "0",
                ]
            ],
            using=(CORE, SUBMISSION),
        )
        error = (response[0][1].get("notUpdated") or {}).get(identity_id)
        if error:
            raise self._set_error("Identity/set", identity_id, error)
        if identity_id not in (response[0][1].get("updated") or {}):
            raise PermanentError(f"JMAP did not update identity {identity_id!r}")
        return True

    # -- mailboxes ---------------------------------------------------------------------------
    def mailboxes(self) -> list[dict]:
        resp = self.call(
            [
                [
                    "Mailbox/get",
                    {
                        "accountId": self.account_id,
                        "ids": None,
                        "properties": ["id", "name", "parentId", "role"],
                    },
                    "0",
                ]
            ]
        )
        return resp[0][1]["list"]

    def create_mailbox(self, name: str, parent_id: str | None) -> str:
        resp = self.call(
            [
                [
                    "Mailbox/set",
                    {"accountId": self.account_id, "create": {"m": {"name": name, "parentId": parent_id}}},
                    "0",
                ]
            ]
        )
        args = resp[0][1]
        if "m" in (args.get("created") or {}):
            return args["created"]["m"]["id"]
        err = (args.get("notCreated") or {}).get("m", {})
        raise PermanentError(
            f"Could not create mailbox {name!r}: {err.get('type')} {err.get('description', '')}"
        )

    # -- emails ------------------------------------------------------------------------------
    def iter_email_index(self, page: int | None = None, *, on_restart=None):
        """Yield every email's identity fields, paging through Email/query."""
        page = min(page or self.max_objects_in_get, self.max_objects_in_get)
        yielded_ids = set()
        for attempt in range(3):
            anchor = None
            try:
                while True:
                    query = {
                        "accountId": self.account_id,
                        "position": 0,
                        "limit": page,
                        "sort": [{"property": "receivedAt", "isAscending": True}],
                        "collapseThreads": False,
                    }
                    if anchor is not None:
                        query.update({"anchor": anchor, "anchorOffset": 1})
                    resp = self.call(
                        [
                            ["Email/query", query, "q"],
                            [
                                "Email/get",
                                {
                                    "accountId": self.account_id,
                                    "properties": EMAIL_INDEX_PROPERTIES,
                                    "#ids": {"resultOf": "q", "name": "Email/query", "path": "/ids"},
                                },
                                "g",
                            ],
                        ]
                    )
                    ids = resp[0][1].get("ids", [])
                    for item in resp[1][1].get("list", []):
                        email_id = item.get("id")
                        if email_id is not None:
                            if email_id in yielded_ids:
                                continue
                            yielded_ids.add(email_id)
                        yield item
                    if not ids:
                        return
                    anchor = ids[-1]
            except JmapError as exc:
                if "anchornotfound" not in str(exc).lower():
                    raise
                if attempt == 2:
                    raise TransientError(
                        f"JMAP Email/query anchorNotFound after {attempt + 1} scan attempts"
                    ) from exc
                if on_restart is not None:
                    on_restart()
                    yielded_ids = set()
                continue

    def email_state(self) -> str:
        response = self.call(
            [
                [
                    "Email/get",
                    {"accountId": self.account_id, "ids": [], "properties": ["id"]},
                    "state",
                ]
            ]
        )
        return response[0][1]["state"]

    def email_changes(self, since_state: str) -> dict:
        response = self.call(
            [
                [
                    "Email/changes",
                    {
                        "accountId": self.account_id,
                        "sinceState": since_state,
                        "maxChanges": self.max_objects_in_get,
                    },
                    "changes",
                ]
            ]
        )
        return response[0][1]

    def get_email_index(self, ids):
        for start in range(0, len(ids), self.max_objects_in_get):
            response = self.call(
                [
                    [
                        "Email/get",
                        {
                            "accountId": self.account_id,
                            "ids": ids[start : start + self.max_objects_in_get],
                            "properties": EMAIL_INDEX_PROPERTIES,
                        },
                        "get",
                    ]
                ]
            )
            yield from response[0][1].get("list", [])

    def import_email(
        self, blob_id: str, mailbox_ids: list[str], keywords: dict, received_at: str | None
    ) -> str:
        email = {"blobId": blob_id, "mailboxIds": {m: True for m in mailbox_ids}, "keywords": keywords}
        if received_at:
            email["receivedAt"] = received_at
        resp = self.call([["Email/import", {"accountId": self.account_id, "emails": {"e": email}}, "0"]])
        args = resp[0][1]
        if "e" in (args.get("created") or {}):
            return args["created"]["e"]["id"]
        err = (args.get("notCreated") or {}).get("e", {})
        if err.get("type") == "alreadyExists" and err.get("existingId"):
            return err["existingId"]
        if err.get("type") in ("overQuota",):
            from emailsync.errors import FatalError

            raise FatalError(f"Destination over quota: {err.get('description', '')}")
        raise PermanentError(f"Email/import rejected: {err.get('type')} {err.get('description', '')}".strip())

    def update_emails(self, patches: dict[str, dict]) -> dict[str, str]:
        errors = {}
        items = list(patches.items())
        for i in range(0, len(items), 100):
            batch = dict(items[i : i + 100])
            resp = self.call([["Email/set", {"accountId": self.account_id, "update": batch}, "0"]])
            for email_id, error in (resp[0][1].get("notUpdated") or {}).items():
                if isinstance(error, dict):
                    error_type = error.get("type", "")
                    description = error.get("description", "")
                    errors[email_id] = f"{error_type}: {description}".strip(": ")
                else:
                    errors[email_id] = str(error)
        return errors

    def add_to_mailboxes(self, email_id: str, mailbox_ids: list[str]) -> bool:
        patch = {f"mailboxIds/{m}": True for m in mailbox_ids}
        resp = self.call([["Email/set", {"accountId": self.account_id, "update": {email_id: patch}}, "0"]])
        return email_id in (resp[0][1].get("updated") or {})

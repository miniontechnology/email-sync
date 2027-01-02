import ssl

import httpx
import pytest

from emailsync.connectors.jmap import (
    CALENDARS,
    CORE,
    MAIL,
    SIEVE,
    SUBMISSION,
    VACATIONRESPONSE,
    JmapClient,
)
from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError
from emailsync.options import Endpoint
from emailsync.settings import managesieve
from emailsync.settings.managesieve import ManageSieveClient


class FakeSieveClient:
    instances = []
    connect_result = True
    connect_error = None
    errcode = b""
    errmsg = b""
    put_result = True
    set_active_result = True
    getscript_errors = {}

    def __init__(self, host, **kwargs):
        self.host = host
        self.kwargs = kwargs
        self.connect_args = None
        self.errcode = type(self).errcode
        self.errmsg = type(self).errmsg
        self.authenticated = True
        self.connect_result = type(self).connect_result
        self.connect_error = type(self).connect_error
        self.put_result = type(self).put_result
        self.set_active_result = type(self).set_active_result
        self.getscript_errors = dict(type(self).getscript_errors)
        self.active = "active"
        self.names = ["inactive"]
        self.logout_called = False
        type(self).instances.append(self)

    def connect(self, **kwargs):
        self.connect_args = kwargs
        if self.connect_error:
            raise self.connect_error
        return self.connect_result

    def get_sieve_capabilities(self):
        return ["fileinto", "vacation"]

    def listscripts(self):
        return self.active, self.names

    def getscript(self, name):
        if name in self.getscript_errors:
            raise self.getscript_errors[name]
        return f"# {name}\n"

    def putscript(self, _name, _content):
        return self.put_result

    def setactive(self, _name):
        return self.set_active_result

    def logout(self):
        self.logout_called = True


@pytest.fixture(autouse=True)
def reset_fake_sieve_client():
    FakeSieveClient.instances = []
    FakeSieveClient.connect_result = True
    FakeSieveClient.connect_error = None
    FakeSieveClient.errcode = b""
    FakeSieveClient.errmsg = b""
    FakeSieveClient.put_result = True
    FakeSieveClient.set_active_result = True
    FakeSieveClient.getscript_errors = {}


@pytest.mark.parametrize(
    ("security", "implicit_tls", "starttls"),
    [("ssl", True, False), ("starttls", False, True), ("none", False, False)],
)
def test_managesieve_login_tls_modes_and_active_script_list(monkeypatch, security, implicit_tls, starttls):
    FakeSieveClient.instances = []
    monkeypatch.setattr(managesieve, "_VerifiedTLSClient", FakeSieveClient)
    endpoint = Endpoint(
        "managesieve",
        host="sieve.example.test",
        username="alice@example.test",
        password="secret",
        security=security,
    )

    client = ManageSieveClient(endpoint).connect()

    sieve = FakeSieveClient.instances[-1]
    assert sieve.kwargs["srvport"] == 4190
    assert sieve.connect_args == {
        "login": "alice@example.test",
        "password": "secret",
        "authz_id": "",
        "starttls": starttls,
        "ssl": implicit_tls,
        "authmech": None,
    }
    assert client.sieve_capabilities == {"fileinto", "vacation"}
    assert client.scripts() == [
        {"name": "active", "content": "# active\n", "active": True},
        {"name": "inactive", "content": "# inactive\n", "active": False},
    ]


@pytest.mark.parametrize("raises_server_error", [False, True])
def test_managesieve_login_errors_separate_username_and_host(monkeypatch, raises_server_error):
    monkeypatch.setattr(managesieve, "_VerifiedTLSClient", FakeSieveClient)
    endpoint = Endpoint(
        "managesieve",
        host="sieve.example.test",
        username="alice@example.test",
        password="secret",
    )
    FakeSieveClient.errcode = b"AUTHENTICATIONFAILED"
    FakeSieveClient.errmsg = b"Invalid credentials"
    if raises_server_error:
        FakeSieveClient.connect_error = managesieve.ManageSieveError("login rejected")
    else:
        FakeSieveClient.connect_result = False

    with pytest.raises(AuthError) as error:
        ManageSieveClient(endpoint).connect()

    assert str(error.value) == (
        "ManageSieve login failed for alice@example.test on sieve.example.test: "
        "AUTHENTICATIONFAILED Invalid credentials"
    )


def test_managesieve_uses_admin_login_and_plain_authzid(monkeypatch):
    FakeSieveClient.instances = []
    monkeypatch.setattr(managesieve, "_VerifiedTLSClient", FakeSieveClient)
    endpoint = Endpoint("managesieve", host="sieve.example.test", username="alice", password="secret")
    endpoint.login_username = "alice%admin"
    endpoint.authzid = "alice"

    ManageSieveClient(endpoint).connect()

    assert FakeSieveClient.instances[-1].connect_args == {
        "login": "alice%admin",
        "password": "secret",
        "authz_id": "alice",
        "starttls": False,
        "ssl": True,
        "authmech": "PLAIN",
    }


def test_managesieve_uses_oauthbearer_token_provider(monkeypatch):
    FakeSieveClient.instances = []
    monkeypatch.setattr(managesieve, "_VerifiedTLSClient", FakeSieveClient)

    class Provider:
        def token(self):
            return "access-token"

    endpoint = Endpoint("managesieve", host="sieve.example.test", username="alice")
    endpoint.token_provider = Provider()

    ManageSieveClient(endpoint).connect()

    assert FakeSieveClient.instances[-1].connect_args["password"] == "access-token"
    assert FakeSieveClient.instances[-1].connect_args["authmech"] == "OAUTHBEARER"


def test_managesieve_maps_auth_network_and_server_rejection_errors(monkeypatch):
    FakeSieveClient.instances = []
    monkeypatch.setattr(managesieve, "_VerifiedTLSClient", FakeSieveClient)
    endpoint = Endpoint("managesieve", host="sieve.example.test", username="alice", password="secret")

    FakeSieveClient.connect_result = False
    FakeSieveClient.errmsg = b"bad credentials"
    with pytest.raises(AuthError, match="bad credentials") as error:
        ManageSieveClient(endpoint).connect()
    assert "secret" not in str(error.value)

    FakeSieveClient.connect_result = True
    FakeSieveClient.connect_error = OSError("Connection refused")
    with pytest.raises(TransientError, match="Connection refused"):
        ManageSieveClient(endpoint).connect()
    FakeSieveClient.connect_error = None

    client = ManageSieveClient(endpoint).connect()
    client.client.put_result = False
    client.client.errmsg = b"unsupported extension"
    with pytest.raises(PermanentError, match="unsupported extension"):
        client.put_script("bad", 'require ["unknown"];\n')

    client.client.set_active_result = False
    with pytest.raises(PermanentError, match="unsupported extension"):
        client.set_active("bad")


def test_managesieve_script_read_failure_isolated_per_name(monkeypatch):
    FakeSieveClient.instances = []
    monkeypatch.setattr(managesieve, "_VerifiedTLSClient", FakeSieveClient)
    client = ManageSieveClient(
        Endpoint("managesieve", host="sieve.example.test", username="alice", password="secret")
    ).connect()
    client.client.active = "unreadable"
    client.client.names = ["unreadable", "readable"]
    client.client.getscript_errors = {"unreadable": PermanentError("corrupt script")}

    assert client.scripts() == [
        {
            "name": "unreadable",
            "error": "ManageSieve GETSCRIPT failed for 'unreadable': corrupt script",
        },
        {"name": "readable", "content": "# readable\n", "active": False},
    ]


def test_managesieve_transient_script_read_failure_still_raises(monkeypatch):
    FakeSieveClient.instances = []
    monkeypatch.setattr(managesieve, "_VerifiedTLSClient", FakeSieveClient)
    client = ManageSieveClient(
        Endpoint("managesieve", host="sieve.example.test", username="alice", password="secret")
    ).connect()
    client.client.names = ["temporary", "readable"]
    client.client.getscript_errors = {"temporary": TransientError("temporary failure")}

    with pytest.raises(TransientError, match="temporary failure"):
        client.scripts()


def test_managesieve_tls_verification_is_enabled_unless_insecure(monkeypatch):
    contexts = []

    class Socket:
        def close(self):
            pass

    class Context:
        def __init__(self, verify):
            self.check_hostname = verify
            self.verify_mode = ssl.CERT_REQUIRED if verify else ssl.CERT_NONE
            self.wrapped = None

        def wrap_socket(self, sock, server_hostname):
            self.wrapped = (sock, server_hostname)
            return Socket()

    verified = Context(True)
    insecure = Context(False)
    monkeypatch.setattr(managesieve.ssl, "create_default_context", lambda: verified)
    monkeypatch.setattr(managesieve.ssl, "_create_unverified_context", lambda: insecure)

    for insecure_tls, expected_context in ((False, verified), (True, insecure)):
        client = managesieve._VerifiedTLSClient("sieve.example.test", insecure_tls=insecure_tls)
        client.sock = Socket()
        client._Client__enable_ssl()
        contexts.append(expected_context)
        assert client.sock is not None

    assert contexts == [verified, insecure]
    assert verified.check_hostname is True
    assert verified.verify_mode == ssl.CERT_REQUIRED
    assert insecure.check_hostname is False
    assert insecure.verify_mode == ssl.CERT_NONE


def jmap_client():
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.primary_accounts = {
        SIEVE: "sieve-account",
        VACATIONRESPONSE: "vacation-account",
        MAIL: "mail-account",
        SUBMISSION: "submission-account",
    }
    client.session = {"capabilities": {SIEVE: {}, VACATIONRESPONSE: {}, SUBMISSION: {}}}
    client.capability = SIEVE
    client.account_id = "sieve-account"
    return client


def test_jmap_sieve_extensions_are_read_from_selected_account_capabilities():
    client = jmap_client()
    client.account_id = "mail-account"
    client.session["accountCapabilities"] = {
        "mail-account": {SIEVE: {"sieveExtensions": ["mail-account-extension"]}},
        "sieve-account": {
            SIEVE: {"sieveExtensions": ["fileinto", "variables", None, 7]},
        },
    }

    assert client.sieve_extensions() == ["fileinto", "variables"]


def test_jmap_sieve_extensions_fall_back_to_session_capability():
    client = jmap_client()
    client.account_id = "mail-account"
    client.session["accountCapabilities"] = {"sieve-account": {SIEVE: {}}}
    client.session["capabilities"][SIEVE] = {"sieveExtensions": ["fileinto", "variables"]}

    assert client.sieve_extensions() == ["fileinto", "variables"]


def test_jmap_sieve_get_downloads_content_and_uses_sieve_capability(monkeypatch):
    client = jmap_client()
    requests = []

    def call(calls, using):
        requests.append((calls, using))
        return [
            [
                "SieveScript/get",
                {
                    "list": [
                        {
                            "id": "script-1",
                            "name": "Rules",
                            "blobId": "blob-1",
                            "isActive": True,
                        }
                    ]
                },
                "0",
            ]
        ]

    downloads = []
    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(
        client,
        "download",
        lambda blob, **kwargs: downloads.append((blob, kwargs)) or b"keep;\n",
    )

    assert client.sieve_scripts() == [
        {
            "id": "script-1",
            "name": "Rules",
            "blobId": "blob-1",
            "isActive": True,
            "content": "keep;\n",
        }
    ]
    assert requests[0][1] == (CORE, SIEVE)
    assert requests[0][0][0][1]["properties"] == ["id", "name", "blobId", "isActive"]
    assert downloads == [("blob-1", {"content_type": "application/sieve", "name": "Rules.sieve"})]


def test_jmap_sieve_set_uploads_blob_and_activates_create_or_update(monkeypatch):
    client = jmap_client()
    uploads = []
    requests = []
    responses = [
        [
            [
                "SieveScript/set",
                {"created": {"script": {"id": "new-id", "isActive": True}}},
                "0",
            ]
        ],
        [["SieveScript/set", {"updated": {"old-id": {"isActive": True}}}, "0"]],
    ]
    monkeypatch.setattr(
        client, "upload", lambda data, content_type: uploads.append((data, content_type)) or "blob"
    )
    monkeypatch.setattr(
        client,
        "call",
        lambda calls, using: requests.append((calls, using)) or responses.pop(0),
    )

    assert client.set_sieve_script("New", "keep;\n", activate=True) == "new-id"
    assert client.set_sieve_script("Old", "stop;\n", "old-id", activate=True) == "old-id"

    assert uploads == [(b"keep;\n", "application/sieve"), (b"stop;\n", "application/sieve")]
    create = requests[0][0][0][1]
    assert create["create"] == {"script": {"name": "New", "blobId": "blob"}}
    assert create["onSuccessActivateScript"] == "#script"
    update = requests[1][0][0][1]
    assert update["update"] == {"old-id": {"name": "Old", "blobId": "blob"}}
    assert update["onSuccessActivateScript"] == "old-id"
    assert all(using == (CORE, SIEVE) for _calls, using in requests)


def test_jmap_sieve_update_accepts_null_acknowledgements(monkeypatch):
    client = jmap_client()
    responses = [
        [["SieveScript/set", {"updated": {"old-id": None}}, "0"]],
        [["SieveScript/set", {"updated": {"old-id": None}}, "0"]],
    ]
    requests = []
    monkeypatch.setattr(
        client,
        "upload",
        lambda _data, _content_type: "blob",
    )
    monkeypatch.setattr(
        client,
        "call",
        lambda calls, using: requests.append((calls, using)) or responses.pop(0),
    )

    assert client.set_sieve_script("Old", "keep;", "old-id") == "old-id"
    assert client.set_sieve_script("Old", "keep;", "old-id", activate=True) == "old-id"
    assert requests[1][0][0][1]["onSuccessActivateScript"] == "old-id"


def test_jmap_sieve_activate_and_deactivate_use_set_arguments(monkeypatch):
    client = jmap_client()
    requests = []
    monkeypatch.setattr(
        client,
        "call",
        lambda calls, using: (
            requests.append((calls, using))
            or [
                [
                    "SieveScript/set",
                    {
                        "updated": (
                            {"script-id": {"isActive": True}}
                            if "onSuccessActivateScript" in calls[0][1]
                            else {}
                        )
                    },
                    "0",
                ]
            ]
        ),
    )

    client.activate_sieve_script("script-id")
    client.deactivate_sieve_script()

    assert requests[0][0][0][1] == {
        "accountId": "sieve-account",
        "onSuccessActivateScript": "script-id",
    }
    assert requests[1][0][0][1] == {
        "accountId": "sieve-account",
        "onSuccessDeactivateScript": True,
    }
    assert all(using == (CORE, SIEVE) for _calls, using in requests)


def test_jmap_sieve_activation_accepts_null_acknowledgement(monkeypatch):
    client = jmap_client()
    requests = []
    monkeypatch.setattr(
        client,
        "call",
        lambda calls, using: (
            requests.append((calls, using)) or [["SieveScript/set", {"updated": {"script-id": None}}, "0"]]
        ),
    )

    assert client.activate_sieve_script("script-id") is True
    assert len(requests) == 1


@pytest.mark.parametrize("confirmed_active", [True, False])
def test_jmap_sieve_activation_confirms_inconclusive_acknowledgement(monkeypatch, confirmed_active):
    client = jmap_client()
    requests = []

    def call(calls, using):
        requests.append((calls, using))
        if len(requests) == 1:
            return [["SieveScript/set", {"updated": {"script-id": {"isActive": False}}}, "0"]]
        return [
            [
                "SieveScript/get",
                {"list": [{"id": "script-id", "isActive": confirmed_active}]},
                "1",
            ]
        ]

    monkeypatch.setattr(client, "call", call)

    if confirmed_active:
        assert client.activate_sieve_script("script-id") is True
    else:
        with pytest.raises(PermanentError, match="did not activate"):
            client.activate_sieve_script("script-id")
    assert requests[1][0][0][0] == "SieveScript/get"
    assert requests[1][0][0][1]["ids"] == ["script-id"]
    assert requests[1][0][0][1]["properties"] == ["isActive"]


def test_jmap_vacation_get_and_set_use_only_vacation_properties(monkeypatch):
    client = jmap_client()
    client.primary_accounts[VACATIONRESPONSE] = "vacation-account"
    requests = []
    responses = [
        [
            [
                "VacationResponse/get",
                {"list": [{"id": "singleton", "isEnabled": True, "textBody": "Away"}]},
                "0",
            ]
        ],
        [["VacationResponse/set", {"updated": {"singleton": {}}}, "0"]],
    ]
    monkeypatch.setattr(
        client,
        "call",
        lambda calls, using: requests.append((calls, using)) or responses.pop(0),
    )

    assert client.vacation_response()["textBody"] == "Away"
    client.set_vacation_response(
        {
            "isEnabled": False,
            "subject": "Away",
            "textBody": "Text",
            "htmlBody": "<p>HTML</p>",
            "fromDate": "2025-01-01T00:00:00Z",
            "toDate": None,
            "id": "ignored",
        }
    )

    assert requests[0][0][0][0] == "VacationResponse/get"
    assert requests[0][1] == (CORE, VACATIONRESPONSE)
    assert requests[1][0][0][1]["update"] == {
        "singleton": {
            "isEnabled": False,
            "subject": "Away",
            "textBody": "Text",
            "htmlBody": "<p>HTML</p>",
            "fromDate": "2025-01-01T00:00:00Z",
            "toDate": None,
        }
    }
    assert requests[1][1] == (CORE, VACATIONRESPONSE)


def test_jmap_identity_get_and_set_update_only_signature_fields(monkeypatch):
    client = jmap_client()
    requests = []
    responses = [
        [
            [
                "Identity/get",
                {"list": [{"id": "identity-1", "email": "alice@example.test"}]},
                "0",
            ]
        ],
        [["Identity/set", {"updated": {"identity-1": {}}}, "0"]],
    ]
    monkeypatch.setattr(
        client,
        "call",
        lambda calls, using: requests.append((calls, using)) or responses.pop(0),
    )

    assert client.identities()[0]["email"] == "alice@example.test"
    client.set_identity_signatures("identity-1", "Plain", "<b>HTML</b>")

    assert requests[0][0][0][0] == "Identity/get"
    assert requests[0][1] == (CORE, SUBMISSION)
    assert requests[0][0][0][1]["accountId"] == "submission-account"
    assert requests[1][0][0][1]["update"] == {
        "identity-1": {"textSignature": "Plain", "htmlSignature": "<b>HTML</b>"}
    }
    assert requests[1][1] == (CORE, SUBMISSION)


def test_jmap_settings_connect_requires_sieve_capability(monkeypatch):
    response = httpx.Response(
        200,
        json={
            "primaryAccounts": {CALENDARS: "calendar-account"},
            "capabilities": {},
            "apiUrl": "https://jmap.example.test/api",
            "uploadUrl": "https://jmap.example.test/upload/{accountId}",
        },
    )
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(lambda _request: response))

    with pytest.raises(PermanentError, match="does not advertise the Sieve capability"):
        client.connect(SIEVE)
    client.close()


@pytest.mark.parametrize("kind", ["rateLimit", "tooManyRequests"])
def test_jmap_method_rate_limits_are_throttled(kind):
    client = jmap_client()
    client.api_url = "https://jmap.example.test/api"
    client.http.close()
    client.http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"methodResponses": [["error", {"type": kind, "description": "slow down"}, "0"]]},
                request=request,
            )
        )
    )

    with pytest.raises(ThrottledError) as caught:
        client.call([["Email/get", {}, "0"]])

    assert caught.value.retry_after is None
    client.close()


def test_jmap_http_retry_after_is_preserved():
    client = jmap_client()
    client.api_url = "https://jmap.example.test/api"
    client.http.close()
    client.http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                429,
                headers={"Retry-After": "7"},
                request=request,
            )
        )
    )

    with pytest.raises(ThrottledError) as caught:
        client.call([["Email/get", {}, "0"]])

    assert caught.value.retry_after == 7
    client.close()


def test_jmap_reconnect_preserves_settings_capability(monkeypatch):
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    response_body = {
        "primaryAccounts": {SIEVE: "sieve-account"},
        "capabilities": {SIEVE: {}},
        "apiUrl": "https://jmap.example.test/api",
        "uploadUrl": "https://jmap.example.test/upload/{accountId}",
    }
    monkeypatch.setattr(
        client,
        "_new_http",
        lambda: httpx.Client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=response_body))
        ),
    )
    client.capability = SIEVE

    client.reconnect()

    assert client.capability == SIEVE
    assert client.account_id == "sieve-account"
    client.close()

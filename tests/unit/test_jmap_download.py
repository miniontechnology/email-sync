import httpx
import pytest

from emailsync.connectors.jmap import CORE, MAIL, JmapClient
from emailsync.errors import PermanentError
from emailsync.options import Endpoint


def test_download_substitutes_session_url_template():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"message bytes")

    client = JmapClient(Endpoint("jmap", url="https://mail.example"))
    client.account_id = "account one"
    client.download_url = "https://mail.example/download/{accountId}/{blobId}?type={type}&name={name}"
    client.http = httpx.Client(transport=httpx.MockTransport(handler))

    assert client.download("blob/one") == b"message bytes"
    request = requests[0]
    assert request.url.raw_path.startswith(b"/download/account%20one/blob%2Fone?")
    assert request.url.params["type"] == "message/rfc822"
    assert request.url.params["name"] == "message.eml"
    client.close()


def test_connect_reads_max_size_upload_from_core_capability():
    session = {
        "primaryAccounts": {MAIL: "account"},
        "apiUrl": "https://mail.example/api",
        "uploadUrl": "https://mail.example/upload/{accountId}",
        "capabilities": {CORE: {"maxSizeUpload": 12345}},
    }
    client = JmapClient(Endpoint("jmap", url="https://mail.example"))
    client.http.close()
    client.http = httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=session))
    )

    assert client.connect().max_size_upload == 12345
    client.close()


def test_upload_rejects_oversized_blob_before_post():
    requests = []
    client = JmapClient(Endpoint("jmap", url="https://mail.example"))
    client.account_id = "account"
    client.upload_url = "https://mail.example/upload/account"
    client.max_size_upload = 1
    client.http.close()
    client.http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: requests.append(request) or httpx.Response(200, json={"blobId": "id"})
        )
    )

    with pytest.raises(PermanentError, match="Message is 0.0 MB"):
        client.upload(b"oversized")

    assert requests == []
    client.close()


def test_upload_http_413_error_includes_message_size():
    client = JmapClient(Endpoint("jmap", url="https://mail.example"))
    client.account_id = "account"
    client.upload_url = "https://mail.example/upload/account"
    raw = b"x" * (2 * 1024 * 1024)
    client.http.close()
    client.http = httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(413, text="payload too large"))
    )

    with pytest.raises(PermanentError) as error:
        client.upload(raw)

    assert "2.0 MB" in str(error.value)
    assert "payload too large" in str(error.value)
    client.close()

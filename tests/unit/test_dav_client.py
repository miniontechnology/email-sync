import xml.etree.ElementTree as ET

import httpx
import pytest

from emailsync.connectors.dav import CARDDAV, DavClient, _auth_for, _propfind_xml, _safe_url
from emailsync.errors import (
    CollectionCreateRefused,
    FatalError,
    PermanentError,
    TransientError,
    classify,
)
from emailsync.options import Endpoint


def test_redirects_strip_userinfo_and_auth_only_on_same_host_secure_upgrade():
    base = "http://dav.example.test:8080/"
    assert _safe_url("https://alice:secret@dav.example.test/dav/") == "https://dav.example.test/dav/"
    assert _auth_for("https://dav.example.test/dav/", base, ("alice", "secret")) == ("alice", "secret")
    assert _auth_for("http://dav.example.test/dav/", "https://dav.example.test/", ("alice", "secret")) is None
    assert _auth_for("https://other.example.test/dav/", base, ("alice", "secret")) is None


def test_icloud_shared_auth_is_limited_to_https_icloud_hosts():
    auth = ("alice", "secret")
    base = "https://contacts.icloud.com/"

    assert _auth_for("https://p42-contacts.icloud.com/x", base, auth) == auth
    assert _auth_for("http://p42-contacts.icloud.com/", base, auth) is None
    assert _auth_for("https://icloud.com.evil.com/", base, auth) is None
    assert _auth_for("https://evil.com/", base, auth) is None
    assert (
        _auth_for(
            "https://p42-contacts.icloud.com/x",
            "https://dav.example.test/",
            auth,
        )
        is None
    )


def test_dav_client_accepts_endpoint_base_with_user_credentials():
    client = DavClient(
        Endpoint("carddav", url="https://dav.example.test", username="alice", password="secret")
    )
    try:
        assert client.auth == ("alice", "secret")
        assert client.base == "https://dav.example.test/"
    finally:
        client.close()


def test_dav_client_update_uses_if_match_and_returns_false_for_stale_etag():
    requests = []
    statuses = iter((204, 412))

    def handler(request):
        requests.append(request)
        return httpx.Response(next(statuses), request=request)

    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    client.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        href = "https://dav.example.test/addressbook/person.vcf"
        assert client.update(href, b"updated card", '"old-etag"') is True
        assert client.update(href, b"stale card", '"old-etag"') is False
        assert [request.headers["If-Match"] for request in requests] == ['"old-etag"', '"old-etag"']
        assert [request.content for request in requests] == [b"updated card", b"stale card"]
    finally:
        client.close()


def test_dav_client_put_returns_created_url_and_false_when_it_exists():
    requests = []
    statuses = iter((201, 204, 412))

    def handler(request):
        requests.append(request)
        return httpx.Response(next(statuses), request=request)

    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    client.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        collection = {"href": "https://dav.example.test/addressbook/"}
        assert client.put(collection, "person-1.vcf", b"card") == (
            "https://dav.example.test/addressbook/person-1.vcf"
        )
        assert client.put(collection, "person-1.vcf", b"card") == (
            "https://dav.example.test/addressbook/person-1.vcf"
        )
        assert client.put(collection, "person-1.vcf", b"card") is False
        assert requests[0].headers["If-None-Match"] == "*"
    finally:
        client.close()


@pytest.mark.parametrize(
    ("status", "error"),
    [(403, PermanentError), (409, PermanentError), (503, TransientError), (507, FatalError)],
)
def test_dav_client_put_classifies_error_statuses(status, error):
    def handler(request):
        return httpx.Response(status, request=request)

    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    client.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        with pytest.raises(error, match=f"HTTP {status}|{status}"):
            client.put({"href": "https://dav.example.test/addressbook/"}, "person.vcf", b"card")
    finally:
        client.close()


def test_dav_client_get_and_conditional_delete_handle_missing_and_stale_objects():
    requests = []
    responses = iter(
        (
            (200, {"ETag": '"etag-1"'}, b"vCard"),
            (404, {}, b""),
            (204, {}, b""),
            (412, {}, b""),
            (404, {}, b""),
        )
    )

    def handler(request):
        requests.append(request)
        status, headers, content = next(responses)
        return httpx.Response(status, headers=headers, content=content, request=request)

    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    client.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    href = "https://dav.example.test/addressbook/person-1.vcf"
    try:
        assert client.get(href) == ('"etag-1"', "vCard")
        assert client.get(href) is None
        assert client.delete(href, '"etag-1"') is True
        assert client.delete(href, '"etag-1"') is False
        assert client.delete(href, None) is True
        assert requests[2].headers["If-Match"] == '"etag-1"'
        assert requests[3].headers["If-Match"] == '"etag-1"'
        assert "If-Match" not in requests[4].headers
    finally:
        client.close()


@pytest.mark.parametrize(
    ("status", "kind", "collection_type", "method"),
    [
        (403, "carddav", "address book", "MKCOL"),
        (405, "carddav", "address book", "MKCOL"),
        (501, "carddav", "address book", "MKCOL"),
        (403, "caldav", "calendar", "MKCALENDAR"),
        (405, "caldav", "calendar", "MKCALENDAR"),
        (501, "caldav", "calendar", "MKCALENDAR"),
    ],
)
def test_dav_client_collection_creation_refusal_is_permanent(status, kind, collection_type, method):
    client = DavClient(Endpoint(kind, url="https://dav.example.test"), kind)
    client.discover = lambda: ("https://dav.example.test/addressbooks/", [])
    methods = []

    def handler(request):
        methods.append(request.method)
        return httpx.Response(status, request=request)

    client.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        with pytest.raises(CollectionCreateRefused) as exc:
            client.create_collection("Friends")

        assert str(exc.value) == (
            f"Destination refused to create {collection_type} 'Friends' (HTTP {status})"
        )
        assert issubclass(classify(exc.value), PermanentError)
        assert methods == [method]
    finally:
        client.close()


def test_dav_client_collection_creation_409_is_not_a_refusal():
    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    client.discover = lambda: ("https://dav.example.test/addressbooks/", [])
    client.http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(409, request=request)),
        follow_redirects=False,
    )
    try:
        with pytest.raises(TransientError):
            client.create_collection("Friends")
    finally:
        client.close()


def test_dav_client_created_address_book_carries_advertised_versions(monkeypatch):
    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    client.discover = lambda: ("https://dav.example.test/addressbooks/", [])
    xml = (
        f'<d:multistatus xmlns:d="DAV:" xmlns:card="{CARDDAV}">'
        "<d:response><d:href>/addressbooks/Friends</d:href><d:propstat><d:prop>"
        "<d:displayname>Friends</d:displayname><card:supported-address-data>"
        '<card:address-data-type content-type="text/vcard" version="3.0"/>'
        '<card:address-data-type content-type="text/vcard" version="4.0"/>'
        "</card:supported-address-data></d:prop></d:propstat></d:response></d:multistatus>"
    )

    def request(method, url, **_kwargs):
        status, body = (201, "") if method == "MKCOL" else (207, xml)
        return httpx.Response(status, text=body, request=httpx.Request(method, url))

    monkeypatch.setattr(client, "_request", request)
    try:
        collection = client.create_collection("Friends")
        assert collection["displayname"] == "Friends"
        assert collection["vcard_versions"] == ("3.0", "4.0")
    finally:
        client.close()


def test_carddav_discovery_requests_and_parses_supported_address_data():
    body = _propfind_xml("carddav")
    root = ET.fromstring(body)

    assert root.find(f".//{{{CARDDAV}}}supported-address-data") is not None
    assert ET.fromstring(_propfind_xml("caldav")).find(f".//{{{CARDDAV}}}supported-address-data") is None

    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    node = ET.fromstring(
        f'<d:response xmlns:d="DAV:" xmlns:card="{CARDDAV}">'
        "<d:propstat><d:prop><card:supported-address-data>"
        '<card:address-data-type content-type="text/vcard" version="3.0"/>'
        '<card:address-data-type content-type="text/vcard" version="4.0"/>'
        '<card:address-data-type content-type="text/calendar" version="2.0"/>'
        "</card:supported-address-data></d:prop></d:propstat></d:response>"
    )
    try:
        collection = client._collection("https://dav.example.test/addressbooks/friends/", node)
        assert collection["vcard_versions"] == ("3.0", "4.0")

        only_v3 = ET.fromstring(
            f'<d:response xmlns:d="DAV:" xmlns:card="{CARDDAV}">'
            "<d:propstat><d:prop><card:supported-address-data>"
            '<card:address-data-type content-type="text/vcard" version="3.0"/>'
            "</card:supported-address-data></d:prop></d:propstat></d:response>"
        )
        assert client._collection("https://dav.example.test/addressbooks/legacy/", only_v3)[
            "vcard_versions"
        ] == ("3.0",)

        missing = ET.fromstring('<d:response xmlns:d="DAV:"/>')
        assert client._collection("https://dav.example.test/addressbooks/default/", missing)[
            "vcard_versions"
        ] == ("3.0",)
    finally:
        client.close()


def test_caldav_collection_does_not_include_vcard_versions():
    client = DavClient(Endpoint("caldav", url="https://dav.example.test"), "caldav")
    node = ET.fromstring('<d:response xmlns:d="DAV:"/>')
    try:
        assert "vcard_versions" not in client._collection(
            "https://dav.example.test/calendars/personal/", node
        )
    finally:
        client.close()


def test_strict_listing_rejects_missing_multiget_objects():
    collection = "https://dav.example.test/addressbook/"
    requested = []

    def handler(request):
        if request.method == "PROPFIND":
            body = (
                '<d:multistatus xmlns:d="DAV:">'
                "<d:response><d:href>/addressbook/</d:href></d:response>"
                "<d:response><d:href>/addressbook/one.vcf</d:href>"
                '<d:propstat><d:prop><d:getetag>"one"</d:getetag></d:prop></d:propstat></d:response>'
                "<d:response><d:href>/addressbook/two.vcf</d:href>"
                '<d:propstat><d:prop><d:getetag>"two"</d:getetag></d:prop></d:propstat></d:response>'
                "</d:multistatus>"
            )
            return httpx.Response(207, text=body, request=request)
        requested.extend(request.url.path for _ in [0])
        body = (
            '<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
            "<d:response><d:href>/addressbook/one.vcf</d:href>"
            '<d:propstat><d:prop><d:getetag>"one"</d:getetag>'
            "<card:address-data>BEGIN:VCARD\\r\\nUID:one\\r\\nEND:VCARD</card:address-data>"
            "</d:prop></d:propstat></d:response></d:multistatus>"
        )
        return httpx.Response(207, text=body, request=request)

    client = DavClient(Endpoint("carddav", url="https://dav.example.test"))
    client.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        with pytest.raises(TransientError, match="incomplete DAV listing: 1 of 2 objects missing"):
            client.list_objects(collection, strict=True)
        assert requested == ["/addressbook/"]
    finally:
        client.close()

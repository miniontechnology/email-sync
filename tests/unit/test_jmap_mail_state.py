import json

import httpx
import pytest

from emailsync import db
from emailsync.connectors.jmap import JmapClient, JmapError, keywords_to_flags
from emailsync.errors import TransientError
from emailsync.mail.cache import MailCache
from emailsync.mail.dest import JmapDest
from emailsync.mail.index import DestIndex
from emailsync.mail.state import DestCopy, StateChange
from emailsync.options import Endpoint, Options


def test_keywords_to_flags_normalizes_system_and_custom_keywords():
    assert keywords_to_flags({"$seen": True, "$forwarded": True, "Custom": True}) == frozenset(
        {"\\seen", "$forwarded", "custom"}
    )


def test_jmap_state_updates_use_keyword_and_mailbox_patches_and_map_errors():
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.extend(payload["methodCalls"])
        return httpx.Response(
            200,
            json={
                "methodResponses": [
                    [
                        "Email/set",
                        {"notUpdated": {"email-1": {"type": "invalidProperties"}}},
                        "0",
                    ]
                ]
            },
        )

    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    client.account_id = "account"
    client.api_url = "https://jmap.example.test/api"
    destination = JmapDest(Endpoint("jmap", url="https://jmap.example.test"), Options())
    destination.client = client
    destination.path_to_id = {"INBOX": "mailbox-inbox", "Work": "mailbox-work"}
    copy = DestCopy("email-1", frozenset({"INBOX"}), frozenset({"\\seen"}))
    change = StateChange(
        "source|1|1",
        [copy],
        [(copy, frozenset({"\\flagged"}), frozenset({"\\seen"}))],
        ["Work"],
        ["INBOX"],
    )
    try:
        errors = destination.apply_state([change], retry=lambda operation: operation())
    finally:
        destination.close()

    assert seen == [
        [
            "Email/set",
            {
                "accountId": "account",
                "update": {
                    "email-1": {
                        "keywords/$flagged": True,
                        "keywords/$seen": None,
                        "mailboxIds/mailbox-work": True,
                        "mailboxIds/mailbox-inbox": None,
                    }
                },
            },
            "0",
        ]
    ]
    assert isinstance(errors["source|1|1"], JmapError)
    assert str(errors["source|1|1"]) == "invalidProperties"


def test_update_emails_batches_at_most_one_hundred_updates():
    batch_sizes = []

    def handler(request):
        batch_sizes.append(len(json.loads(request.content)["methodCalls"][0][1]["update"]))
        return httpx.Response(
            200,
            json={"methodResponses": [["Email/set", {"updated": {}}, "0"]]},
        )

    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    client.account_id = "account"
    client.api_url = "https://jmap.example.test/api"
    try:
        assert client.update_emails({f"id-{i}": {"keywords/$seen": True} for i in range(205)}) == {}
    finally:
        client.close()
    assert batch_sizes == [100, 100, 5]


def test_email_index_requests_keywords_property():
    calls = []

    def handler(request):
        calls.extend(json.loads(request.content)["methodCalls"])
        return httpx.Response(
            200,
            json={
                "methodResponses": [
                    ["Email/query", {"ids": []}, "0"],
                    ["Email/get", {"list": []}, "1"],
                ]
            },
        )

    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    client.account_id = "account"
    client.api_url = "https://jmap.example.test/api"
    try:
        list(client.iter_email_index())
    finally:
        client.close()
    assert "keywords" in calls[1][1]["properties"]


def _email_index_client(monkeypatch, email_ids, on_page=None):
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.account_id = "account"
    calls = []

    def call(method_calls):
        query = method_calls[0][1]
        calls.append(query)
        ids = list(email_ids)
        if "anchor" in query:
            if query["anchor"] not in ids:
                raise JmapError("JMAP anchorNotFound")
            start = ids.index(query["anchor"]) + query["anchorOffset"]
        else:
            start = query["position"]
        page_ids = ids[start : start + query["limit"]]
        if on_page:
            on_page(query, page_ids, email_ids)
        available = set(email_ids)
        return [
            ["Email/query", {"ids": page_ids}, "q"],
            ["Email/get", {"list": [{"id": item} for item in page_ids if item in available]}, "g"],
        ]

    monkeypatch.setattr(client, "call", call)
    return client, calls


def test_email_index_anchor_paging_keeps_remaining_emails_after_page_change(monkeypatch):
    email_ids = ["a", "b", "c", "d", "e", "f"]
    changed = False

    def destroy_read_item(query, page_ids, current_ids):
        nonlocal changed
        if not query.get("anchor") and page_ids and not changed:
            current_ids.remove("a")
            changed = True

    client, calls = _email_index_client(monkeypatch, email_ids, destroy_read_item)
    try:
        iterator = client.iter_email_index(page=2)
        first = next(iterator)
        assert first["id"] == "b"
        assert len(calls) == 1
        ids = [first["id"], *(item["id"] for item in iterator)]
    finally:
        client.close()

    assert ids == ["b", "c", "d", "e", "f"]
    assert len(ids) == len(set(ids))
    assert calls[1] == {
        "accountId": "account",
        "position": 0,
        "limit": 2,
        "sort": [{"property": "receivedAt", "isAscending": True}],
        "collapseThreads": False,
        "anchor": "b",
        "anchorOffset": 1,
    }


def test_email_index_continues_when_server_clamps_page_size(monkeypatch):
    email_ids = ["a", "b", "c", "d", "e"]
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.account_id = "account"
    client.max_objects_in_get = 5
    queries = []

    def call(method_calls):
        query = method_calls[0][1]
        queries.append(query)
        if "anchor" in query:
            start = email_ids.index(query["anchor"]) + query["anchorOffset"]
        else:
            start = query["position"]
        page_ids = email_ids[start : start + 2]
        return [
            ["Email/query", {"ids": page_ids}, "q"],
            ["Email/get", {"list": [{"id": item} for item in page_ids]}, "g"],
        ]

    monkeypatch.setattr(client, "call", call)
    try:
        items = list(client.iter_email_index(page=5))
    finally:
        client.close()

    assert [item["id"] for item in items] == email_ids
    assert len(queries) == 4
    assert [query.get("anchor") for query in queries] == [None, "b", "d", "e"]


def _anchor_not_found_client(monkeypatch):
    email_ids = ["a", "b", "c", "d"]
    anchor_error_raised = False
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.account_id = "account"
    client.max_objects_in_get = 2

    def call(method_calls):
        nonlocal anchor_error_raised
        name, args, _tag = method_calls[0]
        if name == "Email/get" and args.get("ids") == []:
            return [["Email/get", {"state": "S1", "list": []}, "state"]]
        if name == "Email/query" and args.get("anchor") == "b" and not anchor_error_raised:
            email_ids.remove("b")
            anchor_error_raised = True
            raise JmapError("JMAP anchorNotFound")

        if "anchor" in args:
            start = email_ids.index(args["anchor"]) + args["anchorOffset"]
        else:
            start = args["position"]
        page_ids = email_ids[start : start + args["limit"]]
        page = [
            {
                "id": email_id,
                "messageId": [f"<{email_id}@example.test>"],
                "mailboxIds": {"mailbox-inbox": True},
                "keywords": {},
            }
            for email_id in page_ids
        ]
        return [
            ["Email/query", {"ids": page_ids}, "q"],
            ["Email/get", {"list": page}, "g"],
        ]

    monkeypatch.setattr(client, "call", call)
    return client


def _destination_with_index_folders(client, cache=None):
    destination = JmapDest(Endpoint("jmap", url="https://jmap.example.test"), Options())
    destination.client = client

    def refresh_folders():
        destination.path_to_id = {"INBOX": "mailbox-inbox"}
        destination.id_to_path = {"mailbox-inbox": "INBOX"}
        destination.role_to_path = {}

    destination.refresh_folders = refresh_folders
    destination.cache = cache
    return destination


def _assert_restart_index(index):
    assert index.size() == 3
    assert set(index.entries()) == {"a", "c", "d"}
    assert all(len(copies) == 1 for copies in index.entries().values())


def test_jmap_dest_uncached_index_discards_entries_before_anchor_restart(monkeypatch):
    monkeypatch.setattr("emailsync.mail.dest.key_from_jmap", lambda item: item["id"])
    client = _anchor_not_found_client(monkeypatch)
    destination = _destination_with_index_folders(client)
    index = DestIndex()
    try:
        destination.index_all(index)
    finally:
        client.close()

    _assert_restart_index(index)


def test_jmap_dest_cached_rebuild_discards_items_before_anchor_restart(tmp_path, monkeypatch):
    monkeypatch.setattr("emailsync.mail.dest.key_from_jmap", lambda item: item["id"])
    store = db.Store(tmp_path / "anchor-restart-cache.db")
    job_id = store.create_job("JMAP", {}, None)
    cache = MailCache(store, job_id, "dest", full=True)
    client = _anchor_not_found_client(monkeypatch)
    destination = _destination_with_index_folders(client, cache)
    index = DestIndex()
    try:
        destination.index_all(index)
    finally:
        client.close()

    _assert_restart_index(index)
    assert set(store.get_mail_cache_items(job_id, "dest", "*")) == {"a", "c", "d"}


def test_email_index_keeps_yielded_ids_when_restarting_without_callback(monkeypatch):
    email_ids = ["a", "b", "c", "d", "e"]
    anchor_error_raised = False
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.account_id = "account"
    calls = []

    def call(method_calls):
        nonlocal anchor_error_raised
        query = method_calls[0][1]
        calls.append(query)
        if query.get("anchor") == "b" and not anchor_error_raised:
            email_ids.remove("b")
            anchor_error_raised = True
        ids = list(email_ids)
        if "anchor" in query:
            if query["anchor"] not in ids:
                raise JmapError("JMAP anchorNotFound")
            start = ids.index(query["anchor"]) + query["anchorOffset"]
        else:
            start = query["position"]
        page_ids = ids[start : start + query["limit"]]
        return [
            ["Email/query", {"ids": page_ids}, "q"],
            ["Email/get", {"list": [{"id": item} for item in page_ids]}, "g"],
        ]

    monkeypatch.setattr(client, "call", call)
    try:
        items = list(client.iter_email_index(page=2))
    finally:
        client.close()

    ids = [item["id"] for item in items]
    assert len(ids) == len(set(ids))
    assert ids == ["a", "b", "c", "d", "e"]
    assert all(ids.count(email_id) == 1 for email_id in email_ids)
    assert sum("anchor" not in query for query in calls) == 2


def test_email_index_raises_transient_after_three_anchor_not_found_scans(monkeypatch):
    client, calls = _email_index_client(
        monkeypatch,
        ["a", "b", "c"],
        lambda query, _page_ids, _ids: None,
    )
    original_call = client.call
    restarts = []

    def persistent_anchor_error(method_calls):
        query = method_calls[0][1]
        if "anchor" in query:
            calls.append(query)
            raise JmapError("JMAP anchorNotFound")
        return original_call(method_calls)

    monkeypatch.setattr(client, "call", persistent_anchor_error)
    try:
        with pytest.raises(TransientError, match="after 3 scan attempts"):
            list(client.iter_email_index(page=2, on_restart=lambda: restarts.append(None)))
    finally:
        client.close()

    assert sum("anchor" not in query for query in calls) == 3
    assert sum("anchor" in query for query in calls) == 3
    assert len(restarts) == 2


def test_incremental_email_helpers_use_the_mail_index_properties(monkeypatch):
    client = JmapClient(Endpoint("jmap", url="https://jmap.example.test"))
    client.account_id = "account"
    client.max_objects_in_get = 1
    calls = []

    def call(method_calls):
        name, args, _tag = method_calls[0]
        calls.append((name, args))
        if name == "Email/get" and args.get("ids") == []:
            return [["Email/get", {"state": "S0", "list": []}, "state"]]
        if name == "Email/changes":
            return [
                [
                    "Email/changes",
                    {
                        "created": ["email-1"],
                        "updated": [],
                        "destroyed": [],
                        "newState": "S1",
                        "hasMoreChanges": False,
                    },
                    "changes",
                ]
            ]
        return [["Email/get", {"list": [{"id": args["ids"][0]}]}, "get"]]

    monkeypatch.setattr(client, "call", call)
    try:
        assert client.email_state() == "S0"
        changes = client.email_changes("S0")
        assert changes["newState"] == "S1"
        assert [item["id"] for item in client.get_email_index(["email-1", "email-2"])] == [
            "email-1",
            "email-2",
        ]
    finally:
        client.close()

    assert calls[0][1]["ids"] == []
    assert calls[1][1]["sinceState"] == "S0"
    assert all("keywords" in args["properties"] for name, args in calls[2:] if name == "Email/get")

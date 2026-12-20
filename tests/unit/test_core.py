import imaplib
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from emailsync.crypto import SecretBox
from emailsync.db import DONE, FAILED, Store
from emailsync.errors import (
    AuthError,
    DailyLimitError,
    FatalError,
    PermanentError,
    ThrottledError,
    TransientError,
    backoff,
    classify,
    retry_after_seconds,
    wrap,
)
from emailsync.mail.fingerprint import key_from_jmap, normalize_message_id, summary_from_headers
from emailsync.mail.folders import Folder, gmail_targets, map_source_folder, parse_folder_map
from emailsync.mail.index import DestIndex
from emailsync.options import Endpoint, JobConfig, Options


def test_fingerprint_normalizes_message_id_and_jmap_key_matches_headers():
    assert normalize_message_id(" <one@EXAMPLE> ") == "one@EXAMPLE"
    header = (
        b"Message-ID: <msg@example.test>\r\nDate: Tue, 01 Jan 2019 12:00:00 +0000\r\n"
        b"From: Person <p@example.test>\r\nTo: x@example.test\r\nSubject: Test\r\n\r\n"
    )
    jmap = {
        "messageId": ["<msg@example.test>"],
        "sentAt": "2019-01-01T12:00:00Z",
        "from": [{"email": "p@example.test"}],
        "to": [{"email": "x@example.test"}],
        "subject": "Test",
    }
    assert summary_from_headers(header)["key"] == key_from_jmap(jmap)


def test_fingerprint_decodes_subject_and_falls_back_without_message_id():
    header = (
        b"Date: Tue, 01 Jan 2019 12:00:00 +0000\r\nFrom: Person <p@example.test>\r\n"
        b"To: x@example.test\r\nSubject: =?utf-8?b?SMOpbGxv?=\r\n\r\n"
    )
    summary = summary_from_headers(header)
    assert summary["subject"] == "Héllo"
    assert summary["key"].startswith("fp:")


def test_folder_mapping_and_gmail_targets():
    options = Options(folder_map={"Old": "New"}, exclude_folders=["Blocked"], archive_target="@archive")
    assert map_source_folder(Folder("INBOX.Work", "."), options) == "Work"
    assert map_source_folder(Folder("Old"), options) == "New"
    assert map_source_folder(Folder("Blocked"), options) is None
    assert gmail_targets(["\\Inbox", "\\Starred", "Projects"], options) == (["@inbox", "Projects"], True)
    assert gmail_targets([], options)[0] == ["@archive"]
    assert parse_folder_map("Old => New\nSkip =>\n# ignored") == {"Old": "New", "Skip": ""}


def test_dest_index_counts_duplicate_keys_per_folder_and_account():
    index = DestIndex()
    index.add("Inbox", "mid:x")
    assert index.decide("mid:x", ["Inbox"]) == []
    assert index.decide("mid:x", ["Inbox"]) == ["Inbox"]
    account = DestIndex("account")
    account.add("Inbox", "mid:x")
    assert account.decide("mid:x", ["Archive"]) == []
    assert account.decide("mid:x", ["Archive"]) == ["Archive"]


def test_error_classification_and_backoff():
    assert classify(TimeoutError()) is TransientError
    assert classify(RuntimeError("Login failed")) is AuthError
    assert classify(RuntimeError("mailbox full")) is FatalError
    assert classify(RuntimeError("bad message")) is PermanentError
    assert classify(RuntimeError("rate limit")) is ThrottledError
    assert isinstance(ThrottledError("rate limited"), TransientError)
    assert all(2 ** (attempt - 1) <= backoff(attempt) <= 2**attempt for attempt in range(1, 5))


def test_daily_limit_and_overquota_classification():
    gmail_limit = RuntimeError("[OVERQUOTA] Account exceeded command or bandwidth limits")

    assert classify(gmail_limit) is DailyLimitError
    assert isinstance(wrap(gmail_limit), DailyLimitError)
    assert classify(RuntimeError("[THROTTLED] try again later")) is ThrottledError
    assert classify(RuntimeError("[OVERQUOTA] over quota")) is FatalError


@pytest.mark.parametrize(
    "message",
    [
        "[TOOBIG] message",
        "ErrorMessageSizeExceeded",
        "message too large",
        "message too big",
        "message size exceeds the server limit",
        "exceeds the maximum message size",
        "[THROTTLED] message too large",
    ],
)
def test_message_size_markers_are_permanent(message):
    assert classify(RuntimeError(message)) is PermanentError
    assert isinstance(wrap(RuntimeError(message)), PermanentError)


def test_retry_after_seconds_parses_seconds_and_http_dates():
    assert retry_after_seconds("12") == 12
    assert retry_after_seconds("1.5") == 1.5
    assert retry_after_seconds("-3") == 0
    assert retry_after_seconds(None) is None
    assert retry_after_seconds("not a delay") is None

    future = (datetime.now(UTC) + timedelta(seconds=60)).replace(microsecond=0)
    future_delay = retry_after_seconds(format_datetime(future, usegmt=True))
    assert future_delay is not None and 0 < future_delay <= 60
    naive_future = future.replace(tzinfo=None).strftime("%a, %d %b %Y %H:%M:%S")
    naive_delay = retry_after_seconds(naive_future)
    assert naive_delay is not None and 0 < naive_delay <= 60
    past = format_datetime(datetime.now(UTC) - timedelta(seconds=60), usegmt=True)
    assert retry_after_seconds(past) == 0


def test_http_status_error_retry_after_classification_and_wrap():
    def status_error(status, headers=None, text=""):
        response = httpx.Response(
            status,
            headers=headers,
            text=text,
            request=httpx.Request("GET", "https://example.test/resource"),
        )
        with pytest.raises(httpx.HTTPStatusError) as error:
            response.raise_for_status()
        return error.value

    hinted_429 = status_error(429, {"Retry-After": "7"})
    assert classify(hinted_429) is ThrottledError
    assert wrap(hinted_429).retry_after == 7

    unhinted_429 = status_error(429)
    assert classify(unhinted_429) is ThrottledError
    assert wrap(unhinted_429).retry_after is None

    hinted_503 = status_error(503, {"Retry-After": "11"})
    assert classify(hinted_503) is ThrottledError
    assert wrap(hinted_503).retry_after == 11

    unhinted_503 = status_error(503, text="[THROTTLED] try again in 30 seconds")
    assert classify(unhinted_503) is TransientError
    assert isinstance(wrap(unhinted_503), TransientError)

    response = httpx.Response(
        500,
        headers={"Retry-After": "7"},
        request=httpx.Request("GET", "https://example.test/resource"),
    )
    text_throttle = httpx.HTTPStatusError(
        "[THROTTLED] try again in 30 seconds",
        request=response.request,
        response=response,
    )
    assert classify(text_throttle) is ThrottledError
    assert wrap(text_throttle).retry_after == 7


def test_google_daily_limit_http_error_uses_body_and_retry_after():
    response = httpx.Response(
        403,
        headers={"Retry-After": "7200"},
        json={"error": {"errors": [{"reason": "dailyLimitExceeded"}]}},
        request=httpx.Request("GET", "https://example.test/resource"),
    )
    with pytest.raises(httpx.HTTPStatusError) as error:
        response.raise_for_status()

    assert classify(error.value) is DailyLimitError
    wrapped = wrap(error.value)
    assert isinstance(wrapped, DailyLimitError)
    assert wrapped.retry_after == 7200


def test_stalwart_limit_classification_and_retry_after():
    cases = [
        ("[LIMIT] Too many requests, retry in 17 seconds", 17),
        ("[THROTTLED] Too many requests, try again in 30 seconds", 30),
        ("[LIMIT] Too many requests, try again in 1 second", 1),
        ("[LIMIT] Too many requests, retry in 0 seconds", 1),
        ("[LIMIT] Too many requests, try again in 900 seconds", 600),
        ("[THROTTLED] Too many requests", None),
    ]
    for message, retry_after in cases:
        error = imaplib.IMAP4.error(message)
        assert classify(error) is ThrottledError
        assert wrap(error).retry_after == retry_after


def test_options_split_secret_roundtrip_and_validation(tmp_path):
    config = JobConfig(
        "Migration",
        {
            "mail": {
                "source": Endpoint("imap", host="source", username="alice", password="secret"),
                "dest": Endpoint("jmap", url="https://dest", username="bob", token="bearer"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    public, secrets = config.split()
    assert "password" not in public["endpoints"]["mail"]["source"]
    assert "token" not in public["endpoints"]["mail"]["dest"]
    box = SecretBox.from_settings("test-key", tmp_path)
    restored = JobConfig.from_dict(public, box.decrypt(box.encrypt(secrets)))
    assert restored.endpoints["mail"]["source"].password == "secret"
    assert restored.endpoints["mail"]["dest"].token == "bearer"
    assert restored.validate() == []


def test_proton_bridge_layout_is_rejected_for_two_way_mail():
    config = JobConfig(
        "Migration",
        {
            "mail": {
                "source": Endpoint("imap", host="source", username="alice"),
                "dest": Endpoint("jmap", url="https://destination", username="bob"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(two_way=True, sync_interval_minutes=15, proton_bridge_layout=True),
    )

    assert "The Proton Bridge folder layout is supported for one-way mail only." in config.validate()


def test_settings_endpoints_validate_without_participating_in_two_way():
    config = JobConfig(
        "Account settings",
        {
            "settings": {
                "source": Endpoint("managesieve", host="source", username="alice"),
                "dest": Endpoint("jmap", url="https://destination", username="bob"),
            }
        },
        Options(),
    )

    assert config.enabled_kinds() == ["settings"]
    assert config.two_way_kinds() == []
    assert config.validate() == []
    assert config.options.settings_filters is True
    assert config.options.settings_vacation is True
    assert config.options.settings_signatures is True


def test_gmail_settings_endpoints_require_saved_accounts_and_stay_one_way():
    config = JobConfig(
        "Gmail settings",
        {
            "settings": {
                "source": Endpoint("gmail_api", account_id=101),
                "dest": Endpoint("gmail_api", account_id=202),
            }
        },
        Options(two_way=True, sync_interval_minutes=15),
    )
    assert config.enabled_kinds() == ["settings"]
    assert config.two_way_kinds() == []
    assert config.validate() == [
        "Two-way sync needs mail, or contacts/calendars over CardDAV/CalDAV on both sides."
    ]
    config.endpoints["settings"]["source"].account_id = None
    assert (
        "Settings source: Gmail settings require a saved Google OAuth or Google Workspace "
        "service-account account."
    ) in config.validate()


def test_settings_endpoint_validation_requires_host_and_manage_sieve_port_is_independent_of_security():
    config = JobConfig(
        "Account settings",
        {
            "settings": {
                "source": Endpoint("managesieve", username="alice"),
                "dest": Endpoint("jmap", url="https://destination", username="bob"),
            }
        },
        Options(),
    )

    assert "Settings source: host is required." in config.validate()
    assert Endpoint("managesieve", security="ssl").effective_port() == 4190
    assert Endpoint("managesieve", security="none").effective_port() == 4190
    assert Endpoint("managesieve", port=4191).effective_port() == 4191
    assert Endpoint("managesieve", host="sieve.example").describe() == ("ManageSieve @sieve.example:4190")
    assert Endpoint("gmail_api", username="alice@example.test").describe() == (
        "Gmail settings alice@example.test"
    )


def test_db_ledger_transitions_count_attempts(tmp_path):
    store = Store(tmp_path / "test.db")
    job_id = store.create_job("job", {}, None)
    store.ledger_mark(
        job_id, "mail", "INBOX|1|1", "uploading", match_key="mid:x", targets=["INBOX"], count_attempt=True
    )
    store.ledger_mark(job_id, "mail", "INBOX|1|1", DONE, dest_ref="ref")
    store.ledger_mark(job_id, "mail", "INBOX|1|2", FAILED, error="bad")
    row = store.ledger_get_many(job_id, "mail", ["INBOX|1|1"])["INBOX|1|1"]
    assert row["status"] == DONE
    assert row["targets"] == ["INBOX"]
    assert row["attempts"] == 1
    assert store.ledger_failed(job_id)[0]["error"] == "bad"

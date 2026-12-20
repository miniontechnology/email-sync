"""A stable, harmless corpus for live-provider migration tests."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
from functools import cache

CORPUS_VERSION = "corpus-v1"
MESSAGE_ID_DOMAIN = "emailsync.test"
LARGE_BODY_BYTES = 5 * 1024 * 1024


def message_id(number: int) -> str:
    return f"<es-live-{number:03d}@{MESSAGE_ID_DOMAIN}>"


@dataclass(frozen=True)
class MessageSpec:
    number: int
    kind: str
    subject: str
    date: datetime
    folder: str
    labels: tuple[str, ...] = ()
    expected_flags: tuple[str, ...] = ()
    archived_only: bool = False
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()

    @property
    def message_id(self) -> str:
        return message_id(self.number)

    @property
    def expected_folders(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.folder, *self.labels)))

    @property
    def expected_gmail_labels(self) -> tuple[str, ...]:
        if self.archived_only:
            return ()
        return tuple(
            dict.fromkeys(
                (
                    *((self.folder,) if self.folder != "INBOX" else ()),
                    *self.labels,
                )
            )
        )

    @property
    def raw(self) -> bytes:
        return _raw_message(self)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()


def _date(number: int) -> datetime:
    year = 2015 + (number - 1) % 12
    month = (number * 5 - 1) % 12 + 1
    day = (number * 7 - 1) % 28 + 1
    return datetime(year, month, day, 12, 34, 56, tzinfo=UTC)


def _make_corpus() -> tuple[MessageSpec, ...]:
    specs = [
        MessageSpec(1, "plain", "Plain text", _date(1), "INBOX", expected_flags=(r"\Seen",)),
        MessageSpec(2, "alternative", "HTML alternative", _date(2), "INBOX", expected_flags=(r"\Flagged",)),
        MessageSpec(3, "pdf", "PDF attachment", _date(3), "Projects"),
        MessageSpec(4, "inline", "Inline image", _date(4), "Projects/2026"),
        MessageSpec(
            5,
            "unicode",
            "Status update 🚀 東京",
            _date(5),
            "Receipts",
            expected_flags=(r"\Answered",),
        ),
        MessageSpec(6, "thread", "Live thread", _date(6), "Projects"),
        MessageSpec(
            7,
            "thread",
            "Re: Live thread",
            _date(7),
            "Projects",
            in_reply_to=message_id(6),
            references=(message_id(6),),
        ),
        MessageSpec(
            8,
            "thread",
            "Re: Live thread",
            _date(8),
            "Projects",
            in_reply_to=message_id(7),
            references=(message_id(6), message_id(7)),
        ),
        MessageSpec(
            9,
            "thread",
            "Re: Live thread",
            _date(9),
            "Projects",
            in_reply_to=message_id(8),
            references=(message_id(6), message_id(7), message_id(8)),
        ),
        MessageSpec(10, "plain", "", _date(10), "INBOX"),
        MessageSpec(11, "large", "Approximately 5 MiB", _date(11), "Receipts"),
        MessageSpec(12, "plain", "Unicode folder", _date(12), "Ünïcode Földer"),
        MessageSpec(13, "plain", "Two labels", _date(13), "INBOX", labels=("Projects/2026",)),
        MessageSpec(14, "plain", "Archive only", _date(14), "Archive", archived_only=True),
        MessageSpec(15, "plain", "Project note", _date(15), "Projects/2026"),
        MessageSpec(16, "plain", "Receipt note", _date(16), "Receipts"),
        MessageSpec(17, "plain", "Folder note", _date(17), "Ünïcode Földer"),
        MessageSpec(18, "plain", "Inbox note", _date(18), "INBOX"),
        MessageSpec(19, "plain", "Project update", _date(19), "Projects"),
        MessageSpec(20, "plain", "Receipt update", _date(20), "Receipts"),
        MessageSpec(21, "plain", "Nested project", _date(21), "Projects/2026"),
        MessageSpec(22, "plain", "Inbox follow-up", _date(22), "INBOX"),
        MessageSpec(23, "plain", "Folder follow-up", _date(23), "Ünïcode Földer"),
        MessageSpec(24, "plain", "Project follow-up", _date(24), "Projects"),
        MessageSpec(25, "plain", "Receipt follow-up", _date(25), "Receipts"),
    ]
    return tuple(specs)


CORPUS = _make_corpus()


@cache
def _raw_message(spec: MessageSpec) -> bytes:
    message = EmailMessage(policy=SMTP)
    message["Message-ID"] = spec.message_id
    message["Date"] = format_datetime(spec.date)
    message["From"] = f"sender{spec.number:03d}@example.com"
    message["To"] = "recipient@example.com"
    message["Subject"] = spec.subject
    message["X-EmailSync-Live"] = CORPUS_VERSION
    if spec.in_reply_to:
        message["In-Reply-To"] = spec.in_reply_to
    if spec.references:
        message["References"] = " ".join(spec.references)

    if spec.kind == "alternative":
        message.set_content("Plain text alternative body.")
        message.add_alternative("<html><body><p>HTML alternative body.</p></body></html>", subtype="html")
    elif spec.kind == "pdf":
        message.set_content("A deterministic PDF-like attachment follows.")
        message.add_attachment(
            b"%PDF-1.4\n% EmailSync test attachment\n\x00\xff\n"
            b"1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n",
            maintype="application",
            subtype="pdf",
            filename="live-sample.pdf",
        )
    elif spec.kind == "inline":
        message.set_content("An inline image is included in the HTML alternative.")
        message.add_alternative(
            '<html><body><p>Inline image:</p><img src="cid:es-live-inline-004@emailsync.test"></body></html>',
            subtype="html",
        )
        html_part = list(message.iter_parts())[-1]
        html_part.add_related(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\xdac\xf8\x0f\x00"
            b"\x01\x01\x01\x00\x18\xdd\x8d\xb4\x00\x00\x00\x00IEND\xaeB`\x82",
            maintype="image",
            subtype="png",
            cid="<es-live-inline-004@emailsync.test>",
        )
    elif spec.kind == "unicode":
        message.set_content("UTF-8 body: こんにちは、世界。This is a deterministic live-test message.")
    elif spec.kind == "large":
        message.set_content("L" * LARGE_BODY_BYTES)
    elif spec.kind == "thread":
        message.set_content(f"Thread message {spec.number}.")
    else:
        message.set_content(f"Deterministic live-test message {spec.number}.")

    for index, part in enumerate(message.walk()):
        if part.is_multipart():
            part.set_boundary(f"=_EmailSyncLive_{spec.number:03d}_{index}")
    return message.as_bytes(policy=SMTP)

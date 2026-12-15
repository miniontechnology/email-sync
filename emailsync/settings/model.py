from dataclasses import dataclass


@dataclass(frozen=True)
class SieveScript:
    name: str
    content: str
    active: bool


@dataclass(frozen=True)
class Vacation:
    enabled: bool
    subject: str | None = None
    text_body: str | None = None
    html_body: str | None = None
    from_date: str | None = None
    to_date: str | None = None
    restrict_to_contacts: bool = False
    restrict_to_domain: bool = False
    outlook: dict | None = None


@dataclass(frozen=True)
class Signature:
    email: str
    name: str
    text: str | None = None
    html: str | None = None

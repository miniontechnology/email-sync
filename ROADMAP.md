# Roadmap

Deferred work and items not yet verified against real services. The core migration path is
implemented; open an issue or PR to reprioritise.

## Sources & destinations
- **Google account preset** for generic OAuth sign-in (requires a user-supplied Google Cloud OAuth
  client) — done.
- **OAuth device authorization flow** (Stalwart refuses it for self-registered clients; Google excludes mail/contacts/calendar scopes).
- **JMAP Contacts / Calendars as destinations** (RFC 9610 / draft-ietf-jmap-calendars) — done.
- **JMAP Contacts / Calendars as sources** (needs JSContact/JSCalendar → vCard/ICS).
- Gmail mbox import from Google Takeout — done.
- Microsoft 365 / Outlook.com mail over IMAP with OAuth and one-way contacts/calendars through
  Microsoft Graph — done. Contacts and calendar destinations — done.
- Microsoft Graph delta change tracking for faster repeat runs.
- Two-way Microsoft Graph migrations are not planned yet.
- Nested contact folders — done.
- Contact photos and event attachments — done.
- Shared-mailbox contacts and calendars — done.
- Server admin logins (Stalwart impersonation, Dovecot master user and SASL authorization identity)
  and bulk creation of per-user migrations — done.
- Google Workspace service-account domain-wide delegation — done; CardDAV/CalDAV DWD has not been
  verified against a real tenant.
- Microsoft 365 app-only admin access, including certificate credentials — done; not verified
  against a real tenant.
- EWS one-way mail, contacts and calendars sources and destinations for on-premises Exchange and
  Stalwart Exchange mode — done. Multi-step calendar crash recovery on servers that discard named
  properties and attachment/photo round trips on Stalwart remain unverified. Microsoft is retiring
  EWS in Exchange Online; use Microsoft 365 endpoints for Exchange Online.
- Exchange ActiveSync not planned (built for phones; not faster than IMAP or Graph).
- Sieve filters, JMAP vacation responses, and signatures — done for ManageSieve/JMAP endpoints.
- Gmail account settings and cross-format filter translation — done.
- Microsoft 365 Graph account settings — done.
- Exchange EWS account settings — done.

## Sync behaviour
- **Two-way sync** — done.
- **Propagating deletions** (source → destination), with a safety threshold — done.
- Generic IMAP sources: a message moved to another source folder is copied again into the new
  destination folder; the old destination copy remains.
- Fingerprint-only matches (different UID) aren't updated.
- CONDSTORE-based change detection for incremental mail syncs — done. Contacts/calendars
  change tracking with sync-collection/ctag remains to do.
- Takeout mbox `>From` unescaping is not applied; pause/cancel is not honored during unpack/index;
  the label picker needs an initial read (for example, a dry run). Re-importing a newer export
  copies new mail and adds new labels/flags, but does not remove labels or clear read/starred state
  that changed since the earlier import (new export = new copy records).

## Performance
- IMAP destination: `APPEND` once + server-side `COPY`/`MULTIAPPEND` for messages with several
  labels (currently appended once per target folder).
- JMAP destination: batching several `Email/import` calls per request. A one-request Blob/upload
  plus Email/import back-reference experiment failed under load on Stalwart 1.2.0, so uploads stay
  two requests.
- Graph `$batch` for faster destination writes.
- Adaptive worker counts when servers throttle.
- Streaming very large messages to disk instead of memory.

## App
- Multi-user authentication and role-based access control for the web UI. A single shared password
  already protects the current UI.
- Per-folder, address-book, and calendar selection checkboxes in the UI — done.
- Notifications (email/webhook) on completion or failure, with scheduled summaries — done.
- Export of the ledger / migration report as CSV.
- Prometheus metrics endpoint.

## Not yet verified against real services
- Google OAuth contacts and calendars discovery.
- Google Workspace domain-wide delegation (Gmail, and especially CardDAV/CalDAV).
- Microsoft 365 delegated mail and Graph contacts/calendars, including shared mailboxes.
- Microsoft 365 app-only access.
- A real Google Takeout export.
- Dovecot/Cyrus master-user and SASL authorize-as logins.
- The account and job forms were screenshot-reviewed in a browser, but have not been end-to-end
  verified through a browser against real services.

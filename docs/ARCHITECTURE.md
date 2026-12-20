# Architecture

```text
Browser
  │ HTTP, form posts, job polling
  ▼
FastAPI (emailsync.web.app)
  ├── WebAuth, saved accounts, OAuth and encrypted credentials
  ├── migration configuration and form parsing
  ├── notification settings and notification outbox
  ▼
JobManager (emailsync.jobs.manager)
  ├── scheduler for recurring jobs and restart recovery
  ├── one background job thread, with parallel parts
  │     ├── MailMigration ── IMAP/Gmail, JMAP and EWS connectors
  │     ├── DavMigration ── CardDAV/CalDAV, Graph, JMAP and EWS
  │     └── SettingsMigration ── Gmail API, Graph, EWS, ManageSieve and JMAP
  └── SQLite state: job progress, item ledgers, two-way pairs, deletion review,
      activity events and notification outbox
```

The browser is not the job runner. `JobManager` owns background execution and uses the database to
restore state after process restarts. A running job can execute mail, contacts, calendars, and
account-settings parts concurrently, subject to the job and process worker limits.

## Identity and duplicate protection

### Mail

`emailsync.mail.fingerprint.match_key` identifies messages as `mid:<Message-ID>` or, when a message
has no Message-ID, `fp:<sha256(Date, From, To, Subject)>`. Size and body are not used, so a copy made
by another tool can match even if it was re-encoded.

The mail pipeline uses two complementary records:

1. The per-job ledger records each source folder/UID item and its resolved destination folders.
   Rows move through `uploading`, `done`, `skipped`, or `failed` states.
2. A destination index is built from destination headers before copying. Each destination copy
   satisfies one source message, preserving correct counts for legitimate duplicate Message-IDs.
   Settled ledger rows consume matches before untracked items.

Before an item is uploaded, the ledger records the in-progress write. If a process stops during a
write, it does not record the interrupted write as done. On resume, the destination index reconciles
the unfinished item; if the copy arrived, the ledger settles it without uploading again. This also
detects items copied by another tool before the Email Sync run.

Mail identity limitations: fingerprint-only matches with a different UID are not updated by the
mail state synchronization path. Mail body content is copied as a message; repeat runs update
supported flags and labels, not the body.

### Contacts and calendars

DAV migration ledger keys use collection and UID. The pipeline matches native UIDs first and can
use an optional fingerprint (contact FN/email or calendar SUMMARY/DTSTART) when enabled. DAV writes
use conditional requests such as `If-None-Match: *` to avoid replacing an existing item. JMAP
calendar destinations match by UID only and do not use event fingerprints.

For tracked one-way contacts/calendar items, a changed source can update its destination copy;
destination-only changes do not trigger a write when the source is unchanged. In two-way mode, the
pair ledger records source and destination hashes. If both sides changed and content differs, the
later item timestamp wins; source wins when timestamps are absent or equal. A destination-only
change is copied back to the source.

### Account settings

Settings jobs maintain ledger entries for copied filters, rules, scripts, vacation replies, and
signatures. For mutable settings, the pipeline checks the recorded destination content before
replacing an owned copy. Gmail filters are replaced create-before-delete, and user-edited copies or
Sieve scripts that no longer match the recorded copy are left alone. See
[Account settings migration](ACCOUNT_SETTINGS.md).

## Mail flow

The mail coordinator uses one source and destination connection to read a scope, inspect the
ledger, fetch metadata for unsettled UIDs, resolve folder targets, consult the destination index,
and queue work in batches of at most 25 messages or 20 MiB. Worker connections fetch message bodies,
mark writes as in progress, upload, and settle the ledger.

For Gmail, the source reads `[Gmail]/All Mail` once and maps `X-GM-LABELS` to destination folders:
system labels map to Inbox, Sent, Drafts, Spam, Trash, Archive, and Flagged behavior; user labels map
to folders. Spam and Trash are excluded unless selected. `\Important` is included only when the
Gmail Important option is enabled. Gmail messages without an included label use the archive target,
or are skipped when the target is blank.

The optional verification pass re-indexes the destination and returns a settled item to failed if
its copy is missing, so a later run can copy it again.

## Retries, throttling, and stop semantics

Each job part (mail, contacts, calendars, settings) has its own throttle wait. A throttle in one
part does not hold another part's independent wait. Pause and cancel set the shared stop signal;
a fatal abort also stops all parts.

The retry wrapper honors server-provided delays:

- HTTP `429` is throttled and honors `Retry-After`.
- HTTP `503` is treated as throttling only when a parseable `Retry-After` is present; otherwise it
  follows ordinary transient retry behavior.
- Text retry hints are honored and clamped to 1–600 seconds.
- EWS `ErrorServerBusy` back-off, JMAP `rateLimit`/`tooManyRequests`, and OAuth token endpoint
  `Retry-After` values are recognized.
- Microsoft Graph POST writes with uncertain outcomes are not retried unless the response contains
  a parseable retry hint.

When a throttle has no usable wait hint, backoff escalates through 60, 120, 240, 480, then 600
seconds, with jitter. A run part stops after 50 throttles. After a throttle wait, workers may resume
with a stagger of up to five seconds. Ordinary transient errors such as dropped connections and
timeouts get seven attempts total with exponential backoff and jitter.
Daily-limit errors use a per-connection window within each part: each connection waits at least an
hour, honoring longer server hints, for up to 48 hours without progress; exhausted items are failed
and picked up when the job runs again.

`RunStopped` means the operation did not complete normally because of pause, cancel, or abort. An
interrupted write is not recorded as done; resume reconciles destination state before retrying.
Temporary item failures in a non-settings part receive one fresh retry pass 60 seconds after the
run, which re-indexes the destination. Settings parts are excluded from that automatic pass.

## Two-way synchronization and deletion review

Mail two-way synchronization records a baseline for matched messages and their folder memberships
and flags. It compares each side with that baseline to propagate folder and flag changes. When both
sides changed the same flag, the flag is retained if either side has it. A destination-only mail
item can be copied back to the source. Mail deletions propagate by moving messages to Trash.

Contacts and calendars use a pair ledger with source and destination content hashes. A first
baseline is recorded only when the required source and destination snapshots are complete. A
destination-only item can be copied back. When the source collection is unticked, tracking for its
existing pairs is paused rather than treating the collection as deleted.

Deletion proposals are compared with the configured count and percentage thresholds. If they
exceed the safety limit, pending deletions are stored and the job pauses before applying them. The
job page can **Apply and resume** or **Keep** the proposed items. DAV deletion code stores the item
content before deleting the server item so it remains downloadable from the job page.

## Settings migrations

`SettingsMigration` reads and translates supported filters/rules across Gmail API, Microsoft Graph,
Exchange EWS, ManageSieve, and JMAP. It also handles provider-supported vacation settings and
signatures. Direct Gmail-to-Gmail and Graph/EWS rule copies preserve provider-native fields where
available; cross-provider translation skips unsupported criteria/actions rather than silently
changing their meaning.

Sieve translation operates on active scripts. Generated archive logic and action ordering depend
on server extensions. If an active destination script is not owned by the job, copied scripts stay
inactive to preserve the user's active script. A vacation reply is not allowed to displace an
active filter script.

## Scheduler and job states

The manager stores `queued`, `running`, `paused`, `cancelled`, `completed`,
`completed_with_errors`, `failed`, and `interrupted` states. At startup, eligible jobs left queued
or running are resumed when `EMAIL_SYNC_AUTO_RESUME=true` (the default). Jobs with a positive sync
interval are scheduled again after a run finishes unless paused or cancelled.

The configured process limit defaults to four concurrent jobs. Each mail part can use its own
worker pool; its `Workers` option accepts 1–16. The scheduler and concurrency limit are independent
of the browser session.

## Notifications

Notification delivery uses a durable SQLite outbox. Email and webhook channels have independent
delivery attempts and retries. A notification failure does not change a migration result.
Environment-provided channel settings override UI values and are exposed as read-only fields.

## Persistence and secrets

The configured data directory defaults to `/data`. It contains `email-sync.db`, the `uploads/`
directory, and a generated `secret.key` when `EMAIL_SYNC_SECRET_KEY` is unset. The encryption key
protects saved account and job credentials. A generated UI password is saved as `admin-password`.
The database, uploads, encryption key, and password file should be backed up and protected together.

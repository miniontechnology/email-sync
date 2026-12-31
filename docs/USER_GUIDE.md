# User guide

## Saved accounts

Saved accounts keep connection details and credentials separate from migration jobs. Create an
account under **Accounts**, choose its type, enter the connection details, then save it. For OAuth
accounts, save first and use the sign-in action on the account page.

| Account type | Main fields and use |
|---|---|
| JMAP | Server URL, username, and password, static token, or OAuth. A generic account can also contain a host for IMAP or ManageSieve use. |
| IMAP | Host, port, security, and username. Use a password or OAuth. A Server URL can also be saved for JMAP, CardDAV, or CalDAV endpoints. |
| CardDAV | Server URL and username. Password, static token, or OAuth. An optional host can let the account be reused for IMAP or ManageSieve. |
| CalDAV | Server URL and username. Password, static token, or OAuth. An optional host can let the account be reused for IMAP or ManageSieve. |
| Google | OAuth client ID and secret plus sign-in. The account provides Gmail IMAP, CardDAV, CalDAV, and Gmail API settings endpoints. |
| Google Workspace (service account) | Workspace domain-wide delegation using a service-account JSON key and the target mailbox at each endpoint. |
| Microsoft 365 / Outlook | Delegated OAuth client ID and tenant selection. A public client does not need a client secret. Use IMAP for mail and Graph for contacts, calendars, and account settings. |
| Microsoft 365 (app-only) | Single-tenant app client ID and tenant, with a client secret or certificate. Choose a target mailbox in each endpoint. |
| Exchange Web Services | Full EWS Server URL, username, password, and NTLM or Basic authentication. |

The form exposes the connection fields relevant to each type. Generic JMAP, IMAP, CardDAV, and
CalDAV accounts are not restricted to just that protocol: they can be reused when they contain the
required URL or host. Admin access is available for generic protocol accounts and EWS; the chosen
mode must match the endpoint and server. See [Provider setup](PROVIDERS.md) for provider permissions
and admin-mode details.

ManageSieve uses port `4190` and STARTTLS by default. If a saved IMAP account is selected for a
ManageSieve endpoint, its host and login are reused; choose or enter the ManageSieve port and
security settings in the endpoint. Saved account credentials are used from the account. JMAP,
CardDAV, and CalDAV migration endpoints expose the exact field label **Access token (optional)**.
CardDAV, CalDAV, and JMAP endpoints on the same side can reuse the mail endpoint's credentials when
their own username or password is blank.

The app does not render saved passwords, static tokens, client secrets, OAuth access/refresh tokens,
or private keys back into the form. OAuth uses authorization code with PKCE and refreshes tokens
while jobs run. If consent expires or is revoked, the job pauses for reauthentication; sign in again
on the account page and resume. If the browser cannot reach the loopback OAuth callback, paste the
complete callback URL into the account's **Complete callback URL** field. On edits, leave a secret
field blank to keep the saved value. A Google Workspace service account key and Microsoft app
certificate private key are stored encrypted.

### Saved account fields

- **Server URL** is used by JMAP, CardDAV, CalDAV, and EWS. The EWS URL should include
  `/EWS/Exchange.asmx`.
- **Host**, **Port**, and **Security** are used by IMAP and ManageSieve; they can also be stored
  with a generic account for reuse across endpoints.
- **Username** is the mailbox or admin login. Microsoft Graph delegated sign-in uses the OAuth
  account; its optional shared mailbox is selected at the migration endpoint.
- **Authentication method** is password, static token (JMAP/CardDAV/CalDAV), or OAuth where
  supported by that account type.
- **Admin access** can use Stalwart impersonation, Dovecot master-user syntax, SASL authorization
  identity, or EWS impersonation/delegate modes. The account must have the required connection
  fields for the endpoint.
- **Master user separator** is used when the account's admin mode is `master`; its default is `*`.
- OAuth issuer and scopes are under **Advanced OAuth settings**. Leave scopes blank to use the
  supported migration scopes.

## Create a migration

1. Create and sign in to the source and destination saved accounts, if applicable.
2. Choose **New migration**, select the source and destination types for each kind you want to
   migrate, then name the job.
3. Select saved accounts or enter endpoint connection details. Use **Fill in settings for…** to
   populate a provider's host, URL, port, and security defaults; the hint below the picker shows
   provider-specific setup guidance. The same picker is available when creating or editing a saved
   account. For Microsoft shared mailboxes or app-only access, fill in **Act as mailbox** with the
   target mailbox identifier required by that provider.
4. When selecting contacts, calendar, or mail export files, wait for the upload progress indicator
   and confirm the uploaded file appears in the form. Files are uploaded as soon as they are chosen,
   so they are available to **Load address books**, **Load calendars**, or **Load folders** before
   saving the migration. Use **Test connection** for each configured endpoint.
5. Choose **Save draft** to store an incomplete migration without scheduling it, or choose
   **Create and start** to queue it. For a ready-to-check plan, tick **Dry run** before starting.
   Review the dry run's scopes, counts, warnings, and failed items.
6. A draft stays **not started** until you choose **Start** on its job page or **Save and start**
   while editing. When a dry-run plan is correct, use **Run for real** on the job page or edit the
   job, clear **Dry run**, and choose **Save and run**.

A dry run reads and plans work without writing migrated items. It is useful for checking folder
mappings, exclusions, destination matches, and errors before a real run.
Unreferenced uploads are removed after 24 hours; files used by a saved job are retained.

## New migration options

The form groups options by purpose. Hiding an option for layout does not clear its submitted value.
Changing an endpoint can clear a saved account selection that is incompatible with the new type.
The server only applies each migration option where its migration code uses it.

### General

| Option | Default and behavior |
|---|---|
| **Dry run** | Off for a normal new migration. When checked, the job plans and reports without writing migrated data. Bulk migrations start as dry runs. |
| **Send notifications for this migration** | On. Allows this job to send configured notification events. |
| **Sync interval (minutes)** | `0` runs once. A positive value schedules recurring runs at that interval. |
| **Two-way sync (keep both accounts in sync)** | Off. Available only for eligible endpoint pairs; mail two-way also requires a recurring interval. |

### Deletion safety

These fields are shown when **Two-way sync (keep both accounts in sync)** is checked:

| Exact field label | Default | Behavior |
|---|---:|---|
| **Pause if more than this many items would be deleted or moved to Trash** | `50` | Pause for review when the proposed deletion count exceeds this limit. |
| **Pause if more than this percent of a folder or collection would be deleted or moved to Trash** | `10` | Pause when the proposed deletions exceed this percentage. The percentage check applies to mail folders or DAV collections with at least 20 items. |

The same limits govern mail and DAV deletion proposals. See [Two-way sync and deletion review](#two-way-sync-and-deletion-review).

### Mail

The Mail group is shown when a mail source is configured.

| Exact field label | Default and behavior |
|---|---|
| **Only messages since** | Blank. Restricts the source mail scan to messages on or after the selected date. |
| **Load folders** | Loads source folders/labels. Select which to include and optionally set destination names. New source folders are included unless excluded or mapped to an empty destination. |
| **Advanced: exclude list and folder mapping** | **Folder mapping (one source => destination per line)** renames a source folder; a blank destination skips it. **Exclude source folders (one per line)** omits listed source folders. |
| **Include spam** | Off. Includes the source Spam/Junk folder when supported. |
| **Include trash** | Off. Includes the source Trash folder when supported. |
| **Proton Mail Bridge source: skip All Mail and Starred, and copy Folders/X and Labels/X as X** | Off. Shown for IMAP sources. Skips Bridge's duplicate views and flattens its folder/label prefixes. One-way mail only. |
| **Skip deleted mail** | On. Skips messages marked deleted at the source. |
| **Verify copied mail** | On. Requests verification after copying. |
| **Update flags and labels on copied mail** | On. Updates supported mail state on already-copied messages without downloading or uploading message bodies. Destination-only flag edits are preserved unless that same flag changed at the source. |
| **Also remove from folders whose label was removed** | Off. Removed labels stay in place unless enabled. When enabled, applies source label/folder removals where the destination supports removal; the last copy is protected, and IMAP removals require destination UIDPLUS support. |

The **Archive and labels** group appears for Gmail-mode mail sources or when account settings are
configured. **Archive target** defaults to `@archive`; for Gmail or Takeout mail, a blank value skips
messages with no included labels. This setting is also used when translating account filters and
rules that archive mail. **Import Gmail Important as a folder** is specific to Gmail mail or Gmail
API settings translation. The note under the mail folder picker describes Gmail label behavior;
it does not apply to other mail sources.

The source endpoint has additional options for Graph/EWS data sources:

- **Copy contact photos (one extra request per contact)** is on by default for supported Microsoft
  contact sources.
- **Copy event attachments (downloads on event writes)** is on by default for supported Microsoft
  calendar sources.

These are source-side controls. Their provider-specific limits are in [Provider setup](PROVIDERS.md).

### Contacts and calendars

This group is shown when a contacts or calendars source is configured:

- **Update contacts and events that changed on the source** is on by default. When enabled, changed
  source items can update their tracked destination copies. The first run records a baseline for
  items already at the destination; a later source change can then update them. Destination-only
  edits remain when the source is unchanged; if both changed in a one-way job, the source version is
  written. Disabling this option restores skip-existing behavior. Items matched only by fingerprint
  with a different UID are not updated. This option does not delete contact or calendar items. For
  two-way DAV jobs, use the dedicated conflict and deletion behavior described below.

Address-book and calendar collection pickers are opt-out: new source collections are included
unless excluded. Same-name destination collections are used or created when needed. The collapsed
**Advanced: exclude list and mapping** section accepts one mapping per line
(`source => destination`) and one excluded collection name per line.

### Settings options

When either account-settings endpoint is configured, the form shows:

- **Filters and rules** — Gmail filters, Outlook/Exchange inbox rules, or Sieve scripts.
- **Vacation reply** — supported automatic replies or vacation settings.
- **Signatures** — supported signatures.

All three are enabled by default. Unsupported filters or rules are logged and skipped rather than
being silently translated as different behavior. See [Account settings migration](ACCOUNT_SETTINGS.md).

### Advanced

The collapsed **Advanced** group is always available:

| Exact field label | Default and behavior |
|---|---|
| **Workers** | `4`; accepts 1–16 workers for item work. |
| **Deduplication scope** | **Per folder**. **Whole account** checks the destination across the account instead of only the current folder. Mail only. |
| **Full check every N hours** | `24`. Repeat runs normally read changes since the previous run; a full check re-reads all folders. `0` performs a full check every run. |

## Job page

### Statuses

- **not started** — saved as a draft; it will not run until you explicitly start it.
- **queued** — waiting for a worker slot or scheduled to run.
- **running** — migration work is active.
- **paused** — stopped by a pause request or awaiting an action such as deletion review.
- **cancelled** — cancelled by an operator.
- **completed** — all configured parts completed without item errors.
- **completed with errors** — the run ended with item-level failures; review the failed items and
  resume to retry.
- **failed** — a job part failed. Correct credentials or configuration, then resume/retry.
- **interrupted** — the process stopped before the job could finish and was not automatically
  resumed.

### Actions

While a job is running, the visible actions are **Pause** and **Cancel**. Drafts show **Start**;
other statuses show **Resume**. Failed jobs and jobs completed with errors show **Resume / retry
failed**. Editable jobs show **Edit**; an editable dry run also shows **Run for real**. The **More**
menu contains **Clone**,
**Forget progress**, and **Delete**.
**Forget progress** clears migration progress records; **Delete** removes the job and its uploaded
files. Review the confirmation prompt before using either.

### Editing a migration

Migrations that are not queued or running can be edited. Leave a saved password or token blank to
keep it.
Drafts can be saved with incomplete settings using **Save draft**. Choose **Save and start** to
validate and queue the draft; if required settings are missing, the draft remains saved and not
started so you can complete it later.
For a dry run, use **Run for real** when the plan is ready, or clear **Dry run** and use
**Save and run**. Changing a source or destination clears that kind's copy records so the new
endpoint is matched against its current data; it does not delete data from the old destination.

### Progress, scopes, failed items, and activity

Each task card reports:

- **Total** — source items counted for the task.
- **Already** — items matched with destination data already present.
- **Copied** — new source items written to the destination.
- **Skipped** — items intentionally not copied or not handled by a supported translation.
- **Updated** — tracked items updated from a changed source.
- **Failed** — item operations that failed.
- **Average rate** — transfer rate when byte counts are available.
- **Copied back** — destination-only items copied to the source by two-way sync.
- **Deleted** — DAV items deleted through two-way sync; mail shows **Moved to Trash** instead.

The scope table breaks progress down by source folder or collection. The **Failed items** table
shows the source item, error, and last update time. Failed items are retried when the job resumes.
The **Activity** log records recent migration events and warnings.

For two-way contacts and calendars, the job page offers a download for saved deleted items. The
download is a ZIP containing `.vcf` files for contacts or `.ics` files for calendars.

## Two-way sync and deletion review

Two-way support is limited to:

- Mail: IMAP or Gmail source → IMAP or JMAP destination, with a recurring sync interval.
- Contacts: CardDAV ↔ CardDAV.
- Calendars: CalDAV ↔ CalDAV.

Other endpoint pairs, including EWS, Graph, files, mbox, and JMAP DAV endpoints, do not provide
two-way synchronization. For mail, changes in folder membership propagate across both sides. When
both sides change the same flag, the flag is retained if either side has it. For contacts and
calendars, simultaneous changes are resolved by item timestamps; the later item wins, with the
source winning when timestamps are missing or equal.

Mail deletions propagate by moving messages to Trash rather than permanently deleting them. DAV
deletions are applied to the affected server after any required review, and Email Sync saves a copy
for download.

An initial baseline prevents pre-existing destination-only records from being treated as new
copy-backs. Later destination-only mail or DAV items can be copied back. If a DAV collection is
unticked, its two-way tracking is paused; its existing items are not removed just because the
collection is unticked.

When a proposed deletion count exceeds **50** or more than **10%** of a mail folder or DAV
collection with at least 20 items, the job pauses for review. On the job page:

- **Apply and resume** approves the pending deletion set and resumes the job.
- **Keep messages where they are** (mail) or **Keep items where they are** (DAV) discards the
  proposed deletions and resumes without applying them.

Review the listed items before applying a large deletion set.

## Bulk migrations

Choose **Bulk create** and provide one mailbox or mailbox pair per line. Blank lines and lines
starting with `#` are ignored. Accepted forms include:

```text
source@example.com
source@example.com destination@example.com
source@example.com, destination@example.com
source@example.com -> destination@example.com
source@example.com → destination@example.com
```

A single address is used as both source and destination. A `->` or `→` line must contain exactly
one source and one destination; comma-separated pairs must also contain exactly two addresses.
Duplicate source or destination addresses are rejected. Bulk jobs start as dry runs; review the
batch page before using **Run all for real**. That action starts only jobs whose dry run completed
without an error.

File and mbox sources are not available in bulk mode. Shared mailbox and app-only use require
accounts that support acting as the listed mailbox.

## Notifications

Open **Notifications** from the top navigation. Notification delivery is independent of migration results:
delivery failures do not change the migration status.

Email and webhook notifications are disabled unless configured in the UI or enabled by their
environment settings. Per-job **Send notifications for this migration** controls whether that
migration sends notification events.

### Email

Check **Enable email notifications** and configure SMTP host, port, security, credentials, sender,
and recipients. The default port is `587` with STARTTLS. Test delivery with **Save and send test
email**.

### Webhooks

Check **Enable webhook notifications**, enter the endpoint URL, and choose a format:

| Format | Example URL form |
|---|---|
| Generic JSON | `https://hooks.example.net/email-sync` |
| ntfy | `https://ntfy.sh/your-private-topic` |
| Discord | `https://discord.com/api/webhooks/<webhook-id>/<webhook-token>` |
| Slack | `https://hooks.slack.com/services/<workspace>/<channel>/<token>` |
| Home Assistant | `https://home-assistant.example/api/webhook/<webhook-id>` |

These are URL shapes, not credentials. Use a private ntfy topic and keep webhook tokens private.
Generic JSON sends the safe notification payload as JSON; ntfy sends the message body with
notification headers; Discord and Slack receive their expected text fields. Home Assistant uses a
webhook trigger URL. An optional header name and value can be added for endpoints that require
authentication. Use **Save and send test webhook** to test the configured endpoint.

If an environment variable manages notification fields, the UI marks them as environment-set and
does not let saved settings override them. `EMAIL_SYNC_SMTP_HOST` enables email and
`EMAIL_SYNC_WEBHOOK_URL` enables the webhook channel when configured through the environment.

### Events and summaries

The event controls are:

- **Failures and recovery**
- **Completed with errors**
- **Deletion review required**
- **Successful runs** — **Off**, **Milestones**, or **Every run**. Milestones avoid repeating a
  success notice for every recurring run.
- **Scheduled summary** — **Off**, **Daily**, or **Weekly**.
- **Summary time (local)** appears when a digest is enabled; **Weekly day** appears for a weekly
  digest.

Failure notices are sent once per failure streak. Delivery attempts are recorded separately for
each enabled channel. The application queues notifications for delivery and retries transient
delivery failures.

## Reliability behavior

Migration work runs in the server process, not in the browser. Closing the browser does not stop a
job. The scheduler can run multiple jobs in the background; `EMAIL_SYNC_MAX_CONCURRENT_JOBS`
defaults to four, and `EMAIL_SYNC_AUTO_RESUME` defaults to true after a restart.

The application keeps progress ledgers so it can resume interrupted work and reconcile source
items against the destination before importing again. A stopped or interrupted write is not
recorded as complete. Re-running a job rechecks destination state to avoid duplicate imports.
Sleeping daily-limit waits remain visible as running jobs; with the default
`EMAIL_SYNC_AUTO_RESUME=true`, a restart requeues the work from its ledgers.
Destination edits are protected where the code has an ownership baseline: settings outputs are
replaced only while their content still matches the job's recorded copy, and destination-only mail
flag edits are preserved unless the same flag changed at the source. For tracked one-way
contacts/calendar items, a source change can still update the destination copy; destination-only
changes do not trigger a write while the source is unchanged.

Each mail, contacts, calendars, and settings part has its own throttle wait. The application honors
server retry hints; without a usable throttle hint, waits increase from 60 seconds to a maximum of
600 seconds. Ordinary transient errors get up to seven attempts total. Temporary item failures in
non-settings parts receive one fresh retry pass 60 seconds after the run. Settings items are
excluded from that pass. Pause, cancel, or fatal abort stops all parts; a write interrupted before
completion is reconciled on the next run before another import.

Daily-limit responses show the next resume time and wait at least an hour per retry, up to 48 hours
without progress (longer server retry hints are honored). If the limit persists, remaining items are
failed and can be retried by resuming the job later.

For retry and backoff details, see [Architecture](ARCHITECTURE.md).

## Troubleshooting

| Symptom | What to check |
|---|---|
| Authentication expired or was revoked | Open the saved account, sign in again, then resume the job. OAuth refresh tokens can be revoked by the provider. |
| Gmail IMAP connection fails | Confirm IMAP access is enabled for the Gmail account and use an app password if the account requires one. |
| Microsoft mail connection fails | Confirm IMAP is enabled for the mailbox in Exchange admin center under **Email apps** and that the account has granted IMAP consent. |
| Certificate/TLS error | Verify the server certificate and hostname. **Allow self-signed TLS certificates** disables certificate verification for that endpoint; use it only on a trusted network. |
| Stalwart impersonation fails | Confirm the Stalwart admin has the impersonation permission and use the account's `user%admin` format with the correct **Act as mailbox** value. |
| EWS connection fails | Use the full service URL, including `/EWS/Exchange.asmx`; autodiscover is not used. |
| Throttling or “retry after” appears | The job waits according to the server's retry hint or fallback backoff, then continues. Avoid manually starting duplicate jobs. |
| Message exceeds the destination size limit | That message is recorded as a permanent failure with its size; other messages continue. Reduce or omit it before retrying. |
| Job is **completed with errors** | Open **Failed items**, address permanent errors or reauthorize, then choose **Resume / retry failed**. Temporary failures may receive an automatic retry pass. |
| Folder picker is empty for Takeout mail | Choose and upload the Takeout files, then save and run a dry run so Email Sync can read and index the mbox labels. Reload the picker afterward. |
| A selected export is still uploading | Wait for the progress indicator to finish. The load buttons and submit buttons are disabled until the upload completes. |
| An uploaded file is no longer available | Uploads not referenced by a saved job expire after 24 hours; choose the file again. |
| Large Takeout export upload fails | Use the mounted import directory. The web upload limit is controlled by `EMAIL_SYNC_MAX_UPLOAD_MB`, default `2048` MiB. |

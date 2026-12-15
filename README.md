# Email Sync

Email Sync is a self-hosted migration tool for mail, contacts, and calendars. It runs as one
Docker container with a small browser UI. Migrations run in the background, independently of
the browser, and can be paused, resumed, and retried.

Supported sources and destinations:

- Mail: generic IMAP, Gmail over IMAP, Microsoft 365 / Outlook.com over IMAP with OAuth, EWS for on-premises Exchange and Stalwart Exchange mode, Google Takeout mbox files, and JMAP destinations. EWS mail is supported as a one-way source or destination.
- Contacts: CardDAV, Microsoft 365 / Outlook through Microsoft Graph, and Exchange Web Services as sources and destinations; JMAP destinations and vCard files.
- Calendars: CalDAV, Microsoft 365 / Outlook through Microsoft Graph, and Exchange Web Services as sources and destinations; JMAP destinations and iCalendar files.
- Account settings: Gmail, ManageSieve, and JMAP (including Stalwart) for filters, vacation replies, and signatures.
- Takeout `.zip` archives containing `.vcf` or `.ics` files are supported.

Mail migrations use incremental checks on repeat runs. The per-job **Full check every N hours**
setting controls how often all folders are re-read (default 24 hours; set to `0` to re-read every
run).

The UI has no login and is intended for a trusted private LAN. Do not expose it directly to the
public internet.

## Quick start

On an x86 Synology NAS with Container Manager / Docker Compose:

1. Create a directory for the project and place the repository's `docker-compose.yml` there.
2. In that directory, create a `.env` file containing a stable secret key:

   ```dotenv
   EMAIL_SYNC_SECRET_KEY=replace-with-a-long-random-value
   EMAIL_SYNC_PASSWORD=choose-a-web-ui-password
   ```

   Generate a value with a password manager or `openssl rand -hex 32`. Keep this value safe:
   it is used to encrypt saved endpoint credentials. `EMAIL_SYNC_PASSWORD` protects the web UI;
   when it is not set, a random password is generated on first start and saved as
   `admin-password` in the data volume (the startup log names the file).
3. Start the application with the published image:

   ```sh
   docker compose pull
   docker compose up -d
   ```

   To upgrade later, run the same two commands. Use `docker compose up -d --build` instead to
   build from a local checkout.
4. Open `http://<nas-address>:8080` and sign in with the web UI password. The UI serves plain
   HTTP; to keep passwords off the LAN in clear text, put it behind an HTTPS reverse proxy
   (for example the Synology reverse proxy) that preserves the `Host` header.

The named `email-sync-data` volume stores the SQLite database, encryption key when no key was
configured, and any uploaded Takeout files. Back this volume up before upgrading or moving hosts.
Changing `EMAIL_SYNC_SECRET_KEY` after creating jobs makes their saved credentials unreadable.

## Updating changed contacts and events

By default, contacts and events already copied are updated when their source content changes.
Destination-only edits are left alone; when both sides changed, the source wins. The first run
records a baseline for items already present at the destination, so those items are updated only
after a later source change. Turn off **Update contacts and events that changed on the source**
to keep the previous skip-existing behavior. Items matched only by fingerprint with a different
UID are not updated, and items are never deleted.

## Choosing address books and calendars

Address books and calendars are selected with opt-out checkboxes: new source collections are
included automatically. Each collection uses a same-name destination collection, which is created
when needed. Use the collapsed **Advanced: exclude list and mapping** section to exclude or rename
collections. Save a Takeout-file migration before loading its collections in the Edit form. In
two-way DAV sync, unticking a collection pauses its tracking without deleting its items.

## Google sign-in (OAuth)

The Google preset uses an OAuth client that you create in your own Google Cloud project:

1. In Google Cloud Console, create a project and enable **CalDAV API** and **Google Contacts
   CardDAV API**.
2. Configure the OAuth consent screen as **External**, add yourself as a test user, and add these
   scopes: `openid`, `email`, `https://mail.google.com/`,
   `https://www.googleapis.com/auth/gmail.settings.basic`,
   `https://www.googleapis.com/auth/carddav`, and
   `https://www.googleapis.com/auth/calendar`.
3. Create credentials as **OAuth client ID → Desktop app**.
4. In Email Sync, create an account, choose **Google**, enter the client ID and secret, and save.
   Select **Sign in with OAuth** and continue past Google's “unverified app” warning. If the
   browser cannot reach the callback, copy the complete `127.0.0.1` address from the browser and
   paste it into the account page to finish sign-in.

While the consent screen publishing status is **Testing**, Google refresh tokens expire after
7 days; affected jobs pause until you sign in again and resume them. Switching the consent screen
to **In production** avoids this testing-mode expiry. Gmail IMAP access must also be enabled in
Gmail settings.

## Google Workspace service accounts (domain-wide delegation)

For administrator-managed migrations without mailbox passwords, use a Google Workspace service
account with domain-wide delegation (DWD):

1. In Google Cloud Console, create a service account and enable domain-wide delegation for it.
2. Create a JSON key for the service account and keep the downloaded file private.
3. In Google Admin console, open **Security → Access and data control → API controls → Manage
   domain-wide delegation**. Add the service account's numeric client ID and authorize these
   comma-separated scopes:

   ```text
   https://www.googleapis.com/auth/gmail.imap_admin,https://www.googleapis.com/auth/gmail.settings.basic,https://www.googleapis.com/auth/gmail.labels,https://www.googleapis.com/auth/carddav,https://www.googleapis.com/auth/calendar
   ```

4. In Email Sync, add an account of type **Google Workspace (service account)** and paste the JSON
   key. Select it for a Gmail/IMAP, Gmail settings, CardDAV, or CalDAV endpoint, then enter the user's
   address in **Act as mailbox**. For many users, use **Bulk create** with the Workspace account on the
   appropriate endpoints.

The `gmail.imap_admin` scope is DWD-only; it exposes all mailbox labels, including hidden labels,
and ignores folder size limits. CardDAV and CalDAV DWD are expected to work but have not been
verified against a real Workspace tenant. The JSON key is a powerful credential: Email Sync stores
it encrypted and never renders it back after saving. Keep the encryption key and data volume
protected.

Google Account app passwords and Google Takeout exports remain supported alternatives. App
passwords can be used for Gmail IMAP; Takeout `.vcf`, `.ics`, or `.zip` files can be used as
contacts and calendar sources. Each `.vcf`/`.ics` file (or zip entry) may be up to 200 MB, a
migration's Takeout files may expand to 500 MB in total, and a zip may hold up to 10,000
`.vcf`/`.ics` files.

## Microsoft 365 / Outlook.com sign-in (OAuth)

Microsoft 365 / Outlook.com mail uses IMAP with OAuth. Register a public-client app in Microsoft
Entra:

1. In the Microsoft Entra admin center, go to **App registrations → New registration** and choose
   **Accounts in any organizational directory and personal Microsoft accounts**. For one
   organisation only, choose single tenant and enter that tenant's ID or domain in **Tenant**.
2. Under **Authentication → Add a platform → Mobile and desktop applications**, add the custom
   redirect URI `http://127.0.0.1/oauth/callback`. Microsoft ignores the port for loopback addresses.
   If the form refuses it, add it under **Manifest** as a public-client redirect URI.
3. Copy the **Application (client) ID**. No client secret is needed.
4. In Email Sync, create an account, choose **Microsoft 365 / Outlook**, paste the client ID, save,
   and sign in. Use the account with a Generic IMAP source.

Set `EMAIL_SYNC_MICROSOFT_CLIENT_ID` in `.env` to supply a default client ID. Work/school tenants may
require an administrator to approve the app. IMAP must be enabled for the mailbox in Exchange admin center →
mailbox → **Email apps**. Repeat syncs read all flags if the server lacks CONDSTORE.

Microsoft 365 / Outlook can also be used as a contacts or calendar source and destination. Choose
it for the endpoint and select the saved account. These are one-way migrations. Existing accounts
must sign in again once to grant Graph write consent before using either destination. Accounts
signed in before shared-mailbox support must sign in again once to grant shared contacts/calendar
access. To migrate shared mailbox data, sign in as a user
with Full Access to the mailbox, then enter its address in **Shared mailbox (optional)** on the
IMAP or contacts/calendar endpoint. Bulk create supports shared mailboxes too. For IMAP, use the
mailbox's email address; for Graph contacts and calendars, use the mailbox's sign-in name (UPN) or
object ID, which can differ from its email address.

Nested contact folders are migrated as address books named with their ancestor path, such as
`Work › Clients`. Graph contact creation stores the source vCard UID for safe repeat imports.
After upgrading, the first run of an existing Microsoft → CardDAV/JMAP contacts job rewrites each
contact once to add profession, IM addresses, and email display names.
Only three email addresses are written to Microsoft contacts; overflow email addresses, extra URLs
and IM addresses, and yearless birthdays are preserved in personal notes. Contact photos are copied
in both directions; Graph destinations upload photos up to 4 MiB and skip larger ones. The Graph
contacts source's **Copy contact photos (one extra request per contact)** option is on by default
and can be disabled per job.

Binary file attachments are copied with Graph calendar events in both directions. Graph sources
skip inline and non-file attachments and files larger than 25 MiB. Attachments on a standalone event
or recurring series master are copied; files attached only to a changed occurrence are not. Graph
destinations use a single-request upload below 3 MiB and upload sessions for files from 3 MiB through 150 MiB;
larger files are skipped. URI attachments are not uploaded as files; their URLs are kept in the
event description. The Graph calendar source's **Copy event attachments** option is on by default
and can be disabled per job. Photo bytes and attachment metadata are read from Microsoft on every
source scan when enabled, which can slow large mailboxes. Attachment contents are downloaded only
when an event is written, not when it is listed. After upgrading, existing Microsoft-source jobs
that now include photos or attachments rewrite affected contacts or events once to include the newly
copied data; subsequent runs are stable.

For calendar destinations, attendees and the organizer are written into the event description
because sending a Graph event with attendees sends invitations; Email Sync never sends the Graph
`attendees` property. Unsupported repeat rules and tasks/journal entries fail clearly rather than
being flattened. Plain monthly or yearly repeats on days 29–31 may move to the last day of shorter
months in Outlook; Email Sync logs a warning when importing them. Floating event times are treated
as UTC. A changed recurring event is recreated instead of patched in place. Teams meeting settings
are not copied; the meeting join link is added to the event description.

## Microsoft 365 app-only access

Microsoft 365 app-only access uses client credentials and requires a specific tenant ID or domain;
`common`, `organizations`, and `consumers` cannot be used:

1. Register a single-tenant app in Microsoft Entra and copy its application (client) ID and tenant
   ID or verified domain. Choose a client secret or certificate credential in Email Sync.
2. Add the **IMAP.AccessAsApp** application permission under **Office 365 Exchange Online**, and
   **Contacts.Read** and **Calendars.Read** application permissions under **Microsoft Graph** for
   sources. For destination use, also add **Contacts.ReadWrite** and **Calendars.ReadWrite**. Grant
   admin consent.
3. For IMAP, connect to Exchange Online PowerShell and register the service principal and mailbox
   access:

   ```powershell
   Connect-ExchangeOnline -Organization <tenant>
   New-ServicePrincipal -AppId <client ID> -ObjectId <Enterprise application object ID>
   Add-MailboxPermission -Identity <mailbox> -User <service principal ID> -AccessRights FullAccess
   ```

4. In Email Sync, add **Microsoft 365 (app-only)** with the tenant and app client ID. For a client
   secret credential, paste the secret. For a certificate credential, generate a one- or two-year
   certificate or upload a matching RSA private key and certificate PEM. Download the `.cer` from
   the saved account, then in Entra go to **App registrations → your app → Certificates & secrets
   → Certificates → Upload certificate** and upload it. Renew the certificate in Email Sync and
   Entra before it expires. Select the account for IMAP or a Microsoft Graph contacts/calendar
   source or destination, then enter each target user's address in **Act as mailbox**. For multiple
   users, use **Bulk create**.

Microsoft Graph application permissions granted in Entra reach every mailbox in the tenant. To
limit access to selected mailboxes, do not grant `Contacts.Read`, `Calendars.Read`,
`Contacts.ReadWrite`, or `Calendars.ReadWrite` in Entra. Instead, assign the equivalent
**Application Contacts.Read**, **Application Calendars.Read**, **Application Contacts.ReadWrite**,
or **Application Calendars.ReadWrite** roles through Exchange RBAC for Applications with a
management scope. Entra grants are unscoped and override any RBAC scope.

For Graph contacts and calendars, **Act as mailbox** must be the user's sign-in name (UPN) or
object ID; either can differ from their email address. Contacts and calendars remain one-way
migrations. Client secrets expire; replace the secret on the account page when rotated. Certificate
private keys are stored encrypted and never rendered back.

## Exchange (EWS)

EWS is a one-way mail, contacts, and calendars source and destination for on-premises Exchange and Stalwart's Exchange mode.
Enter the full service URL, including `/EWS/Exchange.asmx`, and choose NTLM (the default) or Basic
authentication. Autodiscover is not used. For Exchange Online, use Microsoft 365 instead: Microsoft
is retiring EWS in Exchange Online.

For Exchange impersonation, assign the ApplicationImpersonation role to the admin account:

```powershell
New-ManagementRoleAssignment -Name EmailSyncImpersonation -Role ApplicationImpersonation -User <admin>
```

Choose **EWS impersonation** in the saved account and enter the target mailbox in **Act as mailbox**.
Alternatively, grant the admin **Full Access** to the target mailbox and choose **EWS delegate**:

```powershell
Add-MailboxPermission -Identity <mailbox> -User <admin> -AccessRights FullAccess
```

For Stalwart, enable its Exchange singleton with
`stalwart-cli update Exchange --field enable=true`. Basic authentication works with the existing
`user%admin` Stalwart login mode. Without admin access, use the mailbox address as the username, or
enter it in **Mailbox address** when the username is not an email address.

EWS mail destinations copy the original MIME content into the matching folder and request preservation
of Seen, Flagged, Answered, Draft and delivery time. Server support for some EWS properties may vary.
Draft changes after the initial copy, keywords and categories are not synchronized; EWS mail is
one-way only. EWS mail sources do not currently read categories or Answered state.

EWS contacts and calendars are one-way destinations as well as sources. EWS enumerates all mail
folders, contact folders and calendar folders on each run. EWS sources can skip contact photos and
event file attachments in the job options; inline attachments are not copied. Destinations copy
contact photos and event file attachments when present in the incoming vCard or iCalendar data.
Destination collection paths match the EWS folder hierarchy, so a root-level `Work` folder and a
subfolder `Contacts › Work` remain distinct.
EWS distribution lists are skipped and are not copied as contacts.
Contact fields and phone labels not represented by vCard are preserved in the contact's notes.
The EWS complete-name title field is read-only in exchangelib, so vCard honorific prefixes are not
written.
EWS calendar destinations never set attendees or send invitations; organizer and attendee details
remain in the event description. EWS destinations copy contacts and calendar events, including
supported recurrence, reminders, categories, sensitivity, availability and location. Contact photos
up to 4 MiB and event file attachments up to 150 MiB are copied; inline attachments are skipped and
URI attachments remain in the event description. Photo and event-attachment uploads have not been
verified against Stalwart.

Stalwart does not retain the EWS `EmailSyncUid` or `EmailSyncPending` named properties. Contact
deduplication on Stalwart therefore uses the migration pipeline's contact fingerprint; calendar
deduplication uses the native UID. Crash-safe recovery for multi-step recurring-event and attachment
writes relies on `EmailSyncPending` and therefore requires an Exchange server that retains named
properties. EWS mail draft changes after the initial copy, keywords and categories are not
synchronized; EWS mail is one-way only. EWS mail sources do not currently read categories or
Answered state. EWS-specific properties that have no Graph/vCard/iCalendar equivalent are not copied.
The HTTP adapter is shared process-wide, but insecure TLS applies only to configured origins. NTLM has
not been tested against a real Exchange server.

## Google Takeout mail (mbox)

Choose **Google Takeout (mbox)** as the mail source to import `.mbox`, `.zip`, `.tgz`, or
`.tar.gz` exports into an IMAP or JMAP destination. This is a one-way migration. Uploaded archives
are unpacked and indexed under the data directory; the original `.mbox` files are read in place.
The label picker becomes available after a dry run has read the files once.

For large exports, place the files in the project’s `import` directory and select them from the
Import folder list in the migration form. Compose mounts it read-only at `/import`, and the
container reads it as UID `10001`; the files and every parent directory must be readable/traversable
by that UID. If you change the mount path, set `EMAIL_SYNC_IMPORT_DIR` and update the Compose bind
mount target together. For example:

```sh
mkdir -p import
chmod -R a+rX import
```

Chat exports are skipped. Gmail’s Spam and Trash labels are excluded unless their respective
options are enabled. Mboxrd `>From` unescaping is not applied, and pause/cancel requests take effect
after unpacking and indexing finish.

## Gmail to Stalwart

1. For mail, select the saved Google account as the Gmail source. Alternatively, use a Gmail app
   password with the Gmail source fields.
2. Configure Stalwart as the JMAP destination. Use the account's JMAP base URL, for example
   `https://mail.example.com`, and the full account name and password (or a JMAP token). Allow
   self-signed TLS only for a trusted test server.
3. For contacts and calendars, select the saved Google account as the CardDAV/CalDAV source, or
   use Google Takeout files. Configure Stalwart's CardDAV, CalDAV, or JMAP endpoints as the
   destinations. JMAP imports require the server's vCard and iCalendar parse capabilities.
   DAV/JMAP credentials may be left blank to reuse credentials from that side's mail endpoint.
4. Use the folder, address-book, and calendar pickers to choose collections and, if needed, enter
   destination names. New source collections are included automatically. The collapsed advanced
   sections expose the saved exclusion and mapping settings behind the pickers. Run a dry run first
   and review its progress before running a real copy.

## Editing migrations

Paused and completed migrations can be edited from their job page. Leave a saved password blank
to keep it when the server and username are unchanged. Dry runs can be edited until the settings
are ready, then use **Run for real** to disable dry-run and copy, or uncheck **Dry run** before
choosing **Save and run**. Changing a source or destination clears that type's copy records so
already-copied items are matched against the new endpoint. This does not delete destination data.

Gmail's IMAP bandwidth limits can temporarily throttle large migrations. Email Sync honors
server throttling, waits, and continues without counting a throttle wait as a failed item.

## Saved accounts and sign-in (OAuth)

Create a saved account from **Accounts** and select it in any compatible job endpoint. Passwords,
static tokens, OAuth client secrets, and access/refresh tokens are encrypted in the data directory;
the UI never displays their values. OAuth uses authorization code with PKCE and refreshes tokens
automatically while jobs run. If access is revoked or refresh expires, the job pauses and links to
the account; sign in again, then resume the job.

For Stalwart, distinguish a local Stalwart account from an external identity provider. OAuth sign-in
uses the issuer's authorization server, not the Stalwart mailbox password: Stalwart accepts tokens
from an identity provider it is configured to trust. If Stalwart delegates authentication to
Authentik, Keycloak, or another IdP, enter that provider's **issuer URL** in the saved account's
OAuth settings (not the Stalwart URL). Leave issuer blank only when OAuth metadata is served from
the account's server URL. An administrator must configure the IdP trust and scopes on Stalwart.

After approving access, the browser may show a page that cannot be reached at `127.0.0.1`. Copy the
complete address from the browser and paste it into the saved account page to finish sign-in. The
Google preset uses this authorization-code flow; the OAuth device authorization flow is not
included.

## Admin accounts and bulk migrations

For server-side mailbox administration, create a saved password account using the administrator’s
own username and password, then choose its **Admin access** mode:

- **Stalwart impersonation** uses `mailbox%admin` and supports IMAP, JMAP, CardDAV, and CalDAV.
  Give the Stalwart administrator the `impersonate` permission.
- **Master user** uses `mailbox*admin` by default and supports IMAP. Set **Master user separator**
  to match the Dovecot `master_user_separator` value when it is not `*`.
- **SASL authorization identity** logs in as the administrator and requests the target mailbox as
  the authorization identity. It supports IMAP servers that advertise `AUTH=PLAIN` (including
  Dovecot and Cyrus configurations that permit this access).

Choose a saved admin account for the endpoint and enter **Act as mailbox** for the user being
migrated. Google and Microsoft OAuth accounts do not support these server admin login modes;
Google Workspace DWD service accounts are described above.

For many users, open **Bulk create** and choose the source and destination admin accounts for each
endpoint. Enter one mailbox per line (`source`), or a source and destination using `source,
destination`, `source destination`, `source -> destination`, or `source → destination`. Blank
lines and lines beginning with `#` are ignored. Bulk creation previews one migration per line and
creates all of them as dry runs in a batch. Review the dry-run results; **Run all for real** starts
only the batch jobs that completed successfully without errors.

## Account settings

Account settings migrations support Gmail API, Microsoft 365 (Graph), Exchange (EWS), ManageSieve,
and JMAP endpoints. Gmail filters copy directly between Gmail accounts; between Gmail, Sieve, and
Microsoft 365 or Exchange, supported filters are translated rather than copied verbatim. Gmail criteria include `from`,
`to` (which also matches Cc), `cc`-only, `subject`, `list`, body phrases, attachment and size tests,
quoted phrases, negation, and OR groups. Sieve translation supports `header`/`address` contains
tests (and exact address tests), `list-id`, body contains, size, `allof`, `anyof`, and `not`.
Unsupported criteria and actions are reported and skipped as whole rules; forwarding is never
copied. Only active Sieve scripts are translated to Gmail filters.

Gmail filters are immutable: when a filter owned by this job changes, Email Sync creates its
replacement before deleting the old copy. It only replaces a prior copy that still matches the
recorded content; destination edits are never overwritten. A changed or deleted destination copy
that is no longer safe to replace is left alone.

Sieve scripts are copied between ManageSieve and JMAP as scripts. Inactive scripts are not
translated to Gmail. Flags are applied in a first pass and folder actions in a second pass so
matching Gmail filters retain their additive behavior. When the Sieve server advertises
`variables`, label and important copies are recorded and the final archive logic files into an
already-filed mailbox when possible, avoiding a duplicate copy; trash suppresses the archive
fileinto. Without `variables`, an archived rule with labels uses its first label as the primary
fileinto and copies any remaining labels, while archive-only rules are skipped. Email Sync's
generated archive logic is not translated back into rules because Sieve `set` actions remain
unsupported. ManageSieve and JMAP copy scripts and vacation responses, while signatures can only
be written to existing JMAP identities; unmatched identities are skipped rather than created.
ManageSieve cannot store signatures, and Microsoft 365 and Exchange do not expose a supported
signatures API.

Stalwart exposes its generated vacation script as `managed`. When a JMAP source advertises
VacationResponse support, Email Sync skips that generated script and copies the vacation response
separately. Stalwart's generated `managed` script can also contain mail rules and blocked/safe
sender lists, so those generated rules and lists are not migrated by this skip.

Inactive scripts are copied before the active script. Email Sync activates a copied source script
only when the destination has no active script or the active script is already the copy owned by
this job; otherwise it leaves the copy inactive and preserves the destination's active script.
When a destination name is already used by different content that this job does not own, the copy
uses a ` (migrated)` suffix. A destination script previously copied by the job is updated only if
its content still matches the recorded copy; user edits are never overwritten.

Gmail vacations that restrict replies to contacts or a domain are skipped for non-Gmail
destinations, because copying them would reply to more senders than the source does. Gmail OAuth
accounts must sign in again on the account page to grant the `gmail.settings.basic` scope before
writing settings; existing OAuth tokens remain usable as read-only sources. Google Workspace
service accounts need the `gmail.settings.basic` and `gmail.labels` domain-wide delegation scopes.

On a destination with one active Sieve script, the generated filters script and vacation reply
cannot both be active. Email Sync never lets a vacation displace an active filter: it skips the
vacation with a warning.

Microsoft 365 (Graph) settings translate the supported subset of Outlook rules: sender, recipient,
subject and body text, body-or-subject text, attachments, and size ranges, plus folder move/copy,
archive, delete, mark-read, and stop actions. A single supported exception predicate is translated
as a negated test; rules with unsupported predicates, multiple exceptions, or unsupported actions
are skipped as a whole. Outlook size ranges are in KB and their minimum and maximum bounds are
inclusive; Email Sync converts the supported bounds to bytes. Forwarding is never copied.
Graph-to-Graph migrations copy rules directly, preserving Graph predicates, exceptions, categories,
and enabled state while skipping read-only and forwarding rules. Stop processing is preserved
natively for Graph destinations; for Gmail and Sieve destinations, Email Sync constrains later
translated rules so earlier stop matches are excluded. An unconditional stop makes later rules
unreachable.

Graph automatic replies preserve the internal and external HTML messages and audience on
Graph-to-Graph migrations. Other sources map their reply body and schedule to Graph; contacts-only
restrictions cannot be represented safely and are skipped when translating to Graph. Microsoft
OAuth accounts must sign in again on the account page to grant `MailboxSettings.ReadWrite` and
`Mail.ReadWrite`. App-only accounts need both application permissions and admin consent.
Delegated access can only reach the signed-in mailbox because Graph has no delegated permission
for another mailbox's settings; use an app-only account with Act as for shared mailboxes.

Exchange (EWS) settings reuse the Outlook rule translation and copy rules directly between
Microsoft 365 and Exchange, preserving predicates and actions both services can store. Exchange-only
conditions (`fromConnectedAccounts`, `itemClasses`, `messageClassifications`, and `withinDateRange`)
are retained when copying to Exchange but skipped when the destination is Microsoft 365. Rule writes
preserve Outlook client-side send rules; if Exchange reports that such rules block a write, remove or
convert them in Outlook before retrying. Graph v1.0 also supports `isApprovalRequest`,
`isPermissionControlled`, `isReadReceipt`, `isSigned`, and `isVoicemail`; these are not treated as
Exchange-only conditions.
EWS minimum and maximum size bounds use kilobytes, matching Graph's `sizeRange`, so direct Outlook
copies preserve those values without unit conversion. EWS automatic
replies map to the same Graph-shaped setting, including scheduled dates and the internal/external
messages. EWS signatures are skipped because no supported API exposes them. For a target mailbox,
the EWS account's impersonation or delegate access must permit managing that mailbox's inbox rules
and automatic replies (OOF).

## Resume and duplicate handling

Each source item is recorded in a local ledger before and after upload. When a run resumes, it
reconciles unfinished uploads against the destination and only copies missing messages. It also
indexes destination messages before copying, so messages already copied by another tool are
counted and not re-imported. Message matching uses Message-ID where available and a stable
header fingerprint otherwise. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for details and
limitations. JMAP calendar destinations match existing events by UID only and do not use event
fingerprints.

## Updating copied mail state

Repeat syncs update flags and labels on already-copied messages by default, without downloading or
uploading message bodies. Only source-side flag changes are applied; destination-only flag edits
are preserved unless that same flag changed at the source. Removed labels are left in place by
default. Enable **Also remove from folders whose label was removed** to remove stale destination
copies; the last copy is always protected, and IMAP removal requires UIDPLUS support on the
destination server.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `EMAIL_SYNC_DATA_DIR` | `/data` | Persistent database, key, and uploads directory |
| `EMAIL_SYNC_SECRET_KEY` | generated key file | Stable secret used to encrypt stored credentials |
| `EMAIL_SYNC_PASSWORD` | generated `admin-password` file | Password for signing in to the web UI; changing it signs out existing sessions |
| `EMAIL_SYNC_MAX_CONCURRENT_JOBS` | `4` | Maximum number of jobs running at once |
| `EMAIL_SYNC_AUTO_RESUME` | `true` | Resume queued/running jobs after a process restart |
| `EMAIL_SYNC_LOG_LEVEL` | `INFO` | Application log level |
| `EMAIL_SYNC_MAX_UPLOAD_MB` | `2048` | Largest file accepted per browser upload; put bigger mbox exports in the import folder |
| `EMAIL_SYNC_OAUTH_REDIRECT_URI` | `http://127.0.0.1:8080/oauth/callback` | Loopback callback URI registered with OAuth servers |
| `EMAIL_SYNC_BASE_URL` | unset | Public base URL used in notification links |
| `EMAIL_SYNC_SMTP_HOST` | unset | SMTP host; setting it enables email notifications |
| `EMAIL_SYNC_SMTP_PORT` | `587` | SMTP port |
| `EMAIL_SYNC_SMTP_SECURITY` | `starttls` | SMTP security: `starttls`, `ssl`, or `none` |
| `EMAIL_SYNC_SMTP_USERNAME` | unset | SMTP username |
| `EMAIL_SYNC_SMTP_PASSWORD` | unset | SMTP password |
| `EMAIL_SYNC_SMTP_FROM` | unset | SMTP sender address |
| `EMAIL_SYNC_SMTP_TO` | unset | Comma-separated notification recipient addresses |
| `EMAIL_SYNC_WEBHOOK_URL` | unset | Webhook URL; setting it enables webhook notifications |
| `EMAIL_SYNC_WEBHOOK_FORMAT` | `json` | Webhook format: `json`, `ntfy`, `discord`, `slack`, or `homeassistant` |
| `EMAIL_SYNC_WEBHOOK_HEADER_NAME` | unset | Optional webhook header name |
| `EMAIL_SYNC_WEBHOOK_HEADER_VALUE` | unset | Optional webhook header value |

## Migration notifications

Configure email, webhooks, completion/failure events, and optional daily or weekly summaries on
**Notifications**. Saved SMTP passwords and webhook header values are encrypted at rest. The
environment variables above override matching saved settings and appear read-only in the UI.
Notification delivery uses a durable outbox with independent per-channel retries; delivery
problems do not change migration results. Jobs can opt out with **Send notifications for this
migration**.

## Development and tests

Python 3.11 or newer is supported. Install development dependencies and run the unit suite:

```sh
python -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest -q
```

Integration tests require Docker Compose and local service ports listed in
[`tests/integration/README.md`](tests/integration/README.md):

```sh
docker compose -f tests/integration/docker-compose.yml up -d
tests/integration/setup.sh
.venv/bin/pytest -q -m integration
docker compose -f tests/integration/docker-compose.yml down
```

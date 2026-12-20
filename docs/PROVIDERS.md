# Provider setup

This guide describes provider-specific account setup, endpoint selection, permissions, and current
limits. Create saved accounts in **Accounts**, then select them for compatible migration endpoints.
The sections marked **Not tested against a real account** describe provider setup without a live
account check; see [Testing](TESTING.md) for the live-test safety rules and case catalogue.

## CardDAV and CalDAV destination limits

iCloud and Google do not allow Email Sync to create address books or calendars. For a one-way
contacts migration, if the destination has exactly one existing address book, contacts are copied
there. Otherwise, create an address book or map each source collection to one in the job's collection
options. Calendars must be created on the destination or mapped to an existing calendar.

Google CardDAV and CalDAV support has not been tested. When a CardDAV destination advertises only
vCard 3.0, Email Sync converts vCard 4.0 contacts to vCard 3.0 before writing them.

## Google OAuth

1. In Google Cloud Console, create a project and enable the **CalDAV API** and **Google Contacts
   CardDAV API**.
2. Configure the OAuth consent screen as **External**. Add your account as a test user and configure
   these scopes:
   - `openid`
   - `email`
   - `https://mail.google.com/`
   - `https://www.googleapis.com/auth/gmail.settings.basic`
   - `https://www.googleapis.com/auth/carddav`
   - `https://www.googleapis.com/auth/calendar`
3. Create an OAuth client ID with application type **Desktop app**.
4. In Email Sync, add an account of type **Google**, enter the client ID and client secret, and save.
5. Choose **Sign in with OAuth**. If the browser cannot reach the loopback callback, copy the
   complete callback URL from the browser and enter it in **Complete callback URL** on the account
   page.

### Use it in a migration

- Use the saved account with a Gmail mail source. The provider preset connects to
  `imap.gmail.com:993` over SSL.
- Use it as a CardDAV or CalDAV source or destination for contacts and calendars.
- Use it with a `gmail_api` account-settings endpoint for filters, vacation replies, and signatures
  where the provider supports them.

### Limits

- The normal Google OAuth preset does not request `gmail.labels`; the Gmail API settings scopes are
  `gmail.settings.basic`. Gmail labels used for mail migration are read over IMAP.
- Google Workspace domain-wide delegation, not this user OAuth preset, uses `gmail.labels` for
  Gmail API settings.
- Gmail IMAP must be enabled for the mailbox. Google app passwords can be used with a password
  account where the Google account's security policy permits them.
- While the consent screen publishing status is **Testing**, Google refresh tokens expire after
  seven days. Affected jobs pause until you sign in again and resume them. Switching the consent
  screen to **In production** avoids this testing-mode expiry.
- The Google OAuth device authorization flow is not implemented.

## Google Workspace service account (domain-wide delegation)

1. In Google Cloud Console, create a service account and enable domain-wide delegation.
2. Create a JSON key for the service account and keep the downloaded file private.
3. In Google Admin console, open **Security → Access and data control → API controls → Manage
   domain-wide delegation**. Add the service account's numeric client ID and authorize these
   comma-separated scopes:

   ```text
   https://www.googleapis.com/auth/gmail.imap_admin,https://www.googleapis.com/auth/gmail.settings.basic,https://www.googleapis.com/auth/gmail.labels,https://www.googleapis.com/auth/carddav,https://www.googleapis.com/auth/calendar
   ```

4. In Email Sync, add an account of type **Google Workspace (service account)** and paste the JSON
   key. Save the account; the key is encrypted and is not rendered back into the form.
5. On the account page, copy the displayed client ID and authorized scopes into the Admin console if
   you have not already done so.

### Use it in a migration

- Select the account for a Gmail/IMAP mail endpoint, a Gmail API settings endpoint, or a CardDAV or
  CalDAV endpoint.
- Enter the target mailbox in **Act as mailbox**. Use **Bulk create** to create one dry-run
  migration per mailbox.

### Limits

- `gmail.imap_admin` is the Workspace domain-wide delegation scope selected for the Gmail/IMAP
  endpoint. It exposes all mailbox labels, including hidden labels, and ignores IMAP folder size
  limits.
- CardDAV and CalDAV domain-wide delegation are configured by the provider preset but have not been
  verified against a real Workspace tenant.
- Service-account JSON keys are powerful credentials. Protect the key and the Email Sync data
  volume, including its encryption key.

## Microsoft 365 / Outlook delegated OAuth

1. In Microsoft Entra, create an app registration. For accounts in one organization, choose
   **Accounts in this organizational directory only** and enter the tenant ID or verified domain
   in Email Sync. For Outlook.com personal accounts, choose **Accounts in any organizational
   directory and personal Microsoft accounts**, or **Personal Microsoft accounts** only. Use
   `common` or `consumers` in the account form's **Tenant ID, domain, or OAuth tenant** field.
2. Under **Authentication → Add a platform → Mobile and desktop applications**, add the loopback
   redirect URI `http://127.0.0.1/oauth/callback`. Microsoft ignores the port for loopback
   redirect URIs, so this URI matches any local port. Email Sync's callback defaults to
   `http://127.0.0.1:8080/oauth/callback` and can be changed with
   `EMAIL_SYNC_OAUTH_REDIRECT_URI`. If the form does not accept the URI, add it under the app
   manifest as a public-client redirect URI. See
   [reverse proxy and OAuth setup](INSTALL.md#reverse-proxies-and-oauth).
3. Copy the **Application (client) ID**. A public client does not need a client secret.
4. In Email Sync, add **Microsoft 365 / Outlook**, enter the client ID and optional tenant, save,
   then sign in. `EMAIL_SYNC_MICROSOFT_CLIENT_ID` can supply the default client ID for new accounts.
5. If the tenant requires it, have an administrator approve the app. Enable IMAP for each mailbox in
   Exchange admin center under **Email apps**.

The delegated app preset requests `openid`, `email`, `profile`, and `offline_access`;
`IMAP.AccessAsUser.All`; Graph `Contacts.Read`, `Calendars.Read`, `Contacts.Read.Shared`,
`Calendars.Read.Shared`, `Contacts.ReadWrite`, `Calendars.ReadWrite`, `Contacts.ReadWrite.Shared`,
`Calendars.ReadWrite.Shared`; and `MailboxSettings.ReadWrite` plus `Mail.ReadWrite` for account
settings. For Graph API calls, the application requests the resource-specific scopes it needs.
Existing accounts may need to sign in again to grant new consent.

### Use it in a migration

- Use the saved account with an IMAP mail source or destination.
- Choose Microsoft 365 / Outlook for a Graph contacts or calendar endpoint. To use a shared mailbox,
  sign in as a user with Full Access, then enter the mailbox's UPN or object ID in **Act as mailbox**.
  For IMAP, use its email address.
- Use a `graph_settings` endpoint for account settings on the signed-in mailbox.

### Limits

- Graph contacts and calendars are one-way migrations. Delegated account settings can access only
  the signed-in mailbox; Graph does not provide delegated access to another mailbox's settings.
- Existing Microsoft accounts must sign in again to grant Graph write consent before using Graph
  destinations. Accounts created before shared mailbox support must sign in again to grant shared
  contacts/calendar scopes.
- Repeat IMAP runs read all flags if the server does not support CONDSTORE.
- Microsoft Graph source reads can fetch photo bytes and event attachment metadata on each source
  scan when those options are enabled. Attachment contents are downloaded only when an event is
  written.
- Contact photos copy in both directions. Graph destinations skip photos larger than 4 MiB; the
  source option is on by default, can be disabled per job, and costs one additional request per
  contact.
- Nested contact folders become address books named with their ancestor path. Graph contact
  creation stores the source vCard UID for repeat imports. After upgrading, an existing
  Microsoft-to-CardDAV/JMAP contacts job rewrites each contact once to include profession, IM
  addresses, and email display names.
- Graph calendar sources skip inline and non-file attachments and files larger than 25 MiB. Files
  attached only to a changed occurrence are not copied. Standalone events and recurring series
  masters are included. The source attachment option is on by default. Graph destinations upload
  attachments below 3 MiB in one request and use upload sessions from 3 MiB through 150 MiB; larger
  files are skipped. URI attachments remain as URLs in the event description.
- Graph destinations do not send invitations: attendee and organizer information is written into
  the event description, not the Graph `attendees` property. Floating event times are treated as
  UTC; unsupported repeat rules, tasks, and journal entries fail rather than being flattened.
- Plain monthly or yearly repeats on days 29–31 may move to the last day of shorter months in
  Outlook; Email Sync logs a warning. Changed recurring events are recreated instead of patched,
  and Teams meeting join links are added to the event description.
- When upgrading to a release that adds photo or attachment options, existing Microsoft-source
  jobs rewrite affected contacts or events once; later runs are stable.
- Contact conversion keeps only three email addresses in Microsoft contacts; overflow email
  addresses, extra URLs and IM addresses, and yearless birthdays are preserved in personal notes.
  Nested contact folders become address books named with their ancestor path.
- Shared mailbox contacts and calendars use a UPN or object ID, which can differ from the mailbox's
  email address.

## Microsoft 365 app-only access

1. Register a **single-tenant** app in Microsoft Entra and copy its client ID and tenant ID or
   verified domain. The `common`, `organizations`, and `consumers` tenant values are not accepted.
2. Add **IMAP.AccessAsApp** as an application permission under **Office 365 Exchange Online** for
   IMAP mail. For Graph contacts and calendars, add **Contacts.Read** and **Calendars.Read** for
   sources; also add **Contacts.ReadWrite** and **Calendars.ReadWrite** for destinations. For
   account settings, add **MailboxSettings.ReadWrite** and **Mail.ReadWrite**. Grant admin consent
   to all required permissions.
3. For IMAP mailbox access, connect to Exchange Online PowerShell and register the service
   principal and mailbox permission:

   ```powershell
   Connect-ExchangeOnline -Organization <tenant>
   New-ServicePrincipal -AppId <client ID> -ObjectId <Enterprise application object ID>
   Add-MailboxPermission -Identity <mailbox> -User <service principal ID> -AccessRights FullAccess
   ```

4. In Email Sync, add **Microsoft 365 (app-only)**, enter the tenant and app client ID, and choose a
   client secret or certificate credential. For a secret, paste the client secret. For a
   certificate, generate a one- or two-year certificate in the account form or upload a matching
   RSA private key and certificate PEM. The private key is stored encrypted.
5. Download the account's `.cer` file and upload it in Entra under **App registrations → your app →
   Certificates & secrets → Certificates → Upload certificate**. Renew it in both places before
   expiry.
6. Select the account for IMAP or Microsoft Graph contacts/calendar/settings endpoints and set
   **Act as mailbox** for the target mailbox. Use **Bulk create** for multiple mailboxes.

### Use it in a migration

- Use the account for IMAP mail endpoints after the Exchange Online service principal has mailbox
  access.
- Use Graph for contacts, calendars, or account settings. For contacts and calendars,
  **Act as mailbox** must be the mailbox's UPN or object ID.
- Microsoft app-only account settings require the settings permissions and admin consent. Shared
  mailbox account settings require the app-only account.

### Limits

- Graph application permissions granted in Entra reach every mailbox in the tenant. To limit
  contacts/calendar access to selected mailboxes, do not grant the broad Contacts or Calendars
  application permissions in Entra. Instead, assign the equivalent `Application Contacts.Read`,
  `Application Calendars.Read`, `Application Contacts.ReadWrite`, or
  `Application Calendars.ReadWrite` roles through Exchange RBAC for Applications with a management
  scope. Entra grants are unscoped and override an RBAC scope.
- Microsoft Graph contacts and calendars are one-way migrations. IMAP mail two-way support is
  limited to an eligible IMAP source paired with an IMAP or JMAP destination and a recurring
  interval.
- Client secrets expire and must be replaced when rotated. Keep certificate private keys and
  downloaded credentials private.

## Exchange Web Services (EWS)

1. Confirm that EWS is enabled on the on-premises Exchange server or Stalwart Exchange mode.
2. In Email Sync, add an **Exchange Web Services** account. Enter the full service URL, including
   `/EWS/Exchange.asmx`, and choose NTLM (default) or Basic authentication.
3. For impersonation, assign the Exchange **ApplicationImpersonation** role:

   ```powershell
   New-ManagementRoleAssignment -Name EmailSyncImpersonation -Role ApplicationImpersonation -User <admin>
   ```

   Choose **EWS impersonation** and enter the target in **Act as mailbox**.
4. Alternatively, grant the admin Full Access and choose **EWS delegate**:

   ```powershell
   Add-MailboxPermission -Identity <mailbox> -User <admin> -AccessRights FullAccess
   ```

### Use it in a migration

- Choose **Exchange Web Services** as a mail, contacts, calendars, or account-settings source or
  destination.
- Use **Act as mailbox** with EWS impersonation or delegate access when the admin account targets
  another mailbox.
- For Stalwart, enable its Exchange singleton with
  `stalwart-cli update Exchange --field enable=true`. Basic authentication works with the
  `user%admin` Stalwart login mode. Without admin access, use the mailbox address as the username,
  or enter it in the mailbox address field when the username is not an email address.

### Limits

- EWS migrations are one-way. Microsoft is retiring EWS in Exchange Online; use Microsoft 365 /
  Outlook endpoints for Exchange Online.
- Autodiscover is not used. Server support for EWS mail properties can vary. Mail copies the
  original MIME; destinations request preservation of Seen, Flagged, Answered, Draft, and delivery
  time. Later draft changes, keywords, and categories are not synchronized. EWS mail sources do not
  currently read categories or Answered state.
- EWS enumerates mail, contact, and calendar folders on each run. Distribution lists are skipped.
  Contact fields and phone labels not represented by vCard are preserved in notes; the read-only
  complete-name title field and honorific prefix are not written.
- EWS source options can skip contact photos and event file attachments; inline attachments are not
  copied. Present contact photos up to 4 MiB and event file attachments up to 150 MiB can be copied.
  Destination collection paths preserve EWS folder hierarchy. EWS destinations copy supported
  recurrence, reminders, categories, sensitivity, availability, and location. Attendees and
  organizer details stay in the event description; EWS does not send invitations. URI attachments
  remain as URLs in the event description.
- Stalwart does not retain the EWS `EmailSyncUid` or `EmailSyncPending` named properties. Contact
  matching then uses the pipeline fingerprint and calendars use their native UID. Crash recovery
  for multi-step recurring-event and attachment writes relies on `EmailSyncPending`, so it requires
  an Exchange server that retains named properties. Photo and event-attachment uploads have not
  been verified against Stalwart.
- EWS-specific fields without a Graph, vCard, or iCalendar equivalent are not copied. NTLM has not
  been tested against a real Exchange server. The HTTP adapter is shared process-wide; insecure TLS
  applies only to configured origins.

## Stalwart

1. Create a Stalwart mailbox account and, if using admin access, grant the administrator the
   `impersonate` permission.
2. For mail, enable IMAP or JMAP in Stalwart and note the corresponding host or base URL. For
   contacts/calendars, enable CardDAV/CalDAV or use JMAP with the server's vCard/iCalendar parse
   capabilities.
3. For account settings, configure ManageSieve or JMAP Sieve support. If OAuth authentication is
   delegated to an external identity provider, configure Stalwart to trust that issuer.
4. In Email Sync, create a generic account with the needed host and/or Server URL. Use password,
   static token where supported, or OAuth. For a trusted test server only, **Allow self-signed TLS
   certificates** disables certificate verification.
5. Use **Stalwart impersonation** with the admin's own credentials and the target mailbox in
   **Act as mailbox**. Its login form is `mailbox%admin`.

### Use it in a migration

- Use IMAP or JMAP for mail, CardDAV for contacts, CalDAV for calendars, and ManageSieve or JMAP for
  account settings.
- Stalwart impersonation can be used on IMAP, JMAP, CardDAV, CalDAV, ManageSieve, and EWS
  endpoints. The administrator's account needs the `impersonate` permission.
- DAV/JMAP endpoints can reuse credentials from the mail endpoint on the same side when their own
  username/password is blank.
- For JMAP, CardDAV, or CalDAV destination credentials, use the endpoint field labeled
  **Access token (optional)**.
- Google-to-Stalwart migrations can use Google OAuth, a permitted Google app password, or Takeout as
  the source and Stalwart as the JMAP, CardDAV, or CalDAV destination. Select folders and
  collections, run a dry run, and review the results first.
- To use EWS mode, follow the EWS instructions above and enable the Exchange singleton.

### Limits

- JMAP contacts and calendars require the server's corresponding parse capabilities.
- The one-request JMAP blob upload plus Email/import back-reference experiment failed under load
  on Stalwart 1.2.0. Email Sync continues to use two requests for JMAP uploads.
- Stalwart's generated Sieve `managed` script can contain its vacation response, mail rules, and
  blocked/safe sender lists. When a JMAP source advertises VacationResponse support, Email Sync
  skips the generated `managed` vacation script and copies the vacation response separately; rules
  and lists in that generated script are not migrated by that skip.
- Stalwart photo and event-attachment uploads have not been verified.
- For external OAuth, the issuer URL belongs to the identity provider, not the Stalwart mailbox
  server. Configure trusted issuer scopes on Stalwart and enter the identity-provider issuer URL
  under **Advanced OAuth settings**.

## Dovecot and Cyrus administrator modes

1. Configure the IMAP server for one of these administrator login modes and grant the admin account
   the server-side permissions required to act as other users.
2. In Email Sync, save the administrator's own IMAP host, port, security, username, and password.
3. Choose **Master user** or **SASL authorization identity** under **Admin access**. For a master
   user, set **Master user separator** to the server's `master_user_separator` value; it defaults
   to `*`.

### Use it in a migration

- Select the saved account for the IMAP endpoint and enter the target in **Act as mailbox**.
- For master-user login, Email Sync combines the target and admin login using the configured
  separator (`mailbox*admin` by default).
- SASL authorization identity logs in as the administrator and requests the target mailbox as the
  authorization identity. It requires the IMAP server to advertise `AUTH=PLAIN`.
- The saved admin account can be selected in bulk migrations; each row supplies the mailbox to act
  as.

### Limits

- Master-user and SASL authorization-identity modes apply to IMAP and ManageSieve endpoints.
- SASL authorization identity depends on server configuration; Dovecot or Cyrus must permit the
  authorization identity for that user.
- Google and Microsoft OAuth accounts do not support these server-admin login modes.

## iCloud

Not tested against a real account.

Create an app-specific password at [account.apple.com](https://account.apple.com/). Use the **iCloud**
entry in the **IMAP**, **CardDAV**, or **CalDAV** provider picker. For IMAP, the username may be the
address name rather than the full email address.

iCloud will not let Email Sync create address books or calendars. Contacts can use the single
existing destination address book; calendars must already exist on the destination.

## Yahoo

Not tested against a real account.

Create an app password, then choose the **Yahoo** entry in the **IMAP** or **CardDAV** picker. For
calendar migrations, choose **Yahoo / AOL** in the **CalDAV** picker. Yahoo contacts sync is
unreliable, so a `.vcf` export is preferred when practical.

## AOL

Not tested against a real account.

Create an app password and choose **AOL** in the **IMAP** picker. AOL uses Yahoo's CalDAV service;
choose **Yahoo / AOL** in the **CalDAV** picker. For contacts, prefer a `.vcf` export because Yahoo
CardDAV sync is unreliable.

## Fastmail

Not tested against a real account.

For JMAP mail, create an API token under **Settings → Privacy & Security → Manage API tokens**, then
choose **Fastmail** in the **JMAP** picker and enter the token in **Access token**. For IMAP, use an
app password and choose **Fastmail** in the **IMAP** picker. Contacts and calendars use CardDAV and
CalDAV with an app password; choose **Fastmail** in the corresponding picker.

Fastmail Basic plans do not include IMAP or DAV access.

## Zoho

Not tested against a real account.

The IMAP picker has personal and custom-domain entries for each Zoho data centre:
`imap.zoho.com` / `imappro.zoho.com`, `imap.zoho.eu` / `imappro.zoho.eu`, `imap.zoho.in` /
`imappro.zoho.in`, and `imap.zoho.com.au` / `imappro.zoho.com.au`. Turn on IMAP in Zoho Mail
settings, and use the server Zoho shows if it differs. With two-factor authentication, use an app
password.

For contacts, choose the CardDAV entry matching the data centre:
`https://contacts.zoho.com/`, `https://contacts.zoho.eu/`, `https://contacts.zoho.in/`, or
`https://contacts.zoho.com.au/`. For calendars, the CalDAV picker lists
`https://calendar.zoho.com/`, `https://calendar.zoho.eu/`, `https://calendar.zoho.in/`, and
`https://calendar.zoho.com.au/`.

## GMX

Not tested against a real account.

Enable IMAP in GMX settings. Choose **GMX (.net, .de, .at, .ch)** for IMAP addresses in those
domains, or **GMX (.com, .co.uk, .fr, .es)** for those domains. The corresponding CardDAV and CalDAV
picker entries are **GMX (.net)** and **GMX (.com)**. Contact groups are not supported.

## WEB.DE

Not tested against a real account.

Enable IMAP in WEB.DE settings. Choose **WEB.DE** in the IMAP, CardDAV, or CalDAV picker. Contact
groups are not supported.

## Proton Mail Bridge

Not tested against a real account.

Proton Mail Bridge requires a paid plan. Run Bridge and choose **Proton Mail Bridge** in the IMAP
picker; it fills in `127.0.0.1:1143`, STARTTLS, and the self-signed-certificate option. Use the Bridge
password, not the Proton account password. Enable **Proton Mail Bridge source: skip All Mail and
Starred, and copy Folders/X and Labels/X as X** for one-way mail migration.

In Docker, run Email Sync with `network_mode: host`, or run Bridge in a container on the same network
and point the preset host at that container. Contacts and calendars are available only through
`.vcf` and `.ics` exports.

## Nextcloud

Not tested against a real account.

Use the IMAP, CardDAV, or CalDAV server URLs and credentials shown by the Nextcloud installation.
Choose the corresponding generic connection type; no provider preset is needed.

## mailbox.org

Not tested against a real account.

Use the IMAP, CardDAV, or CalDAV server settings and credentials shown in the mailbox.org account.
Choose the corresponding generic connection type; no provider preset is needed.

## Posteo

Not tested against a real account.

Use the IMAP, CardDAV, or CalDAV server settings shown by Posteo and choose the corresponding generic
connection type. No provider preset is needed.

## Dovecot

Not tested against a real account.

Use the server's IMAP, CardDAV, or CalDAV connection details with the generic endpoint types; no
provider preset is needed. For master-user or SASL authorization-identity setup, see
[Dovecot and Cyrus administrator modes](#dovecot-and-cyrus-administrator-modes).

## Cyrus

Not tested against a real account.

Use the server's IMAP, CardDAV, or CalDAV connection details with the generic endpoint types; no
provider preset is needed. For SASL authorization-identity setup, see
[Dovecot and Cyrus administrator modes](#dovecot-and-cyrus-administrator-modes).

## Google Takeout

1. Export the data in Google Takeout. For mail, use the Mbox format. For contacts/calendar imports,
   provide `.vcf` or `.ics` files, directly or in a ZIP archive.
2. For a browser upload, choose **Google Takeout (mbox)** or the Takeout file source and select the
   files. The upload limit defaults to `2048` MiB per file.
3. For large exports, place files in the project `import` directory and select them from the Import
   folder list. The Compose file mounts it read-only at `/import`.
4. Check that the container user UID `10001` can read the files and traverse every parent directory.
   On a POSIX host, for example:

   ```sh
   mkdir -p import
   chmod -R a+rX import
   ```

5. Save the migration, run a dry run to read and index the source files, then reload the folder or
   collection picker if needed.

### Use it in a migration

- Mbox mail is a one-way source to an IMAP or JMAP destination. Supported archive forms are `.mbox`,
  `.zip`, `.tgz`, and `.tar.gz`.
- `.vcf` and `.ics` files are contacts and calendar sources respectively. ZIP entries with those
  extensions are also supported.
- Takeout folders and Gmail labels can be selected and mapped in the migration form. Spam and Trash
  are excluded unless their options are enabled.

### Limits

- Each `.vcf` or `.ics` file (including a ZIP entry) can be up to 200 MB; expanded data per
  migration can total up to 500 MB; and a ZIP can contain up to 10,000 importable `.vcf`/`.ics`
  entries.
- Mboxrd `>From` unescaping is not applied. Chat exports are skipped.
- Pause and cancel take effect after unpacking and indexing finish.
- The label picker needs an initial file read, such as a dry run. New exports can add mail and
  labels/flags but do not remove labels or clear read/starred state changed since an earlier export.
- The original mbox files mounted under `/import` are read in place; extracted archive files and
  indexes use the persistent data directory.

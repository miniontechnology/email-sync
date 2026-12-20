# Email Sync

Email Sync is a self-hosted service for migrating mail, contacts, calendars, and supported account
settings. It runs as one Docker container; migration jobs run in the server background and do not
depend on an open browser. Jobs can be paused, resumed, and retried. Sign in to the web UI with
`EMAIL_SYNC_PASSWORD`; if it is unset, the application creates a random password in
`/data/admin-password` on first start. The UI uses CSRF protection. Do not expose it directly to
the public internet; use a trusted private network or a TLS-protected reverse proxy.

## Support matrix

Each cell names the supported direction. Two-way support applies only to the eligible endpoint pairs
listed in the cell and requires a recurring interval for mail.

| Service | Mail | Contacts | Calendars | Account settings |
|---|---|---|---|---|
| Generic IMAP, JMAP, CardDAV, CalDAV, and ManageSieve servers | IMAP source/destination; JMAP destination. One-way by default. Two-way: IMAP or Gmail source → IMAP or JMAP destination. | CardDAV source/destination; JMAP destination. One-way by default. Two-way only CardDAV ↔ CardDAV. | CalDAV source/destination; JMAP destination. One-way by default. Two-way only CalDAV ↔ CalDAV. | ManageSieve and JMAP source/destination; one-way. |
| Google OAuth | Gmail IMAP source; no Gmail mail destination. One-way. | CardDAV source/destination; two-way only CardDAV ↔ CardDAV. | CalDAV source/destination; two-way only CalDAV ↔ CalDAV. | Gmail API source/destination; one-way. |
| Google Workspace domain-wide delegation | Gmail IMAP source; no Gmail mail destination. One-way. | CardDAV source/destination; two-way only CardDAV ↔ CardDAV. | CalDAV source/destination; two-way only CalDAV ↔ CalDAV. | Gmail API source/destination; one-way. |
| Microsoft 365 / Outlook (delegated OAuth or app-only; personal accounts via delegated OAuth) | IMAP source/destination; one-way by default. Two-way only with an IMAP source and an IMAP or JMAP destination. | Microsoft Graph source/destination; one-way. | Microsoft Graph source/destination; one-way. | Microsoft Graph source/destination; one-way. |
| Exchange Web Services (EWS) | EWS source/destination; one-way. | EWS source/destination; one-way. | EWS source/destination; one-way. | EWS source/destination; one-way. |
| iCloud | IMAP source/destination. | CardDAV source/destination; one-way contacts fallback uses the single existing address book. | CalDAV source/destination; calendars must exist. | Not supported. |
| Yahoo / AOL | IMAP source/destination. | Yahoo CardDAV is unreliable; prefer a `.vcf` export. | CalDAV source/destination; AOL uses Yahoo's CalDAV service. | Not supported. |
| Fastmail | IMAP source/destination or JMAP; app password or API token as appropriate. | CardDAV source/destination; app password. | CalDAV source/destination; app password. | Not supported. |
| Zoho | IMAP source/destination. | CardDAV source/destination. | CalDAV source/destination. | Not supported. |
| GMX / WEB.DE | IMAP source/destination. | CardDAV source/destination; contact groups unsupported. | CalDAV source/destination. | Not supported. |
| Proton Mail Bridge | IMAP source/destination; Bridge layout option is one-way only. | `.vcf` export source. | `.ics` export source. | Not supported. |
| Nextcloud, mailbox.org, Posteo, Dovecot, Cyrus | Generic IMAP endpoints. | Generic CardDAV endpoints. | Generic CalDAV endpoints. | Depends on the server protocols configured. |
| Google Takeout files | Mbox source; IMAP or JMAP destination; one-way. | vCard file source; one-way. | iCalendar file source; one-way. | Not supported. |

Google CardDAV and CalDAV have not been tested. See [Provider setup](docs/PROVIDERS.md) for details.

Google Workspace domain-wide delegation and Microsoft app-only access are administrative access modes.
Two-way mail is limited to IMAP or Gmail sources with IMAP or JMAP destinations; two-way contacts
and calendars require matching CardDAV or CalDAV endpoint types on both sides. EWS, Graph, files,
mbox, and account settings are one-way. Google Workspace CardDAV/CalDAV domain-wide delegation and
Microsoft app-only access have not been verified against a real tenant.

## Quick start with Docker Compose

1. Install Docker Compose and create a project directory.
2. Download `docker-compose.yml` from this repository and create an `import` directory beside it.
3. Create a private `.env` file with stable values:

   ```dotenv
   EMAIL_SYNC_SECRET_KEY=replace-with-a-long-random-value
   EMAIL_SYNC_PASSWORD=replace-with-a-long-login-password
   ```

   Generate a random encryption key with `openssl rand -hex 32` or a password manager.
   Keep `.env` private and make a backup of the secret key. If the password is omitted, a random
   one is written to `/data/admin-password`.
4. Start the service:

   ```sh
   docker compose up -d
   docker compose logs -f
   ```

5. Open `http://localhost:8080` and sign in. For remote access, put the service behind HTTPS; see
   [Installation and operations](docs/INSTALL.md).

## Documentation

- [Installation and operations](docs/INSTALL.md)
- [User guide](docs/USER_GUIDE.md)
- [Provider setup](docs/PROVIDERS.md)
- [Account settings migration](docs/ACCOUNT_SETTINGS.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Development](docs/DEVELOPMENT.md)
- [Deferred work](ROADMAP.md)

## Security

The data volume contains the database, uploaded files, and—unless `EMAIL_SYNC_SECRET_KEY` is
configured—the generated key used to encrypt saved credentials. Back up the whole volume and keep
the same secret key when restoring or moving hosts. Restrict access to the UI, use HTTPS on
untrusted networks, and protect `.env`, OAuth credentials, app secrets, and service-account keys.

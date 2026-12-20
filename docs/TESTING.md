# Testing

## Test suites

Install the development dependencies with `uv sync --extra dev`.

```bash
# Unit and default tests; integration and live tests are excluded by default.
uv run pytest

# Integration tests against the local services in tests/integration/README.md.
uv run pytest -m integration

# Dedicated-account provider tests; tests skip when their credentials are absent.
uv run pytest -m live
```

The `live` marker is excluded by the default pytest configuration. Live tests use
the dedicated Gmail or Proton Bridge account with Stalwart as a local source or
destination where the case requires it. Generic local IMAP seeding defaults to
GreenMail at `127.0.0.1:3143`.

## Live-provider safety and configuration

Use only the dedicated test accounts `emailsync93@gmail.com` and
`emailsync93@proton.me`. Live seeding writes the deterministic dummy corpus to
the configured account. The messages carry `X-EmailSync-Live: corpus-v1`;
`--reset` deletes only messages bearing that marker and removes candidate
corpus folders only when they are empty. Do not point the generic `imap` seeder
at a personal mailbox. Its default endpoint is the local GreenMail service.

Copy `tests/live/.env.live.example` to `tests/live/.env.live`, or set the same
variables in the process environment. Process environment values take
precedence; `.env.live` is ignored by Git. Never commit account credentials.

| Variable | Purpose |
| --- | --- |
| `EMAILSYNC_LIVE_GMAIL_USER` | Dedicated Gmail account address |
| `EMAILSYNC_LIVE_GMAIL_CLIENT_ID` | Google OAuth desktop client ID |
| `EMAILSYNC_LIVE_GMAIL_CLIENT_SECRET` | Google OAuth desktop client secret |
| `EMAILSYNC_LIVE_GMAIL_REFRESH_TOKEN` | Refresh token used by the saved-account token provider |
| `EMAILSYNC_LIVE_GMAIL_APP_PASSWORD` | Optional fallback when OAuth is not configured |
| `EMAILSYNC_LIVE_PROTON_USER` | Proton Bridge login name |
| `EMAILSYNC_LIVE_PROTON_BRIDGE_PASSWORD` | Bridge password, not the Proton account password |
| `EMAILSYNC_LIVE_PROTON_BRIDGE_HOST` | Bridge host; defaults to `127.0.0.1` |
| `EMAILSYNC_LIVE_PROTON_BRIDGE_PORT` | Bridge IMAP port; defaults to `1143` |

The Gmail OAuth test expects a refresh token obtained through the application's
Google OAuth flow; Gmail IMAP uses XOAUTH2. The optional app password is used
only when OAuth credentials are not ready. Proton Bridge uses STARTTLS. An
unverified Bridge certificate is accepted only for a loopback host.

The seeder supports Gmail, Proton Bridge, and generic IMAP:

```bash
uv run python -m tests.live.seed gmail --dry-run
uv run python -m tests.live.seed gmail
uv run python -m tests.live.seed gmail --reset
uv run python -m tests.live.seed proton
uv run python -m tests.live.seed imap
uv run python -m tests.live.seed imap --reset
```

Seeding is idempotent by Message-ID. `--dry-run` performs no network access.
`--reset` removes the marked corpus without reseeding it.

## Test-case catalogue

Every catalogue case starts as **Not run**. Update the result only after
performing the documented case against the corresponding provider/account.

### Gmail source → Stalwart

| ID | Case | Steps | Expected | Automated (test name or "manual") | Last result |
| --- | --- | --- | --- | --- | --- |
| GM-00 | Google OAuth sign-in (Desktop client, loopback callback) completes and the saved account passes Test connection | Complete Google OAuth sign-in, save the account, then test the connection. | The saved account connects using its OAuth token provider. | `test_gmail_oauth_token_provider_connects_like_a_saved_google_account` (IMAP token-provider portion; browser sign-in is manual) | Not run |
| GM-01 | The Gmail preset with an app password passes Test connection; a wrong password gives the sign-in error, not a crash. | Test the dedicated account with valid and invalid credentials. | Valid credentials connect; the invalid password produces an authentication error. | `test_gmail_app_password_or_oauth_connects_and_bad_password_is_auth_error` | Not run |
| GM-02 | Load folders lists the corpus labels; system folders get their roles. | Seed the corpus, then load Gmail folders. | Corpus labels are listed and Gmail system folders have their expected roles. | `test_gmail_load_folders_lists_corpus_labels_and_system_roles` | Not run |
| GM-03 | A dry run counts every corpus message and writes nothing. | Seed Gmail and run a dry migration to Stalwart. | All 25 Message-IDs are counted across their expected placements; no destination messages or folders are created. | `test_gmail_dry_run_counts_corpus_without_destination_writes` | Not run |
| GM-04 | A one-way copy puts each message in every folder matching its labels; the RFC822 SHA-256 matches; flags are kept. | Seed Gmail and migrate to Stalwart IMAP and JMAP destinations. | Every expected placement exists with identical RFC822 bytes and flags. | `test_gmail_copy_preserves_folders_raw_bytes_and_flags` | Not run |
| GM-05 | A rerun copies 0 and creates no duplicates. | Run the same migration twice. | The second run copies no messages and each Message-ID has one destination instance per folder. | `test_gmail_rerun_copies_nothing_and_creates_no_duplicates` | Not run |
| GM-06 | After adding 1 message, changing 1 flag and adding 1 label at the source, a rerun copies only the new message and updates the flag and label. | Change the seeded account, then rerun the migration. | One new message is copied and the existing message's flag and label are reflected at the destination. | `test_gmail_incremental_copy_updates_one_new_message_flag_and_label` | Not run |
| GM-07 | The `since` filter limits the copy to newer messages. | Run a migration with a fixed `since` date. | Only corpus messages on or after the date are counted and copied. | `test_gmail_since_filter_limits_copy_to_newer_messages` | Not run |
| GM-08 | The 5 MB message arrives intact. | Migrate the corpus and compare the large message. | The message is at least 5 MiB and its RFC822 SHA-256 matches. | `test_gmail_large_message_arrives_intact` | Not run |
| GM-09 | Unicode folder names and subjects arrive intact. | Migrate the corpus and inspect the Unicode message. | The Unicode folder and decoded subject/body survive the copy. | `test_gmail_unicode_folder_and_subject_arrive_intact` | Not run |

### Gmail destination

| ID | Case | Steps | Expected | Automated (test name or "manual") | Last result |
| --- | --- | --- | --- | --- | --- |
| GD-01 | Stalwart → Gmail copies the corpus and creates labels; a rerun is idempotent. | Seed a unique Stalwart source namespace and migrate it to Gmail twice. | Corpus messages and labels are present; the second run copies 0. | `test_stalwart_to_gmail_creates_labels_and_reruns_idempotently` | Not run |

### Gmail two-way

| ID | Case | Steps | Expected | Automated (test name or "manual") | Last result |
| --- | --- | --- | --- | --- | --- |
| G2-01 | A new message at the destination is copied back; a deletion follows the Trash/review safety rules. | Run a two-way migration, add a destination message, then delete a seeded destination message. | The new message returns to Gmail; deletion is held for the configured review safety path. | `test_gmail_two_way_copies_new_destination_message_and_reviews_deletion` | Not run |

### Proton Bridge source

| ID | Case | Steps | Expected | Automated (test name or "manual") | Last result |
| --- | --- | --- | --- | --- | --- |
| PB-01 | The preset (`127.0.0.1:1143`, STARTTLS, self-signed) passes Test connection. | Start Bridge and test the dedicated account using its local Bridge credentials. | The Bridge connection succeeds without disabling certificate verification for non-loopback hosts. | `test_proton_bridge_starttls_preset_connects` | Not run |
| PB-02 | With the layout option on, All Mail and Starred are skipped, `Folders/X` → `X`, `Labels/X` → `X`, and the counts match the corpus. | Seed Bridge and migrate with the layout option enabled. | All 26 expected placements are present with 25 unique corpus Message-IDs. | `test_proton_layout_skips_virtual_folders_flattens_labels_and_matches_counts` | Not run |
| PB-03 | With the option off, record the duplicate behaviour. | Migrate the corpus with the layout option disabled and inspect folder/label copies. | The existing folder and label placement behavior is recorded. | `test_proton_layout_off_records_folder_and_label_duplicates` | Not run |
| PB-04 | A rerun is idempotent. | Run the same Proton layout migration twice. | The second run copies 0 messages. | `test_proton_layout_rerun_is_idempotent` | Not run |
| PB-05 | Two-way plus the layout option is rejected. | Enable two-way mode and the Proton Bridge layout option. | Configuration validation rejects the combination. | `tests/unit/test_core.py::test_proton_bridge_layout_is_rejected_for_two_way` | Not run |

### Proton Bridge destination

| ID | Case | Steps | Expected | Automated (test name or "manual") | Last result |
| --- | --- | --- | --- | --- | --- |
| PD-01 | Stalwart → Proton through Bridge, then a rerun. | Seed a unique Stalwart source namespace and migrate to Bridge twice. | The corpus is delivered to the Bridge destination; the second run is idempotent. | `test_stalwart_to_proton_bridge_reruns_without_duplicates` | Not run |

### Proton exports

| ID | Case | Steps | Expected | Automated (test name or "manual") | Last result |
| --- | --- | --- | --- | --- | --- |
| PE-01 | Proton contacts `.vcf` → Stalwart CardDAV. | Export the dedicated account contacts and import them to a disposable Stalwart CardDAV address book. | Contact vCards are preserved and can be read back. | manual | Not run |
| PE-02 | Proton calendar `.ics` → Stalwart CalDAV. | Export the dedicated account calendar and import it to a disposable Stalwart CalDAV calendar. | Events and recurrence data are preserved and can be read back. | manual | Not run |

### Blocked by provider setup

| ID | Case | Steps | Expected | Automated (test name or "manual") | Last result |
| --- | --- | --- | --- | --- | --- |
| GS-01 | Gmail filters/vacation/signatures. | Configure a Google OAuth client with the required settings scopes. | Settings can be read or migrated using the authorized account. | manual — requires a Google OAuth client | Not run |
| GC-01 | Google CardDAV/CalDAV. | Configure Google OAuth and verify the supported contacts/calendar endpoint. | Contacts and calendar data can be read or migrated. | manual — requires Google OAuth | Not run |

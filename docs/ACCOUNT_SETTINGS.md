# Account settings migration

Account settings jobs move mail rules, vacation replies, and signatures between supported providers.
They are one-way jobs; the UI can show settings-only migrations without a mail, contacts, or
calendar task.

## Endpoint support

| Endpoint | Filters and rules | Vacation reply | Signatures |
|---|---|---|---|
| Gmail API | Source/destination for Gmail filters; translates supported Gmail/Sieve/Outlook rules. | Source/destination for Gmail automatic replies. | Source/destination for Gmail send-as signatures. |
| Microsoft Graph settings | Source/destination for supported Outlook rules. | Source/destination for supported automatic replies. | Not supported by the Microsoft Graph settings API used here. |
| Exchange EWS settings | Source/destination for supported Outlook rules. | Source/destination for supported automatic replies. | Not supported by the EWS API used here. |
| ManageSieve | Source/destination for Sieve scripts; translates supported scripts to/from Gmail and Outlook rules. | Source/destination for Sieve vacation scripts. | Not supported. |
| JMAP settings | Source/destination for Sieve scripts when the server advertises Sieve support; JMAP vacation response and identities where supported. | Source/destination for JMAP VacationResponse or Sieve. | Source/destination for existing JMAP identities only. |

Email Sync copies a feature only when the source and destination endpoints support it. Unsupported
criteria or actions are skipped as a whole rule and reported in job activity.

## Settings options

The migration form offers:

- **Filters and rules** — Gmail filters, Outlook/Exchange inbox rules, or Sieve scripts.
- **Vacation reply** — automatic replies supported by the source/destination pair.
- **Signatures** — Gmail or JMAP signatures where both endpoints support the required operations.

These options are enabled by default. **Archive target** and **Import Gmail Important as a folder**
also affect some rule translations. `archive_target` is used for Gmail filters and Outlook/EWS rules
translated to Sieve and for Sieve rules translated to Gmail or Outlook when an archive action is
present. The Important option applies only when a translated Gmail rule marks mail Important.

## Gmail filter translation

Gmail-to-Gmail filters are copied directly. When translating formats, Email Sync supports Gmail
criteria including sender, recipient (including Cc), Cc-only, subject, list, body phrases,
attachment and size tests, quoted phrases, negation, and OR groups. Supported action mappings
include folder/label actions, archive, mark read, star, trash, and Important where the destination
format can represent them.

Forwarding is never copied. Unsupported Gmail criteria or actions are skipped as a whole filter.
Gmail vacations restricted to contacts or a domain are skipped for non-Gmail destinations because
copying them would send replies to a broader audience.

Gmail settings require OAuth access to `gmail.settings.basic`. Standard Google OAuth can read
settings, but writing settings may require signing in again to grant the scope. Microsoft delegated
settings require `MailboxSettings.ReadWrite` and `Mail.ReadWrite`; sign in again to grant them when
the account has not yet consented. Google Workspace service accounts require both
`gmail.settings.basic` and `gmail.labels` in the domain-wide delegation authorization.

Gmail filters are immutable. When a filter owned by this job changes, Email Sync creates its
replacement before deleting the old copy. It replaces a prior copy only while that destination
copy still matches the content recorded by the job. Destination edits or changes that make it
unsafe to replace are left alone.

## Sieve and JMAP scripts

Sieve scripts can be copied between ManageSieve and JMAP. Only active Sieve scripts are translated
into Gmail filters or Outlook rules; inactive scripts are not translated. Supported tests include
header/address contains and exact-address tests, `list-id`, body contains, size, `allof`, `anyof`,
and `not`. Unsupported tests/actions cause the rule to be skipped.

For translated Sieve rules, flags are applied in a first pass and folder actions in a second pass so
matching Gmail filters retain their additive behavior. If the Sieve server advertises `variables`,
Email Sync records label and Important copies and uses final archive logic to file into an
already-filed mailbox when possible, avoiding a duplicate copy; a Trash action suppresses the
archive `fileinto`. Without `variables`, an archived rule with labels uses its first label as the
primary `fileinto` and copies remaining labels. Archive-only rules are skipped when that server
cannot safely express the behavior. Generated archive logic is not translated back because Sieve
`set` actions are unsupported.

Inactive scripts are copied before the active script. A copied source script is activated only when
the destination has no active script or its active script is already a copy owned by this job. If
another script is active, Email Sync leaves the copy inactive and preserves the destination's
active script. If a destination script name is used by different content that this job does not
own, the copied script uses a ` (migrated)` suffix. A script previously copied by the job is updated
only while its content still matches the recorded copy.

Stalwart exposes its generated vacation script as `managed`. When a JMAP source advertises
VacationResponse support, Email Sync skips that generated script and copies the vacation response
separately. The generated script can also contain mail rules and blocked/safe sender lists; those
are not migrated by this skip.

On a destination with one active Sieve script, a generated filter script and a vacation reply
cannot both be active. Email Sync does not let a vacation displace an active filter and skips the
vacation with a warning.

## Microsoft Graph and EWS rules

Microsoft Graph translates the supported subset of Outlook rules: sender, recipient, subject and
body text, body-or-subject text, attachments, size ranges, folder move/copy, archive, delete,
mark-read, and stop actions. One supported exception predicate is translated as a negated test;
rules with unsupported predicates, multiple exceptions, or unsupported actions are skipped as a
whole. Forwarding is never copied.

Graph-to-Graph migrations copy rules directly, preserving Graph predicates, exceptions, categories,
and enabled state while skipping read-only and forwarding rules. Outlook size ranges are in KB and
their minimum and maximum bounds are inclusive; supported bounds are converted to bytes for
cross-format rules. Stop processing is preserved natively for Graph destinations. For Gmail and
Sieve destinations, later translated rules are constrained so earlier stop matches are excluded;
an unconditional stop makes later rules unreachable.

EWS uses the same Outlook rule translation. Graph/EWS direct copies preserve predicates and actions
both services can store. Exchange-only conditions (`fromConnectedAccounts`, `itemClasses`,
`messageClassifications`, and `withinDateRange`) are retained when copying to EWS but skipped when
the destination is Microsoft 365. Rule writes preserve Outlook client-side send rules; if Exchange
reports that these rules block a write, remove or convert them in Outlook before retrying.
Graph-only conditions `isApprovalRequest`, `isPermissionControlled`, `isReadReceipt`, `isSigned`,
and `isVoicemail` are not treated as Exchange-only conditions.

Outlook Graph size bounds use inclusive kilobytes; EWS minimum and maximum size values also use
kilobytes, so direct EWS/Graph copies preserve their values without conversion.

## Vacation replies

Graph automatic replies preserve internal and external HTML messages and the audience on
Graph-to-Graph migrations. Other sources map their reply body and schedule to Graph. Contact-only
restrictions cannot be represented safely in Graph and are skipped when translating to it.

EWS automatic replies map to the same Graph-shaped setting, including scheduled dates and internal
and external messages. EWS impersonation or delegate access must permit managing the target
mailbox's inbox rules and automatic replies.

When a JMAP source advertises VacationResponse support, Email Sync reads and writes the JMAP
vacation response separately from the generated Stalwart `managed` script.

## Signatures

Gmail send-as signatures and JMAP identity signatures can be migrated when the destination has a
matching writable identity. A signature is written only to an existing JMAP identity; unmatched
identities are skipped rather than created. ManageSieve cannot store signatures, and the supported
Microsoft Graph and EWS APIs do not expose a signatures operation, so those destinations skip them.

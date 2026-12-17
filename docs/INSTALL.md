# Installation and operations

Email Sync runs as one web service. The Docker image listens on port `8080`, stores persistent
application data under `/data`, and reads optional import files from `/import`.

## Synology Container Manager

On an x86 Synology NAS, use Container Manager with these steps:

1. Create a project directory on a persistent shared folder. Put `docker-compose.yml` there and
   create an `import` subdirectory for large Takeout exports.
2. Create a private `.env` file next to the Compose file. Set a stable `EMAIL_SYNC_SECRET_KEY` and
   a strong `EMAIL_SYNC_PASSWORD`. Do not put `.env` in a shared or public directory.
3. In Container Manager, create a project from the directory and start it.
4. Open `http://<synology-address>:8080` on a trusted network and sign in.

If `EMAIL_SYNC_PASSWORD` is not set, the first start creates a random password in
`/data/admin-password` inside the data volume. Retrieve it through a secure administrative path.
When the password is first generated, the startup warning logs the file path, not the password.
The service is plain HTTP by default; use a TLS reverse proxy for access over untrusted networks.

The Compose file publishes port 8080, persists `email-sync-data` at `/data`, and mounts `./import`
read-only at `/import`. Files in that directory and all parent directories must be readable and
traversable by the container's UID `10001`.

## Generic Docker Compose

Create a directory containing the Compose file, an `import` directory, and a private `.env` file:

```dotenv
EMAIL_SYNC_SECRET_KEY=replace-with-a-long-random-value
EMAIL_SYNC_PASSWORD=replace-with-a-long-login-password
```

Generate a random encryption key with `openssl rand -hex 32` or a password manager. Keep the key
private and stable; a changed key makes existing encrypted credentials unreadable.

Then start and inspect the service:

```sh
mkdir -p import
docker compose up -d
docker compose logs -f
```

The default Compose service is available at `http://localhost:8080`. Compose mounts a named
`email-sync-data` volume at `/data` and the local `import` directory read-only at `/import`.
The Compose image is `ghcr.io/miniontechnology/email-sync:latest`.
`EMAIL_SYNC_MICROSOFT_CLIENT_ID` may be set in `.env` to prefill the client ID for new
Microsoft 365 / Outlook delegated accounts.

## Generic Docker run

Create the data volume and import directory, then run the image:

```sh
mkdir -p import
docker volume create email-sync-data
docker run -d \
  --name email-sync \
  --restart unless-stopped \
  -p 8080:8080 \
  --mount source=email-sync-data,target=/data \
  --mount type=bind,source="$PWD/import",target=/import,readonly \
  --env-file .env \
  ghcr.io/miniontechnology/email-sync:latest
```

Create `.env` with the same private values as in the Compose instructions. The container runs as
UID `10001`; ensure mounted import files are readable by that user. To view logs:

```sh
docker logs -f email-sync
```

The web upload limit defaults to 2048 MiB per file. Use mounted files for large Takeout exports.
If you change the host import directory, update both the Compose bind-mount target and
`EMAIL_SYNC_IMPORT_DIR` to the matching container path.

## Install from source

Python 3.11 or newer is required. From the repository root, install the development dependencies
with uv and run the ASGI application:

```sh
uv sync --extra dev
EMAIL_SYNC_DATA_DIR=./data EMAIL_SYNC_PASSWORD=replace-this \
  uv run uvicorn emailsync.web.app:app --host 127.0.0.1 --port 8080
```

For a runtime-only pip install:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install .
EMAIL_SYNC_DATA_DIR=./data EMAIL_SYNC_PASSWORD=replace-this \
  uvicorn emailsync.web.app:app --host 127.0.0.1 --port 8080
```

The service binds only to the host and port given to Uvicorn. Use a separate persistent data
directory and a private password for each instance.

## Configuration

Environment variables use the `EMAIL_SYNC_` prefix. Unset values use the defaults below.

| Variable | Default | Purpose |
|---|---|---|
| `EMAIL_SYNC_AUTO_RESUME` | `true` | Resume eligible jobs after the service starts. |
| `EMAIL_SYNC_BASE_URL` | Unset | Base URL used in notification links. |
| `EMAIL_SYNC_DATA_DIR` | `/data` | Persistent database, key, uploaded files, and generated password file. |
| `EMAIL_SYNC_IMPORT_DIR` | `/import` | Directory scanned for mounted Takeout mail files. |
| `EMAIL_SYNC_LOG_LEVEL` | `INFO` | Application log level. |
| `EMAIL_SYNC_MAX_CONCURRENT_JOBS` | `4` | Maximum number of jobs run at once. |
| `EMAIL_SYNC_MAX_UPLOAD_MB` | `2048` | Maximum size of one web upload, in MiB. |
| `EMAIL_SYNC_MICROSOFT_CLIENT_ID` | Unset | Optional default client ID for Microsoft 365 / Outlook delegated accounts. |
| `EMAIL_SYNC_OAUTH_REDIRECT_URI` | `http://127.0.0.1:8080/oauth/callback` | OAuth callback URI used by the web application. |
| `EMAIL_SYNC_PASSWORD` | Unset; generated on first start | Web UI password. Without this variable, the generated password is saved as `/data/admin-password`. Changing it signs out existing sessions. |
| `EMAIL_SYNC_SECRET_KEY` | Unset; generated key saved as `/data/secret.key` | Key used to encrypt saved credentials. Keep it stable for the lifetime of saved credentials. |
| `EMAIL_SYNC_SMTP_FROM` | Unset | Default sender address for email notifications. |
| `EMAIL_SYNC_SMTP_HOST` | Unset | SMTP server. Setting this environment variable enables email notifications. |
| `EMAIL_SYNC_SMTP_PASSWORD` | Unset | SMTP password. |
| `EMAIL_SYNC_SMTP_PORT` | `587` | SMTP port. |
| `EMAIL_SYNC_SMTP_SECURITY` | `starttls` | SMTP security mode: `starttls`, `ssl`, or `none`. |
| `EMAIL_SYNC_SMTP_TO` | Unset | Comma-separated email recipients. |
| `EMAIL_SYNC_SMTP_USERNAME` | Unset | SMTP username. |
| `EMAIL_SYNC_WEBHOOK_FORMAT` | `json` | Webhook payload format: `json`, `ntfy`, `discord`, `slack`, or `homeassistant`. |
| `EMAIL_SYNC_WEBHOOK_HEADER_NAME` | Unset | Optional webhook request header name. |
| `EMAIL_SYNC_WEBHOOK_HEADER_VALUE` | Unset | Optional webhook request header value. |
| `EMAIL_SYNC_WEBHOOK_URL` | Unset | Webhook endpoint. Setting this environment variable enables webhook notifications. |

Notification values supplied through the environment override saved UI settings and appear as
environment-managed fields. `EMAIL_SYNC_SMTP_PASSWORD` locks related SMTP connection fields;
`EMAIL_SYNC_WEBHOOK_HEADER_VALUE` locks the webhook URL so the header value cannot be separated from
the endpoint that uses it. See [Notifications](USER_GUIDE.md#notifications).

The 22 variables above are the complete environment configuration set documented here. Notification
settings can also be edited in the web UI when their fields are not environment-managed.

## Reverse proxies and OAuth

Terminate HTTPS at the reverse proxy and preserve the original `Host` header. Use the public
application URL for `EMAIL_SYNC_BASE_URL` if notifications should link to that address.

OAuth uses the configured `EMAIL_SYNC_OAUTH_REDIRECT_URI`, which defaults to
`http://127.0.0.1:8080/oauth/callback`. The callback route must be reachable by the browser completing
sign-in, and the URI must match the OAuth provider's registered redirect URI. If a proxy exposes a
different public hostname, port, or scheme, set the variable to that exact callback URL and register
it with the provider where required. Do not assume that changing the proxy URL changes the OAuth
callback automatically.

## Upgrades

Back up `/data` before upgrading. For the Compose image:

```sh
docker compose pull
docker compose up -d
docker compose logs -f
```

If building from the checked-out source instead of pulling the image, use
`docker compose up -d --build`.

## Backup, restore, and moving hosts

Stop the service before making a filesystem-level copy so the database and uploaded files are
captured together. Back up the entire `/data` volume or directory, not just the database. It
contains `email-sync.db`, the generated `secret.key` when no configured secret key is used,
`admin-password` when the password is generated, uploaded files under `uploads/`, and persistent
migration data.

With Compose, stop the service and use the container's mounted volume for a tar backup:

```sh
docker compose stop email-sync
docker run --rm --volumes-from email-sync -v "$PWD:/backup" alpine \
  tar -czf /backup/email-sync-data.tar.gz -C /data .
docker compose start email-sync
```

To restore, stop the service, extract the archive into the same mounted `/data` volume, and start
the service again:

```sh
docker compose stop email-sync
docker run --rm --volumes-from email-sync -v "$PWD:/backup" alpine \
  tar -xzf /backup/email-sync-data.tar.gz -C /data
docker compose start email-sync
```

When moving hosts, restore the data volume and use the same `EMAIL_SYNC_SECRET_KEY` if one was
configured. If the key was generated, restore `/data/secret.key` unchanged. Replacing or losing the
key makes encrypted account credentials unreadable. Keep the same password configuration or
retrieve the generated password from the restored `admin-password` file. Update the import bind
mount separately if its host path changes.

## Health and logs

- Container health check: `GET /healthz`, which returns `{"ok": true}`.
- Compose logs: `docker compose logs -f`.
- Docker run logs: `docker logs -f email-sync`.

The health route is intended for service checks, not as a substitute for restricting access to the
web application.

## Security

The web UI is password-protected and uses CSRF protection, but the default service transport is
HTTP. Restrict access to a trusted network or use HTTPS through a reverse proxy. Do not expose the
service directly to the public internet.

Keep `/data`, `.env`, and mounted import files private. Back up the encryption key and the data
volume together. OAuth client secrets, Microsoft app credentials and certificates, Google service
account JSON keys, webhook URLs, and SMTP credentials are sensitive; grant only the provider
permissions required for the migrations you run.

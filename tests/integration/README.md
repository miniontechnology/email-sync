# Integration services

The integration compose project uses local-only host ports:

| Service | Host port | Test account |
| --- | ---: | --- |
| Stalwart JMAP / DAV | `18080` | `alice@example.org` / `Vx7-quartz-Falcon-river`; `bob@example.org` / `V7q!M3p9X2rL8sK4` |
| Stalwart IMAP | `10143` | `alice@example.org` / `Vx7-quartz-Falcon-river` |
| Stalwart IMAPS | `10993` | `alice@example.org` / `Vx7-quartz-Falcon-river` |
| Stalwart ManageSieve | `14190` | `alice@example.org` / `Vx7-quartz-Falcon-river`; `bob@example.org` / `V7q!M3p9X2rL8sK4` |
| Stalwart SMTP | `10025` | Local delivery to Bob for filter integration tests |
| Stalwart authenticated submission | `10465` | `alice@example.org` / `Vx7-quartz-Falcon-river` |
| Stalwart HTTPS | `18443` | admin recovery account `admin` / `adminpass` |
| GreenMail IMAP | `3143` | `alice` / `sourcepass` |
| Radicale CardDAV / CalDAV | `15232` | `alice` / `radicalepass` |

These are throwaway credentials for the isolated integration stack only. The stack binds its
ports to loopback. `setup.sh` starts the compose services, waits for their ports, and provisions
the Stalwart domain and test accounts using the Stalwart CLI image.

The Gmail-filter and Microsoft Graph-rule delivery integration tests install active scripts for
Bob, send messages to Bob through authenticated loopback SMTP submission as Alice, and check
mailbox placement and flags over IMAPS. The Microsoft test injects a fake Graph source and verifies
that stop, move, copy, copy-and-move, delete, and mark-read rules translate into the expected
delivery results. Unauthenticated local SMTP is published too, but Stalwart routes some
unauthenticated test messages through its spam filter, so the tests use authenticated submission
for deterministic mailbox placement. They create temporary label/rule folders and remove their
messages, folders, and scripts afterward.

```sh
docker compose -f tests/integration/docker-compose.yml up -d
tests/integration/setup.sh
.venv/bin/pytest -q -m integration
docker compose -f tests/integration/docker-compose.yml down
```

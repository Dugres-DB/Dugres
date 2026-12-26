# Local operations deployment

The optional Compose overlay connects PostgreSQL and real Velox execution,
PgBouncer, the PostgreSQL metrics exporter, Flight SQL and Prometheus using
one DUGRES image. The database supervisor also manages encrypted pgBackRest
backups when this overlay is selected. The pooler, exporter and Flight gateway
use verified database TLS. Prometheus uses authenticated TLS to scrape the
exporter and protects its query interface with separate TLS and credentials.
Host ports bind to the local loopback interface.

This wiring is under native verification. A complete source-built Docker image,
container networking, registry publication, and a 20-second pull-and-start time
have not been verified. `dugres/db:development` is a local build tag. There is
no published image implied by these commands.

## Prepare and start

Use Python 3, OpenSSL, Docker, and Docker Compose on a POSIX host. WSL can run
the preparation command in a Linux filesystem with enforced Unix permissions.
Native Windows ACL preparation is not implemented by this helper.

```sh
python3 tools/configure-operations.py
docker compose -f docker-compose.yml -f deploy/operations.compose.yml build db
docker compose -f docker-compose.yml -f deploy/operations.compose.yml up -d --no-build --pull never
docker compose -f docker-compose.yml -f deploy/operations.compose.yml ps
```

The overlay must be combined with the repository-root Compose file, in that
order. It is not a standalone Compose file. Both files resolve secret paths
relative to the repository root. The base file continues to support a database
without the operations overlay.

The preparer generates separate random application, monitoring, metrics HTTP,
Prometheus interface and backup passwords; a raw 32-byte segment encryption key; a local signing CA;
and independently keyed certificates for `db`, `pooler`, `exporter`, and
`flight` and `prometheus`. Each service certificate covers its Compose hostname, `localhost`,
and `127.0.0.1`. Server certificates expire after one year. The local CA is
intended for this deployment; configure an organization-issued certificate
through the same mounted-secret paths when appropriate.

Existing credential bytes are preserved and validated. Re-running preparation
does not rotate passwords or replace keys or certificates. Invalid, expired,
mismatched, symlinked, or unexpectedly owned files cause preparation to fail.
Certificate renewal and password or encryption-key rotation require explicit
administration; deleting encryption keys can make stored data or backups
unreadable.

## Credential access

The host `secrets/` directory must be owned by the current user with mode 0700.
Mounted credential files use mode 0444 inside that private directory. Local
Compose secrets use bind mounts and retain host ownership, so a host-owned
0600 file would be unreadable to the image's database user. The private parent
prevents other host users from traversing these files. Preparation adjusts the
expected mounted files' modes without replacing their contents. Keep the
directory outside shared or synchronized folders with weaker access controls.

The CA signing key stays mode 0600 on the host and is never mounted into any
service. PostgreSQL copies its TLS key and segment key to private, owned runtime
files. All services run as the image's database user.

| Service | Mounted credentials | Host endpoint |
| --- | --- | --- |
| Database | Initial application password, monitor password, database TLS pair, public CA, segment key, backup password | `localhost:5432` |
| Pooler | Application password, pooler TLS pair, public CA | `localhost:6432` |
| Metrics exporter | Monitor password, metrics HTTP password, exporter TLS pair, public CA | `https://localhost:9187/metrics` |
| Flight SQL | Flight TLS pair and public CA | `grpc+tls://localhost:8815` |
| Prometheus | Scrape and interface passwords, Prometheus TLS pair, public CA | `https://localhost:9090` |

Flight clients supply their own PostgreSQL role credentials. The gateway does
not receive a shared application password. The exporter uses the dedicated
`dugres_monitor` role and receives no application or backup password. Metrics
requests require HTTP Basic authentication as `metrics`, over TLS. Verify the
certificate using `secrets/operations-ca.crt`.

For a SQL client that prompts for the application password:

```sh
psql "host=localhost port=6432 dbname=dugres user=dugres sslmode=verify-full sslrootcert=secrets/operations-ca.crt" --password
```

Do not disable certificate verification when connecting to these listeners.
The CA is public verification material; the password and private key files
remain credentials.

## Persistence and configuration

The database uses the existing `pgdata` and `column-archive` named volumes.
The overlay adds `backup-repository` at `/var/lib/dugres/backuprepo`. Retain
the data volumes, encrypted repository, column archive, and their required
backup and segment keys in the recovery plan. A repository on the same Docker
host does not provide off-host disaster recovery. Consult the
[managed backup documentation](managed-backup.md) for scheduling, failure
status, and restore acceptance evidence.

The original application password is used only during first initialization;
changing its file does not reset an existing database role. The monitor
password is applied during configured restarts. Fresh initialization installs
the bundled runtime extensions. Compatible existing data without the runtime
extension marker receives idempotent initialization; the supervisor validates
that marker and preserves existing application credentials.

Use `.env` to set `DUGRES_IMAGE`, `DUGRES_PORT`, `DUGRES_POOLER_PORT`,
`DUGRES_EXPORTER_PORT`, `DUGRES_FLIGHT_PORT`, and `DUGRES_PROMETHEUS_PORT`. The image name must refer to
the same locally built DUGRES image for every service. The overlay runs Flight
as its own service and disables the database supervisor's optional embedded
Flight process, avoiding duplicate listeners.

Prometheus uses its own persistent TSDB volume, 12-hour retention and a 1 GB
retention setting. These retention settings are not a hard filesystem quota.
It receives no database, backup or segment-encryption password. The generated
availability rule fires when the exporter or database becomes unavailable.
Source compilation, real scrape/alert recovery, both upstream interfaces and
the authenticated launcher pass native acceptance; image execution remains
unverified.

## Verification boundaries

`python3 test/operations_deployment_integration.py` runs the preparation
acceptance checks using actual OpenSSL keys and certificates,
hostname and CA verification, preserved credential hashes across repeated
runs, file permissions, and rejection of a mismatched certificate or CA key
reused as a service key. It verifies that an incorrect TLS hostname fails.
Compose configuration is parsed with the installed Docker Compose plugin. These
checks establish configuration validity; they do not establish that the
complete container image has built or that its deployed services work.

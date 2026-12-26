# Database supervisor

`tools/supervise.py` initializes PostgreSQL and runs PostgreSQL alongside the
real `vexd` query engine as the database operating-system user. The database
process is authoritative: its exit ends the supervisor. A failed engine is
restarted with bounded exponential backoff; an engine failure does not restart
PostgreSQL. `DUGRES_FLIGHT_ENABLED=1` additionally supervises the bundled Flight
SQL gateway. Shutdown sends termination signals and uses a bounded kill
fallback. Close client sessions before stopping the supervisor so PostgreSQL's
smart shutdown can finish normally.

The supervisor starts the engine eagerly. It does not implement first-query
startup, distribute queries across hosts, or establish a high-availability
cluster. The process memory budget is not a container RSS limit; deployment
resource limits remain separate.

## Initialization and credentials

Use an empty `PGDATA` for a new database. The supervisor runs `initdb` with
UTF-8, local peer authentication and TCP SCRAM authentication, creates the
`dugres` application role and database, then installs `dugres`,
`pg_stat_statements`, `pgaudit`, `vector`, `hypopg`, `pg_cron` and `pg_partman`.
The last extension uses the `partman` schema. The supplied configuration
preloads DUGRES, statement statistics, auditing, cron and the partition
maintenance worker. Cron executes jobs through PostgreSQL background workers.
Initialization markers are published only after setup succeeds and the private
bootstrap PostgreSQL process shuts down cleanly. Existing PostgreSQL 18 data
with the compatible DUGRES storage marker receives missing runtime extensions
when `.dugres-runtime-extensions` is absent. This migration runs even without
TLS, monitoring or backup settings, uses `CREATE EXTENSION IF NOT EXISTS`,
and restores application access to the cron schema. It preserves the existing
application password and stored data and does not change installed extension
versions. A successful migration durably writes the exact marker text
`DUGRES runtime extensions initialized` followed by a newline. Subsequent boots
retain the marker and installed extension objects. Unexpected marker contents,
including an empty file, fail initialization instead of being overwritten.

`DUGRES_PASSWORD_FILE` supplies the initial application password. It must be
one line containing at least 16 characters; example passwords are rejected.
Store it in a mounted secret readable only by the service user. The supervisor
does not replace this application password when restarting initialized data.
Change application credentials explicitly through an authorized database
administration workflow.

When `DUGRES_MONITOR_PASSWORD_FILE` is set, bootstrap creates or updates
`dugres_monitor` with `pg_monitor` membership and database connection permission.
It does not grant application table access. This role has no superuser, role
creation, database creation, replication or row-security-bypass privileges.
Bootstrap explicitly enables inheritance on that membership, including an
existing PostgreSQL 18 membership that previously disabled inheritance.
On every configured startup, the current file supplies its password, allowing
rotation by replacing the secret and restarting. If an existing role has any
of those privileged flags, direct membership in another role, or authority to
delegate its `pg_monitor` membership, bootstrap
fails before changing its password or removing existing grants. The guard also
rejects object ownership, direct object ACLs, policy dependencies and initial
ACL dependencies recorded for the role across the cluster. Its only allowed
object ACL is non-grantable `CONNECT` on the `dugres` database; database
`CREATE`, `TEMPORARY` and grant options are rejected. Inspect and resolve any
mismatch explicitly. Rights inherited through `PUBLIC` still follow the
database's normal access policy.

Bootstrap credential SQL suppresses audit and utility-statistics recording
for its private administrative session. Password values are supplied through
psql environment support and SQL quoting, without password command arguments.
Normal application write and DDL auditing remains enabled by the template.

## PostgreSQL TLS

Set both `DUGRES_TLS_CERT_FILE` and `DUGRES_TLS_KEY_FILE` to enable PostgreSQL
TLS. `DUGRES_TLS_CA_FILE` optionally configures the server's CA file. Mount a
certificate whose subject alternative names cover the hostnames clients use,
and configure clients to verify the certificate and hostname against the
issuing CA. The CA setting does not itself require client certificates.

The supervisor copies the mounted certificate and key into a private runtime
`tls` directory beside the engine socket. The directory has mode 0700 and
atomically published files have mode 0600; mounted secret permissions are not
changed. The managed HBA rules reject plaintext IPv4 and IPv6 TCP connections
when TLS is configured. Local administrative peer connections continue to
use the private Unix socket. Protect the data and socket directories with
the same operating-system identity that runs the database.

`DUGRES_SEGMENT_KEY_FILE` similarly supplies a mounted 32-byte binary key for
column-segment encryption. The supervisor publishes it as an owned mode-0600
runtime copy in a mode-0700 `keys` directory without changing the mount. Keep
the original key with the retained data and backups; replacing it does not
re-encrypt existing segments.

## Settings

| Setting | Default or purpose |
| --- | --- |
| `PGDATA` | `/var/lib/postgresql/data`; persistent PostgreSQL 18 data directory |
| `PGPORT` | `5432`; PostgreSQL listener port |
| `DUGRES_ADMIN_USER` | `postgres`; must match the peer-authenticated local administration role |
| `DUGRES_CONFIG_FILE` | `/opt/dugres/etc/postgresql.conf.template`; absolute configuration path |
| `DUGRES_ENGINE_BIN` | `/opt/dugres/bin/vexd`; actual query-engine executable |
| `DUGRES_SOCKET` | `/var/run/dugres/vexd.sock`; engine socket and directory for PostgreSQL sockets |
| `DUGRES_MEMORY_LIMIT` | `268435456` bytes; query-engine budget, between 8 MiB and 1 TiB |
| `DUGRES_ARCHIVE_DIR` | `/var/lib/dugres/archive`; database archive directory |
| `DUGRES_SPILL_DIR`, `DUGRES_SPILL_LIMIT` | Optional private engine spill directory and byte limit; see [spill configuration](spill.md) |
| `DUGRES_SEGMENT_KEY_FILE` | Optional encryption key file for stored column segments |
| `DUGRES_FLIGHT_ENABLED` | `0`; set to `1` to supervise the Flight gateway |
| `DUGRES_FLIGHT_BIN` | `/opt/dugres/bin/dugres-flight`; Flight gateway executable |

`dugres-ctl health` checks PostgreSQL and verifies an actual bridge aggregate
against the Velox backend. A listening database alone is insufficient.
`dugres-ctl status` reports bridge state. These administrative tools use the
private socket and `DUGRES_ADMIN_USER`; application clients authenticate using
their own roles.

## Native acceptance evidence

`test/supervisor_integration.py` launches the actual supervisor with a private,
temporary PostgreSQL data directory and the verified real Velox daemon. It
requires a non-root user, a built PostgreSQL installation with the seven
extensions, OpenSSL, and Python with pg8000. Supply the actual paths with
`--pg-prefix` and `--engine-bin`; select an unused local port with `--port`.
The fixture uses generated secrets and certificate files and removes its
disposable data only after PostgreSQL is confirmed stopped. It retains
redacted logs and a machine-readable result in `reports/components/`.

The test checks real TLS/SCRAM authentication and rejection, readonly mounted
key handling, private binary segment-key copying and actual encrypted column
payloads, audited column DDL, unsupported type-change rejection, ordinary
SQL through Velox, the monitor's restricted privileges, loaded extensions,
an actual scheduled cron write, owned engine process failure and recovery,
restart persistence, monitor-secret rotation, and refusal to change a
monitoring role with an unexpected role membership, membership admin option, direct table grant,
table ownership, or database creation privilege. Each rejected setup retains
its password verifier and existing rights. The report records hashes of the
engine, supervisor and configuration used. Consult its current status before
claiming these checks passed.

The fixture also simulates compatible existing data without the runtime
extension marker, removes two runtime extensions, and restarts without optional
bootstrap settings or a password file. It verifies reinstallation, preserved
data and credentials, a third idempotent boot, and refusal to replace invalid
marker contents.

This fixture exercises native orchestration. It does not verify a complete
Docker image build, image pull time, container networking, registry publication,
Flight startup, backup restoration or deployment high availability. Companion
pooler, metrics and backup launchers have their own [configuration and native
acceptance tests](service-launchers.md).

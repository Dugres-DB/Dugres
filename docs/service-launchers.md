# Companion service configuration

`dugres-service pooler`, `dugres-service exporter`, and
`dugres-service backup <pgBackRest arguments>` render private configuration
and replace the launcher process with the actual companion program. Run them
as the database user. The `pgbackrest` service name aliases `backup`, which
allows a PostgreSQL archive command to contain pgBackRest's required literal
command name.

The launcher reads credentials from mounted files, creates state directories
with mode 0700, and writes generated configuration with mode 0600 using atomic
replacement. Existing state must already have the correct owner and mode.
Secret/configuration files must be regular files without group or other write
permission; final symlinks are rejected. Password files need at least 16
characters. Restrict their read permissions to the service user as well.
Set `DUGRES_SERVICE_STATE_DIR` to a writable absolute private directory for
each service; defaults are `/var/run/dugres/<service>`.

| Setting | Default or use |
| --- | --- |
| `DUGRES_BACKEND_HOST`, `PGPORT`, `PGDATABASE` | `127.0.0.1`, `5432`, `dugres` |
| `DUGRES_BACKEND_SSLMODE` | `disable` on loopback or Unix sockets; otherwise `verify-full` is required |
| `DUGRES_BACKEND_TLS_CA_FILE` | Required CA file for `verify-full`; `PGSSLROOTCERT` is a fallback |
| `DUGRES_TLS_CERT_FILE`, `DUGRES_TLS_KEY_FILE` | Mounted matching certificate/key pair for service listeners |
| `DUGRES_POOLER_TLS_CERT_FILE`, `DUGRES_POOLER_TLS_KEY_FILE` | Optional pooler-specific override |
| `DUGRES_EXPORTER_TLS_CERT_FILE`, `DUGRES_EXPORTER_TLS_KEY_FILE` | Optional exporter-specific override |

The pooler uses `PGUSER` (default `dugres`) and `DUGRES_PASSWORD_FILE`.
`DUGRES_POOLER_LISTEN_HOST` and `DUGRES_POOLER_LISTEN_PORT` default to
`127.0.0.1:6432`. A non-loopback listener requires TLS. The generated pooler
uses SCRAM authentication, transaction pooling, and named prepared statement
caching. Its private authentication file contains the application's password
so PgBouncer can authenticate to PostgreSQL; it must remain private.

The exporter uses `DUGRES_MONITOR_USER` (default `dugres_monitor`) and
`DUGRES_MONITOR_PASSWORD_FILE`. The database role must already exist and have
the required `pg_monitor` permissions. Monitor passwords cannot begin or end
with whitespace because the upstream exporter trims password-file contents.
It supports hostname/IP backends,
including scoped IPv6; Unix socket backends are rejected explicitly.
`DUGRES_EXPORTER_LISTEN_HOST` and `DUGRES_EXPORTER_LISTEN_PORT` default to
`127.0.0.1:9187`. A non-loopback listener requires both TLS and HTTP basic
authentication. Configure `DUGRES_EXPORTER_WEB_USERNAME` (default `metrics`)
and either `DUGRES_EXPORTER_WEB_PASSWORD_FILE` or
`DUGRES_EXPORTER_WEB_PASSWORD_HASH_FILE` containing a bcrypt hash. Plain HTTP
passwords require Python/libcrypt bcrypt support and are limited to 72 UTF-8
bytes. The hash-file path also works where that support is unavailable.
Database credentials are passed through private files, not command arguments.

Backup requires an explicit `DUGRES_BACKUP_CONFIG_FILE`. Supply repository,
encryption, database/socket, retention, lock, and spool settings in that mounted
pgBackRest configuration. The launcher copies it into private state and
removes inherited `PGBACKREST_*` overrides before execution. Optional
`DUGRES_BACKUP_PGPASSFILE` is copied to a private PostgreSQL password file.
Backup configuration and credentials cannot be overridden through the
launcher's command arguments. Backups, archive commands, restoration, and
scheduling still require explicit deployment configuration.

`test/service_launchers_integration.py` starts the real three programs and a
disposable PostgreSQL server. It checks SCRAM acceptance/rejection, verified
TLS, transaction rollback, named prepared statements, authenticated metrics
from real committed rows, encrypted backup/WAL archiving, private file modes,
and several invalid configurations. The retained report states that these
are native integration tests; a complete Docker deployment remains unverified.


`dugres-service prometheus` runs the source-built monitoring server. Configure
`DUGRES_PROMETHEUS_SCRAPE_HOST`, `DUGRES_PROMETHEUS_SCRAPE_PORT`,
`DUGRES_PROMETHEUS_SCRAPE_CA_FILE` and
`DUGRES_PROMETHEUS_SCRAPE_PASSWORD_FILE` for its verified TLS exporter target.
Its web interface uses `DUGRES_PROMETHEUS_TLS_CERT_FILE`,
`DUGRES_PROMETHEUS_TLS_KEY_FILE` and
`DUGRES_PROMETHEUS_WEB_PASSWORD_FILE` (or the corresponding bcrypt hash file).
The default web username is `metrics`. Non-loopback listeners require both
TLS and HTTP authentication. The data directory defaults to
`/var/lib/dugres/prometheus` and must be owned by the service user with mode
0700. Private configuration, actual scraping, retention flags, authentication,
and generated alert firing/resolution pass native launcher acceptance.

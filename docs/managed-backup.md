# Managed encrypted backups

Managed backups connect the actual database supervisor to the source-built
pgBackRest program. Enable them with `DUGRES_BACKUP_ENABLED=1` and mount a
`DUGRES_BACKUP_PASSWORD_FILE` containing a private, randomly generated secret
of at least 16 characters. The default database-only deployment does not turn
backups on implicitly.

The supervisor writes a private pgBackRest configuration, enables PostgreSQL
WAL archiving, and creates the `dugres` repository stanza while its private
bootstrap server is running. After the main database becomes ready it starts
one backup scheduler. A new repository receives a full physical backup;
subsequent decisions use differential backups until a new full is due.
PostgreSQL archives subsequent WAL through the same configured repository.
The scheduler consults the repository's last actual backup completion when it
starts. A restart preserves the remaining interval instead of creating an
immediate redundant differential. An empty repository is backed up immediately.
The supervisor stops the scheduler before shutting down PostgreSQL, and
restarts an exited scheduler with bounded backoff.

## Configuration

| Variable | Default or purpose |
| --- | --- |
| `DUGRES_BACKUP_ENABLED` | `0`; set exactly `1` to configure and schedule backups |
| `DUGRES_BACKUP_PASSWORD_FILE` | Required mounted repository-encryption secret when enabled |
| `DUGRES_BACKUP_REPO_DIR` | `/var/lib/dugres/backuprepo`; persistent encrypted repository |
| `DUGRES_BACKUP_STATE_DIR` | `backup-manager` beside the DUGRES engine socket; private runtime configuration, locks and status |
| `DUGRES_BACKUP_BIN` | `/opt/dugres/bin/pgbackrest`; actual executable must have basename `pgbackrest` |
| `DUGRES_BACKUP_INTERVAL` | `86400` seconds between successful backup decisions |
| `DUGRES_BACKUP_FULL_INTERVAL` | `604800` seconds before selecting another full backup |
| `DUGRES_BACKUP_RETRY_INTERVAL` | `60` seconds before retry after failure |
| `DUGRES_BACKUP_TIMEOUT` | `7200` seconds maximum per pgBackRest operation |

Intervals accept integers from 60 through 31536000 seconds. Two full backups
are retained using pgBackRest's retention policy. Configuration currently uses
one local repository, one process per pgBackRest operation and Zstandard
compression. It does not configure remote object storage, replication,
standby promotion, or a high-availability cluster.

The repository must be separate from `PGDATA` and runtime state. Backup
repository and state directories must be owned by the database user with mode
0700. Runtime configuration and status files are published atomically with
mode 0600 and file/directory synchronization. Mounted secret permissions are
not changed. Paths must be normalized absolute paths containing only ASCII
letters, digits, `/`, `_`, `.` and `-`; ambiguous INI/shell quoting is rejected.
Keep repository and column-archive volumes outside an ephemeral container
filesystem.

The secret file accepts a single UTF-8 line; embedded newline and NUL are
rejected. To represent arbitrary punctuation safely in pgBackRest's INI file,
DUGRES derives its configured `repo1-cipher-pass` as the lowercase hexadecimal
SHA-256 digest of the bytes:

```
UTF8("DUGRES pgBackRest repository key") || 0x00 || UTF8(secret)
```

Trailing CR/LF is removed from the mounted secret before this calculation.
This fixed derivation is part of the recovery contract. It encodes an existing
strong random secret and is not a password-hardening function. Repository
encryption uses pgBackRest's `aes-256-cbc` implementation. The derived value
is itself a credential: protect the runtime configuration as carefully as the
mounted secret. Retain the original secret in a separate recovery store.
Changing it does not rotate an existing repository's encryption key.

The archive wrapper and scheduler strip inherited `PGBACKREST_*` settings and
PostgreSQL password/service overrides before executing pgBackRest. Encryption
credentials appear in the private configuration, never command arguments.
The wrapper accepts only exact archive-push/archive-get positional file
arguments. Operational failures expose an exit status or exception category;
raw program output is not copied into general service logs.

## Operations and recovery

`status.json` in the managed state directory records the most recent backup
attempt. A successful record includes the actual pgBackRest label, type and
completion timestamp. A failed record describes that attempt; it does not
remove an earlier repository backup. The scheduler holds an operating-system
lock through backup selection, execution and status publication, preventing
concurrent managed backups for that state directory. A scheduler retry can
fail because of an unavailable database, full repository, invalid secret or
another scheduler; inspect PostgreSQL and repository state before changing
configuration.

For an enabled database, run one immediate backup decision with:

```sh
python3 /opt/dugres/bin/backup_manager.py once
```

This uses the same mounted secrets and database environment as the supervisor.
Do not run a second continuous scheduler alongside the supervised one.

Restore with the actual pgBackRest binary and the private generated
configuration, specifying a separate destination `pg1-path`. Stop the
source/destination database processes before changing their data directories.
The runtime configuration must be regenerated with the same repository secret
if it was lost. For recovery, retain **all** of the following independently:
the encrypted repository and archived WAL, the mounted repository secret, the
DUGRES column archive, and the original column-segment encryption key. The
local column archive is an external DUGRES recovery dependency; this manager
does not claim that pgBackRest copies or remotely replicates it. PostgreSQL's
ordinary WAL recovery and DUGRES's existing heap/TOAST anchors remain the
implemented recovery path; this is not a custom WAL resource manager.

## Integration API and verification

`tools/backup_manager.py` exports `configure(data, socket_dir, port, admin,
environment=None)`. It returns `None` when disabled, otherwise a
`BackupManager`. The supervisor applies `postgres_settings()` to its private
and main PostgreSQL processes, calls `initialize()` on the private running
server, and supervises the module's `run` command after the main server is
ready. `backup_once()` and `information()` use the real pgBackRest program.

`test/managed_backup_integration.py` uses disposable native PostgreSQL data,
real pgBackRest and the verified real Velox daemon. Its reports separately
cover direct manager recovery and supervisor wiring. The recovery phase takes
a full backup and differential backups, commits further changes, archives WAL,
restores, deletes local column payloads and forces recovery from the encrypted
column archive. It compares exact NULL-aware checksums for both heap and
column tables. It also checks private configuration, a read-only secret mount,
arbitrary secret punctuation, ignored inherited overrides, scheduler locking,
actual scheduler execution at its due interval and termination. The supervisor phase checks
private bootstrap, automatic encrypted backup, real Velox health, restart
persistence, preserved repository scheduling intervals and child-process
shutdown. Read each report's status and source
hashes before treating a phase as verified.

Supply `--pg-prefix`, `--backup-bin`, `--engine-bin`, `--work-root` and
`--report-dir` for a packaged image's actual installed paths. The engine must
pass its actual self-test and the supervisor's real Velox bridge health check.
`--engine-proof FILE` optionally requires an exact daemon SHA match with a
specific native build report; it is not assumed that an independently compiled
Docker daemon has the same bytes as a development-environment binary.

These native checks do not establish a completed Docker build, registry
publication, a recovery-time objective, fault tolerance for every crash
window, remote disaster recovery or production certification.

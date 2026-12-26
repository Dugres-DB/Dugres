# Native backup and recovery verification

`tools/build-backup.sh` builds the pinned pgBackRest and libxml2 sources in a
user-owned development prefix. Meson is verified against its locked SHA-256.
The build uses the actual PostgreSQL client library and OS compression and TLS
libraries. It disables optional SFTP and systemd integration; those deployment
paths are not verified by this build.

After installing the DUGRES PostgreSQL extension in that same PostgreSQL
prefix, run `python3 test/backup_integration.py`. The test uses disposable
clusters and a private temporary repository. It performs these real operations:

* Creates heap and column tables, including NULL and text values.
* Takes a pgBackRest full backup with AES-256-CBC repository encryption.
* Commits later inserts, updates, and deletes, then archives the PostgreSQL WAL.
* Restores into a different data directory and waits for WAL recovery to finish.
* Removes the restored primary column payloads and reads their encrypted
  AES-256-GCM archive copies using the retained private segment key.
* Compares exact row counts, sums, and ordered NULL-aware checksums for both
  tables, and verifies that recovery has completed.

The verified run recovered 1,489 rows per table with identical checksums. Logs
show actual column archive recovery. Evidence is written to
`reports/components/backup-build.json`, `backup-test.json`, and their logs.
Secrets and temporary clusters are removed after the test.

This test requires the external column archive and segment key to survive.
Operational deployments must retain both with the backup repository. It does
not establish remote repository replication, key rotation, scheduled weekly
restores, every recovery target, custom WAL resource-manager support, HA, or a
complete Docker deployment. Those remain separate acceptance requirements.

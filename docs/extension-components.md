# PostgreSQL extension components

`tools/build-extensions.sh` builds the acquired upstream pgAudit, pgvector,
HypoPG, pg_cron, pg_partman, and pgTAP sources against the configured source
built PostgreSQL installation. It verifies each checkout against the immutable
source lock before building. A missing or unexpected checkout is an error.
The `test` mode verifies the installed files against the recorded build hashes
and current source pins, so tests can resume after temporary build copies are
removed. It requires the original successful build manifest.

For the native workspace installation, run:

```sh
source /workspace/scratch/native-env.sh
tools/build-extensions.sh all
```

`build` installs the extensions, and `test` checks an existing recorded build.
`PG_CONFIG` selects the PostgreSQL installation. `DUGRES_EXTENSIONS_BUILD_ROOT`
selects scratch space; its default is `/dev/shm/dugres-extensions-build`.

The script uses separate source copies and a disposable PostgreSQL cluster.
The cluster preloads pgAudit and pg_cron, with pg_cron configured for the
`postgres` database. This development build installs the real extension files
into the selected PostgreSQL prefix; it does not publish a product release.

`test/sql/external_components.sql` runs fourteen pgTAP assertions against the
actual extensions. It checks pgAudit preload and DDL triggers, pgvector distance
and HNSW planning, HypoPG hypothetical index planning, pg_cron scheduling,
background execution and removal, and pg_partman partition creation and row
routing. pgTAP's
`finish(true)` makes a failed assertion terminate the test. The test also
rejects any plan count diagnostic returned by `finish`.

The SQL test commits a local fixture, schedules a job every second, and waits
up to fifteen seconds for the actual pg_cron background worker to insert a
marker row. It then removes the scheduled job and verifies removal. The cluster
uses `cron.use_background_workers=on`, so this local job needs no database
password. The build script records build and SQL evidence under
`reports/components` and removes the disposable server and its committed test
fixtures.
The script also requires real pgAudit DDL and write records in the server log,
including the write performed by the scheduled background job.

These checks establish that the native modules load and the exercised APIs
work with the selected PostgreSQL build. They do not establish production
deployment, failover, long running cron execution, or partition maintenance
under concurrent workloads.

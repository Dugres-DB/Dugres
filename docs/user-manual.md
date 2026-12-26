<!-- SPDX-License-Identifier: MIT -->
# DUGRES development manual

DUGRES combines transactional row tables, immutable column tables and actual
Velox execution through one PostgreSQL SQL endpoint. This manual describes the
implemented development build. [Feature coverage](features.md) defines the
supported boundary. A complete verified runtime image and public registry digest
are not established, so there is currently no verified `docker pull` command
or 20-second installation guarantee.

## Build and start

Use a Linux x86-64 Docker build host, Docker Compose, Python 3 and OpenSSL.
The current native Velox build uses AVX2/FMA and related CPU instructions; broad
CPU dispatch and non-x86 runtime acceptance remain open. Provision substantial
scratch space for PostgreSQL, Arrow, Velox, operational programs and scanners.
The small development runner has not established a complete-image minimum.

From the source checkout:

```sh
export DUGRES_IMAGE=dugres/db:development
python3 tools/configure-operations.py
tools/build.sh runtime
```

The preparer creates private local credentials and TLS material and validates
existing files without rotating them. Read [operations preparation](operations-deployment.md)
for ownership, permissions and mounted-secret behavior. The build includes real
component compilation, regression and license gates. Current licensing and
complete-image gates remain open; an audit failure is a failed build, not an
instruction to bypass policy or label a partial image complete.

Only after that build succeeds with the required evidence:

```sh
docker compose up -d --no-build --pull never
docker compose ps
docker compose exec db dugres-ctl health
```

The default SQL host binding is loopback port 5432. `DUGRES_PORT` changes it.
The supervisor creates the `dugres` application role/database; a normal external
client can use `psql -h 127.0.0.1 -U dugres -d dugres --password` and enter the
generated application password locally. The base deployment is loopback-only.
Use the [operations overlay](operations-deployment.md) for configured verified
TLS, pooling, monitoring, Flight and managed backups. Its instructions identify
the CA and separate service credentials.

## Row and column SQL

Normal PostgreSQL heap tables remain suitable for transactional access. Choose
column storage explicitly:

```sql
CREATE TABLE accounts(id bigint PRIMARY KEY, balance numeric(18,2));
CREATE TABLE events(id bigint PRIMARY KEY, category integer, amount bigint) USING colstore;
INSERT INTO events VALUES (1,10,500),(2,10,NULL),(3,20,-100);
EXPLAIN (ANALYZE,VERBOSE)
SELECT category,count(*),sum(amount) FROM events
WHERE amount>=0 GROUP BY category ORDER BY category;
SELECT dugres_status();
```

The status includes two backend-local row counters:
`column_cached_builtin_rows` and `column_context_rows`. They distinguish the
specialized cached integer/DATE materialization path from generic reads; repeated
scans count again. See [cached row reads](cached-row-reads.md) for eligibility and
the tested fallback boundary. They do not report cluster-wide cache hit rates.

Column tables retain PostgreSQL transactions, snapshots, tuple locks and normal
serial indexes. Logical values live in typed immutable payloads; heap tuples
hold the MVCC directory. INSERT, UPDATE, DELETE, COPY, tested MERGE actions,
stored programs and automatic ANALYZE have native acceptance. Changes still
create immutable payloads, and no compaction or garbage collector bounds
steady-state disk usage yet. Plan capacity accordingly.

Normal PostgreSQL SQL and aggregate compatibility is required independently of
engine translation. The [catalog-driven suite](sql-aggregate-compatibility.md)
compares every installed builtin aggregate signature and complex queries on heap
and colstore; unsupported translations keep PostgreSQL execution.

The automatic engine boundary currently covers approved integer predicates,
grouping, COUNT, SUM, MIN and MAX over a sequential scan, plus ungrouped integer
AVG with exact PostgreSQL numeric division. Approved quals remain
in the native scan before serialization and are rechecked by Velox. Inspect
`DUGRES Path` in EXPLAIN for engine execution or a native fallback. There is no
complete statistics-based offload cost model, and a small query is not promised
to run faster. NUMERIC storage support does not imply automatic NUMERIC SQL
aggregation in Velox. [Architecture](architecture.md) describes broader protocol
operators separately from automatic SQL translation.

## Configuration

| Setting | Default and boundary |
| --- | --- |
| DUGRES_MEMORY_LIMIT | 268435456 engine bytes in Compose, divided between two daemon workers; not a container RSS limit |
| DUGRES_LISTEN_BACKLOG | 64; accepts 1–4096, subject to the operating system queue cap |
| DUGRES_SPILL_DIR / DUGRES_SPILL_LIMIT | Private spill directory and 1 GiB default daemon byte budget; spill also needs the query setting |
| dugres.enabled | on, ordinary-role SET allowed; selects eligible automatic offload |
| dugres.timeout_ms | 10000, range 1–600000; includes jittered queue/connect waits and transfers |
| dugres.memory_limit_mb | 64, range 1–1024; protected superuser SET |
| dugres.allow_spill | off, ordinary-role SET allowed; actual daemon configuration still bounds availability |
| dugres.segment_cache_mb | 64, range 1–256; protected byte-bounded 256-slot decoded LRU |
| dugres.segment_compression_level | 3, range 1–19; protected Zstandard setting |
| dugres.segment_max_rows | 65536, range 1–65536; protected new-segment COPY row cap |
| dugres.segment_write_mb | 64, range 1–64; protected raw-body and stored-envelope budget |
| dugres.segment_decode_mb | 64, range 1–1024; protected decoded buffers/expanded RLE/metadata budget; changing it clears the cache |
| dugres.archive_dir | Empty means PGDATA/dugres_archive; the supervisor configures the persistent archive path |
| dugres.segment_key_file | Empty means unencrypted new payloads; otherwise a private owned raw 32-byte key |

The integrated format limits segments to 65,536 rows and 64 MiB
stored/uncompressed bodies. [Configured segment budgets](segment-limits.md)
can reduce writer limits and bound decoded buffers, including RLE expansion;
they do not limit complete process RSS. Input batches and logical row materialization have
their own costs. Each engine batch additionally has at most 32,768 qualified
rows, 131,072 values, 64 columns and a 4 MiB request budget. Eligible ungrouped
aggregates [stream multiple batches](streaming-aggregates.md) with one timeout
budget and the original snapshot; no successful partial result is emitted on
error. Grouped streaming remains missing and oversized grouped sources fall
back before output. Current streaming benchmarks remain slower than heap.
Broader operational settings are documented with their [service launchers](operations-image.md)
and [spill acceptance](spill.md).

## Persistence, recovery and upgrades

Keep both database and column-archive volumes. Retain segment encryption keys
and backup credentials privately with recovery material; a backup cannot recreate
a missing encryption key. Online segment-key rotation is not implemented.
Use [pgBackRest recovery](backup.md) and [managed backups](managed-backup.md)
according to their tested scope. Actual encrypted backup and later WAL replay
pass; selected PITR points, standby/HA and every crash window remain separate
unverified requirements.

No automated production upgrade path is validated. Before replacing a server,
take a recoverable backup with the associated archive and keys, restore it in
an isolated compatible installation, and verify representative logical results.
Check the exact committed source/binary checkpoint and the compatibility of any
schema or format changes. Do not open existing PGDATA with another PostgreSQL
major. PostgreSQL 18 minor-version matrix acceptance is still incomplete. Internal
schema/protocol identifiers do not assign a DUGRES product release number.

## Troubleshooting

Use `docker compose logs --tail 100 db` and EXPLAIN to distinguish startup,
connection admission, unsupported-plan fallback and execution errors. Keep
credentials and application data out of shared logs. A queue timeout can mean
the daemon workers and accept queue are saturated; raising backlog does not add
execution capacity. A permanent socket-path error needs the daemon and configured
path checked. A source-batch fallback is the current bounded SQL path, not a
successful streamed aggregate.

Missing/corrupt local payloads can be recovered from an archive or transactional
anchor; invalid permissions or keys remain errors. Do not delete recovery copies
to troubleshoot a live database. The destructive file-loss and DDL fault suites
are only for disposable caller-owned clusters. [Native evidence](full-regression.md),
[benchmarks](performance-baseline.md), [client limits](clients.md) and
[security reporting](../SECURITY.md) provide the corresponding diagnostic scope.

<!-- SPDX-License-Identifier: MIT -->
# WAL-backed pending writes

Single-row INSERT, UPDATE and speculative INSERT now default to a durable
pending representation. The public heap directory still owns MVCC, tuple
locks, TIDs, HOT roots and indexes. Its `DUGRDL01` locator identifies one
immutable logical row version in the private `dugres_internal.delta_rows`
heap/TOAST catalog. A pending encoded payload uses the existing type codecs,
checksums and optional AES-GCM, but creates no external segment file.

COPY keeps its direct multirow segment producer. Reads accept both directory
locator kinds, including projected aggregate scans, ordinary indexes, bitmap
and TID scans, sampling, statistics and old snapshots. UPDATE creates a new
pending logical version. DELETE already marks the native MVCC directory; it
does not rewrite an immutable segment. A separate mutable deletion bitmap is
not implemented.

## Bounded batch sealing

Successful writes trigger bounded maintenance by relation and encoded byte
cadence. A sealer locks eligible private rows with SKIP LOCKED, constructs a
real multirow segment, registers its ordinary WAL recovery anchor and changes
the private backing locations atomically. Public TIDs and index entries do not
move. The same UUID is never reused for another logical value.

Rows inserted by the current SQL command cannot safely be updated using that
same command ID. The TableAM does not advance statement visibility. Instead,
finite deferred quotas drain after statement completion in PRE_COMMIT or
PRE_PREPARE. Subtransaction abort discards its queued work; child commit
reparents it. A failure rolls back catalog location changes with the original
transaction. As before, externally written files from aborted sealing are
not automatically reclaimed.

The private pending relation uses ordinary executor index maintenance.
CatalogTupleInsert/Update is unsuitable for its partial index: PostgreSQL's
catalog helper does not evaluate partial predicates. An actual reproduction
left redirected rows in that index and stopped the next batch prematurely.
The fixed writer evaluates predicates and uniqueness through
ExecInsertIndexTuples. Forced-index SQL verifies the redirected rows are absent.

If the validated pending index is unavailable, a bounded physical TID cursor
advances across catalog pages, including unproductive or other-relation rows.
Only fixed-size position hints survive calls; no scan descriptor, snapshot or
buffer does. An attempt returning zero rows is not an exhaustion certificate
when using that fallback. Explicit maintenance can require further attempts.

Protected settings are:

| Setting | Default | Meaning |
| --- | ---: | --- |
| `dugres.delta_store` | on | Stage single-row writes in WAL pending storage. |
| `dugres.delta_flush_rows` | 4096 | Successful-write cadence for a batch attempt. |
| `dugres.delta_flush_mb` | 8 MiB | Batch logical tuple/encoded-byte admission budget. |

Writer row/byte limits also constrain a batch. These are allocation/admission
budgets, not a whole-process RSS limit. A valid old/defaulted row that cannot
fit a new lower writer budget remains readable in pending storage.

The table owner can request a bounded batch explicitly:

```sql
SELECT dugres_flush('events'::regclass, 4096);
```

Automatic recoding is restricted to builtin base types. Arbitrary custom and
domain send/receive callbacks may transform values, so they are not silently
applied again during sealing. Their pending values remain readable; explicit
flush reports the current unsupported recoding boundary. A byte-preserving
merge for those types remains work. Cadence hints are bounded to 256 active
relations per backend. Heavy interleaving beyond that set, idle backlogs and
separate short-lived writer backends still need explicit/background maintenance.

`dugres.delta_store=off` selects the original direct producer. Physical codec,
exact cache-eviction and fault-injection fixtures use that mode deliberately;
ordinary aggregate, client, HOT/MVCC and pending-write acceptance exercise the
new default.

## Actual acceptance and limits

`test/delta_store_acceptance.py` passes fifteen native groups, including
100,000 individual PL/pgSQL inserts, a genuine single-command INSERT..SELECT,
alternating tables, lower writer-byte budgets, competing flushers with rollback,
old snapshots, own writes, indexes, speculative conflicts, domain/role behavior,
mixed COPY, immediate crash/restart and WAL-anchor hydration. The 8,192-row
single statement produces two segments and zero pending rows after commit.
Forced heap fallback and partial-index SQL have explicit regression assertions.

The first integrated measurement in `reports/full-native-mvp-pending` produces
25 sealed segments containing 98,304 rows and 1,696 pending rows after the
100,000-row loop. It takes 9.654 seconds versus 0.426 seconds for the same heap
loop on tmpfs, about 22.7 times slower. The file-count improvement is established;
the requested OLTP performance target is not. The complete profile attempt
retains its failed operations stage: an old backup fixture created no external
files after the default changed. The revised backup tests deliberately include
both pending WAL rows and sealed archive payloads, without weakening recovery
checks. `reports/full-native-mvp-pending2` records the subsequent passing six-stage rerun, bound to kernel SHA-256 `7e48170872dbc804aaf474bc1f2425d636b91b762b4cbb93b285924c7d5b8003`.

Psycopg, pgx/Node, encrypted restart, real physical standby hydration and
compatible-volume schema migration have additional fixtures. The final full
checkpoint's status and source/binary inventories determine combined acceptance;
a private test result alone is not that checkpoint. Existing volumes use the
[checked development migration](development-schema.md) before default writes.

There is no background compactor, live-anchor/mapping GC, abort-orphan sweep,
delete-vector application or VACUUM maintenance integration. Repeated updates
can still grow storage. This work does not pass the hour-long stable-growth,
10-million-row COPY, TPC-H/SSB, complete Docker, full-map or production gates.

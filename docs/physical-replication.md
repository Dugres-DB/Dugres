<!-- SPDX-License-Identifier: MIT -->
# Physical streaming replication and column recovery

The current column format stores a complete immutable encoded recovery anchor
in the private PostgreSQL heap/TOAST catalog. Its directory locator is committed
in the same transaction. PostgreSQL physical WAL therefore carries both the
visible row version and its authoritative column bytes. Local `.dcol` files and
the configured column archive are recoverable copies of that anchor.

This design can hydrate a standby's missing column files from replayed catalog
WAL without sharing the primary's segment filesystem. That behavior requires
actual standby validation; PostgreSQL protocol compatibility alone is not proof.
The segment encryption key remains a separately retained recovery input.

## Native acceptance

`test/physical_replica.py` owns two real PostgreSQL clusters, two Unix socket
directories, distinct primary/standby column archives and separate private key
files containing the same generated encryption key. It uses actual
`pg_basebackup --write-recovery-conf --wal-method=stream`, a physical replication
slot and a running WAL receiver. Queries keep automatic engine offload disabled
to test the native storage/recovery path directly.

The fixture COPY-loads 1,024 rows into heap and colstore relations with integer,
NULL, wide NUMERIC, DATE, timestamp with time zone and varied text values. After
the base backup it commits a single insert, eleven updates, eleven deletes and
another 64-row COPY into each relation. The harness records the primary flush
LSN, waits for the real standby replay LSN and requires
`pg_is_in_recovery() = true` before querying the replicated data.

For both the initial and later data:

* All standby local and archive `.dcol` files are removed before the cold read.
* The primary archive is made inaccessible, and actual OS access denial is
  checked. The standby's effective archive setting must point to its own path.
* Exact typed `EXCEPT ALL` comparisons and ordered whole-row checksums compare
  heap, colstore and the primary result, including aggregates and NULL counts.
* The standby log must show recovery from the transactional WAL anchor and no
  archive recovery in the measured phase. Both standby copies must be rebuilt.
* A forced native primary-key index plan reconstructs the same logical row.

A repeatable-read standby transaction opened before the later changes keeps
its original result after WAL replay; its decoded cache is explicitly reset
before that comparison. A wrong 32-byte key must raise SQLSTATE XX001 with an
actual AES-GCM authentication failure while leaving every healthy file's bytes
unchanged. A following query with the correct configured key must succeed.

Finally, the harness stops the primary before explicitly promoting the standby.
It verifies recovery ends, then performs new inserts, updates and deletes and
compares heap and colstore again. This is controlled promotion, not automatic
failover or fencing. Both private servers are stopped and the temporary cluster
directory is removed; logs, command outcomes and binary/harness hashes remain.

Run as an unprivileged OS user with the installed native dependencies:

```sh
python3 test/physical_replica.py --pg-prefix /opt/pg \
  --work-root /dev/shm/de-replica --reports /tmp/dugres-replica-report
```

`physical-replica-test.json` records the installed extension, PostgreSQL and
pg_basebackup hashes and each actual check. The command log contains no key
contents. The first baseline run is under `reports/physical-replica-baseline`;
the refined acceptance run adds explicit archive access denial and native index
plan evidence under `reports/physical-replica-acceptance`. Their kernel identity
must be matched when using either report as current acceptance.

## Remaining operational boundaries

The verified path uses local Unix sockets, asynchronous physical replication,
one primary and one standby. It does not establish remote TLS replication,
synchronous commit/lag guarantees, quorum, split-brain prevention, automatic
failover, Patroni/etcd integration, a complete PITR campaign or a Docker image.
Hot-standby feedback is configured for this test, but no compaction/GC retention
policy is certified by it.

A future collector must retain anchors and every old location still needed by
non-removable directory or mapping versions. Looking only at current visible
rows is unsafe for old snapshots or a reader that already copied an older
location. Compaction must preserve the stable logical row version, immediate
TIDs, index roots, metadata/anchor WAL ordering and the reader's owned data.
Those requirements are separate from this immutable-anchor replication result.

The older pgBackRest tests retain an external archive and deliberately exercise
archive recovery. This test demonstrates a different, anchor-only standby path;
it does not rewrite those earlier backup requirements or claim their PITR and
repository scenarios were rerun.

The integrated pending-write kernel now reruns all eight groups inside `reports/full-native-mvp-pending2/physical-replica-test.json`, alongside its complete six-stage profile. This tests mixed pending/sealed storage with the current kernel; it does not extend the HA/PITR/GC scope above.

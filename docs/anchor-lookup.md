<!-- SPDX-License-Identifier: MIT -->
# Indexed transactional anchor recovery

When both external segment files are unavailable, DUGRES reads the immutable
anchor in `dugres_internal.segments`. The normal lookup now uses its composite
primary key on `(table_oid, segment_id)`, rather than forcing a catalog heap
scan for every recovered segment. The table reader still needs only its normal
table privileges; the catalog remains private.

The lookup obtains the primary index through PostgreSQL's relation cache,
validates a live, ready, valid unique B-tree with the expected keys, standard
operator families and default text collation, and retains an index lock through
the complete scan. It does not trust an index name. Missing or incompatible
definitions, reindex processing, disabled system indexes and conservative
`indcheckxmin` cases retain the sequential path. `SnapshotSelf` remains unchanged:
the directory's native heap visibility has already been checked and its anchor
was inserted by the same transaction. Anchors are immutable.

`test/anchor_lookup.py` removes actual local and archive files and verifies the
exact anchor bytes recreate both copies. PostgreSQL's actual index/heap scan
statistics distinguish the two lookup paths. Eight acceptance groups cover
index use, exact recovery, missing/incompatible primary definitions, completed
REINDEX, old snapshots, own uncommitted writes and a table reader without catalog
ACLs. DDL changes in the fault fixture are rolled back. It runs only in a
caller-owned disposable cluster; this is not a maintenance command for live data.

```sh
python3 test/anchor_lookup.py --segments 100000 --reports /tmp/anchor-reports
```

The retained `reports/anchor-100k/anchor-lookup-test.json` uses extension SHA-256
`074f7a5ae63f8fd2627a8242fa7cd1b9a7e642b972c7de77557d7379bdb7d904`.
It creates 100,000 genuine one-row background segments and eight recovery targets,
with 100,008 actual local files and 100,008 archive files. The unchanged data and
recovery work are measured with the valid primary key and with that key removed
inside a rolled-back transaction.

| Eight segments recovered per query, seven observations | p50 | p95 |
| --- | ---: | ---: |
| Validated primary index | 0.370 ms | 2.441 ms |
| Sequential fallback | 26.808 ms | 34.873 ms |

These times include PostgreSQL execution and both file publications on tmpfs.
They measure this recovery diagnostic, not SSD durability, cold-cache behavior,
general analytic speed or a production SLA. The normal regression uses 64
background segments and reruns the same correctness checks against its recorded
current kernel. Crash-window coverage, PITR, retention and reclamation remain
separate requirements.

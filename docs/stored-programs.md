<!-- SPDX-License-Identifier: MIT -->
# Stored programs and directory HOT acceptance

The native acceptance compares real heap tables with encrypted DUGRES column
tables using PostgreSQL SQL and PL/pgSQL. The tests exercise logical values
reconstructed by the column access method. Automatic Velox offloading is
disabled for this fixture.

`test/sql/programs.sql` checks SQL and PL/pgSQL functions, dynamic SQL, cursors,
identity and stored generated columns, and BEFORE/AFTER row triggers. Statement
triggers compare transition tables after INSERT, UPDATE, DELETE and MERGE.
Heap and column results, trigger audit rows and RETURNING values must match.
MERGE executes matched updates/deletes, unmatched inserts and deletion of rows
missing from the source. Duplicate source rows must raise a cardinality error
without retaining their effects. The fixture also checks ON CONFLICT, nested
trigger exceptions, foreign-key update/delete cascades into indexless column
tables, and a procedure that commits one operation and rolls back the next.

The cascade fixture exposed a real directory update failure. PostgreSQL can
create a heap-only tuple (HOT) when an indexless directory row is updated.
The access method now permits that native behavior while continuing to force
new index entries for indexed relations: their physical directory attributes
are NULL and cannot describe changes to logical index keys. Serial index builds
map surviving HOT versions to their chain root TIDs. Old snapshots are prevented
from using a newly built index that omits their previous logical values.

`test/column_hot_updates.py` verifies actual HOT counters, old repeatable-read
snapshots, partial/full/expression/unique/BRIN indexes, aborted and own-transaction
versions, vacuum-created redirect roots, and concurrent removal of the last
index while an updater waits for a tuple lock. `--wal-restart` immediately
restarts the caller-owned disposable cluster, preserves its startup options,
requires actual WAL redo in the server log and checks the indexes afterward.
Use that option only with a disposable database. Image CI owns its test cluster
and invokes this recovery check there.

Ten stored-program groups and eleven HOT/recovery groups pass in
`reports/program-native`. The run observes 338 encrypted recovery anchors and
records the loaded extension and source hashes. The targeted storage, DATE,
column-AM, concurrency and recovery regressions also pass afterward in
`reports/hotfix-regression`. Both disposable clusters were stopped and removed.

Directory HOT is PostgreSQL MVCC versioning. Logical column values still occupy
sealed immutable segments. The map's dedicated hot-row tier, delete vectors,
merge worker and safe obsolete-segment reclamation remain absent. Concurrent
and parallel index creation remain explicitly unsupported. This acceptance does
not certify every stored program, all DDL, a complete Docker image, or new Velox
SQL translation, and assigns no product release number.

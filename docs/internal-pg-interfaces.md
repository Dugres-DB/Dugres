<!-- SPDX-License-Identifier: MIT -->
# PostgreSQL internal interface boundary

DUGRES currently targets PostgreSQL 18. The shared TableAM header rejects other
major versions at compilation. This guard establishes a porting boundary; it
does not certify every PostgreSQL 18 minor version. Actual native acceptance
currently uses PostgreSQL 18.7. Builds and regressions against additional minor
versions remain required.

`reports/pg-internals-indexed/native-symbols.json` records 168 dynamic imports resolved
by the actual PostgreSQL executable, the executable and extension hashes, and
1,088 lexical direct struct-member sites in the first-party C sources. Those member sites
are deliberately unclassified: they include DUGRES and generated-message fields
as well as PostgreSQL internals. Inline functions and macros can add interfaces
that an ELF import list cannot show. This is an inventory input, not a complete
ABI certification or a claim that every site is PostgreSQL-private.

The sensitive interfaces include the following:

| Interface | Reason and upgrade acceptance |
| --- | --- |
| TableAmRoutine and heap AM callbacks | The physical heap directory must retain native visibility, locking, tuple IDs and WAL while scans expose logical column values. SQL, index, snapshot, tuple-lock and recovery suites must pass together. |
| RelationData rd_hotblockingattr and rd_keyattr | Indexed column updates currently force non-HOT behavior and conservative key locking because physical directory attributes are NULL. Changes must preserve index maintenance, foreign keys, old snapshots and concurrent last-index drop. This conservative policy has a write cost that still needs focused measurement. |
| heap_get_root_tuples and HeapTupleSatisfiesVacuum | Serial index builds map visible directory versions to HOT roots and classify chain members. Actual old-snapshot, abort/own-write, uniqueness, pruning and immediate-shutdown redo checks are required. |
| Plan, CustomScan, Agg and SeqScan | The bridge copies an eligible source scan and retains an untouched aggregate for fallback. Added plan IDs must be unique; source quals and target metadata must preserve native semantics. |
| Executor hooks and instrumentation | Test-only ExecutorStart injection validates IDs and invalidates a source copy after initialization. Actual auto_explain and pg_stat_statements execute with this boundary; LLVM/JIT remains a separate unrun requirement. |
| SnapshotSelf and system catalog scans | An anchor belongs to the same transaction as its already-visible directory tuple and is immutable. Recovery lookup must preserve own-command and old-snapshot reads without exposing catalog SQL privileges. |
| MemoryContext and GUC hooks | Active decoded entries can cross custom type/domain callbacks. Reentrant cache pins and key/limit generation invalidation must keep those values alive without retaining stale plaintext. |

The exact PostgreSQL 18.7 source assigns plan IDs starting at zero:
`src/backend/optimizer/plan/planner.c` initializes `lastPlanNodeId` to zero and
`src/backend/optimizer/plan/setrefs.c` assigns `lastPlanNodeId++`. A zero native
root ID is valid. Added nodes use IDs above the original tree's maximum;
renumbering native nodes or reusing zero is unnecessary.

`tools/ci/pg-internal-inventory.py` reproduces the ELF intersection and lexical
member inventory, records its own source hash, and compiles the major guard.
The native regression invokes it for every checkpoint. The member extraction
intentionally over-includes custom fields and can miss multiline or macro forms;
its count cannot establish a complete private-interface classification.

`reports/pg-internals-indexed/major-guard-test.json` records actual compilation of the
header using synthetic version macros: 17 and 19 are rejected, 18 is accepted.
These are guard tests, not builds against those server installations. A maintained
source classification, PostgreSQL 18 minor CI
matrix and focused forced-non-HOT cost comparison remain open.

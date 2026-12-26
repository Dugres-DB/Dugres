<!-- SPDX-License-Identifier: MIT -->
# Engineering-plan coverage

This table maps F01–F44 to the current implementation. **PostgreSQL** identifies behavior supplied by PostgreSQL 18. **Partial** identifies a working, limited path. **Pending** identifies work without an implementation. The current implementation requires the real Velox backend. Its source-built library and daemon execute real plans; native operator, aggregation-spill, PostgreSQL integration and three-engine differential tests pass. The dated [checkpoint audit](checkpoint-audit.md) is authoritative for current evidence and distinguishes this work from historical reference-engine tests. No performance equivalence or production certification is claimed.

| ID | Requirement | Current coverage |
| --- | --- | --- |
| F01 | Column table type | Partial: `USING colstore` stores typed, immutable multicolumn payloads. PostgreSQL heap tuples contain only the MVCC directory and segment locator. General column storage options remain pending. |
| F02 | Row and column tables coexist | Implemented: heap and colstore relations coexist in the same PostgreSQL database. |
| F03 | Unified SQL optimizer | Partial: PostgreSQL plans SQL; selected integer aggregates can execute as `Custom Scan (DugresAggregate)`. Approved quals remain before serialization; global aggregates stream bounded partials under one snapshot/deadline. Runtime validation and unique IDs pass native instrumentation checks. Grouped streaming and a columnar cost model remain open. |
| F04 | Flatten subqueries and reorder joins | PostgreSQL native optimization; arbitrary optimized plan trees are not translated to the companion engine. |
| F05 | Plan translation | Partial: version 2 protobuf relational plans, selected PostgreSQL integer aggregates and exact ungrouped integer AVG; a real Arrow/Velox adapter passes native operator and CustomScan tests plus 44 three-engine comparisons. Catalog-driven tests separately cover ordinary SQL/native fallback for all161 current builtin aggregate signatures. Broad optimized SQL translation remains incomplete. |
| F06 | Narrow numeric/date storage | Partial: signed integers and DATE epoch days use actual min/max widths and optional RLE. Base NUMERIC(p,s), precision 1–18, uses exact one/two/four/eight-byte coefficients across scales -1000 to 1000; wider/unconstrained/special/domain values retain binary storage. Public binary conversion avoids decimal text; 2,358 type combinations match heap text/wire values, and genuine older compact anchors pass. Native tests also verify corruption, indexed DML and encrypted restart. Broader decimal narrowing and complete Docker acceptance remain open. |
| F07 | NULL handling | Implemented NULL bitmaps and variable-value offsets; typed engine batches preserve NULLs and supported three-valued expressions. |
| F08 | Multicore execution | Partial: PostgreSQL parallel plans and a configurable daemon worker pool. Each engine query is serial; automatic offload excludes parallel plans. No coordinated worker quotas. |
| F09 | Vectorized SIMD execution | Partial: actual Velox/xsimd builds use AVX2 and execute tested vectorized operators with scalar reference comparisons. Complete CPU-dispatch and performance acceptance remain unverified. |
| F10 | Computation over encoded vectors | Pending: column storage uses narrowing, RLE and Zstd, but engine operators consume decoded values. |
| F11 | Disk spill | Partial: real Velox hash aggregation, hash join and full sort spill with exact/no-spill controls, byte quotas, cancellation and directory cleanup. Five repetitions verify 2,683,195 / 5,313,578 / 10,638,391 bytes respectively. Crash-leftover cleanup and complete image acceptance remain open. See [spill scope](spill.md). |
| F12 | Window functions | PostgreSQL; actual Velox protocol tests pass row number, rank, dense rank, running sum and independent windows. Arbitrary SQL window plans and complete frame coverage are not offloaded/certified. |
| F13 | Common subexpression reuse | PostgreSQL optimizations only; engine-specific subtree reuse pending. |
| F14 | Segment and column-block layout | Partial: integrated multicolumn segments with NULL/offset blocks, compression and checksums. A byte-bounded 256-slot decoded LRU and scan-owned attribute masks avoid unused logical value reconstruction. Blocks still decode eagerly; direct vectors, compaction and indexed-column layout remain open. |
| F15 | Zone-map skipping | Partial: approved serial aggregate scans use validated integer/NULL proofs to prune logical row reconstruction, with EXPLAIN counters and heap differential/corruption tests. Every directory tuple remains visible/validated and blocks still decode eagerly. Cold I/O skipping, a columnar cost model and Bloom filters remain open. See [scope](projected-zone-scans.md). |
| F16 | Bitmap and bit-slice indexes | PostgreSQL native indexes/bitmap scans; dedicated column bitmap and bit-slice indexes pending. |
| F17 | Join index | Pending. |
| F18 | Clustering and ordered aggregation | PostgreSQL heap features and supported engine grouping/sort; colstore CLUSTER and VACUUM FULL are unsupported. |
| F19 | Functional dependency simplification | PostgreSQL planner; no additional bridge rewrite. |
| F20 | INSERT, UPDATE, DELETE, MERGE | Partial: native MVCC, tuple locks and index maintenance support the tested DML. Heap/column comparisons now verify all four MERGE actions, RETURNING, duplicate-source rollback and trigger/cascade behavior. Indexless HOT chains, subsequent index roots and immediate-shutdown WAL redo pass native checks. WAL pending-row storage now batches replacement versions while preserving directory/index identities. Delete vectors, background compaction and reclamation remain pending. |
| F21 | Batch and single-row writes | Single-row INSERT and batched COPY sealing have protected row/write/decode budgets. Seven native groups verify chunk TIDs, typed equality, duplicate rollback, wide errors, expanded RLE admission and protected settings. WAL pending buffers and bounded writer/precommit sealing now have 15 focused groups and a real 100,000-row loop producing 25 files plus 1,696 pending rows. The measured loop remains much slower than heap. Background maintenance and steady-state reclamation remain missing. See [scope](pending-writes.md). |
| F22 | Compaction and recompression | Pending, including obsolete segment/archive/anchor reclamation. |
| F23 | Cooperative scans | Pending. |
| F24 | Independent engine process | Partial: the real Velox daemon passes forced-kill/stale-socket restart tests, and PostgreSQL restart verifies the Velox backend. The supervisor starts eagerly with backoff; first-query startup and complete supervised-image failure acceptance remain unverified. |
| F25 | Transaction synchronization | Partial: PostgreSQL TableAM scans provide visible logical tuples to stateless engine requests. The engine owns no PostgreSQL snapshots or transaction state. |
| F26 | DDL synchronization | Partial: transactional private segment catalog, dropped attributes and added-column missing defaults. Table rewrites, physical copies and logical decoding are unsupported. |
| F27 | Hybrid joins | PostgreSQL joins can combine heap and colstore relations. The engine protocol has hash joins, but automatic PostgreSQL join offload and an Arrow hybrid feeder are pending. |
| F28 | Automatic statistics | Verified native scope: two real autovacuum ANALYZE runs sample reconstructed logical rows and refresh after committed updates. Six groups verify NULL/distinct/MCV/histogram statistics for integers, compact DATE/decimal and all-NULL values, with zero manual ANALYZE calls. Broader distributions and complete Docker acceptance remain open. |
| F29 | Row-to-column synchronization | Pending; PostgreSQL writes directly to the chosen table access method. |
| F30 | Workload management | Partial: bounded frames/source batches, configurable listen backlog, interruptible queue retries, daemon worker count, memory budgets, deadlines and cancellation; resource groups and coordinated queues pending. |
| F31 | Zero-copy clones | Pending. |
| F32 | External data | PostgreSQL `postgres_fdw` and `file_fdw`; atomic CSV/Parquet client loading. No external Parquet scan pushdown. |
| F33 | Backup and PITR | Partial: ordinary PostgreSQL heap/TOAST WAL stores full encoded recovery anchors. Source-built pgBackRest passed encrypted full backup plus later WAL replay and forced encrypted archive reads, recovering exact heap/column checksums. Chosen PITR boundaries, segment trimming, scheduling and complete Docker recovery remain unverified. |
| F34 | Replication and high availability | PostgreSQL physical replication capability is inherited; no validated replica/HA deployment. Colstore logical decoding is unsupported. |
| F35 | Multi-node parallel execution | Pending. |
| F36 | Security | Partial: PostgreSQL roles/RLS/SCRAM, unprivileged runtime, optional AES-256-GCM segment encryption, and configurable Flight TLS. Native component tests also verify pgAudit events and PgBouncer TLS/SCRAM. The actual supervisor additionally passes PostgreSQL TLS/SCRAM, auditing, private mounted-key copies and restricted monitor-role checks. Full container deployment and online segment key rotation remain incomplete. |
| F37 | Monitoring and tracing | Partial: source-built Prometheus and exporter pass authenticated TLS scraping, persisted TSDB restart, both upstream interfaces and real outage alerts/recovery; the secured launcher and same-image overlay are wired. Full container execution, DUGRES operator metrics and OpenTelemetry tracing remain open. |
| F38 | Client drivers | Partial: PostgreSQL/libpq, a real libpq-backed ODBC subset, and a Flight SQL statement-query service. Actual pgx passes 17 native checks. Downstream-patched node-postgres passes 20 scoped checks and 78 acquired protocol assertions; the patch fixes observed binary-byte corruption. A reproduced cancellation-teardown hang is fixed in the fixture and passes 20 client repetitions; the much earlier overwritten failure cannot be conclusively assigned the same cause. Other named drivers, full conformance and custom ADBC remain open. |
| F39 | Command line | PostgreSQL `psql` with libedit, `dugres-ctl`, file loader and standalone numeric-segment CLI. |
| F40 | Embedded SQL | Verified native scope: actual ECPG preprocessing, C compilation, libecpg execution, prepared parameters, NULL/int64 bounds, heap/colstore cursors, SCRAM, savepoint and transaction rollback pass. Automatic Velox offloading is disabled in this client test; Docker execution remains unverified. |
| F41 | Procedures, functions, triggers | Verified native scope: SQL/PL/pgSQL functions, cursors, dynamic SQL, BEFORE/AFTER row and statement triggers with transition tables, generated/identity columns, exceptions, FK cascades and procedure COMMIT/ROLLBACK agree between heap and encrypted column tables. Broad compatibility and complete Docker acceptance remain pending. |
| F42 | Catalogs and statistics | PostgreSQL catalogs plus private WAL recovery anchors, bridge status and `dugres_segment_info(bytea)`. |
| F43 | Data loading | PostgreSQL COPY and atomic CSV/Parquet loading with bounded Parquet conversion batches. No parallel loader coordinator. |
| F44 | Management console | Pending. |

The current native run passes all eight product CTest entries, seven actual source-built GoogleTest cases, 44 PostgreSQL–Velox–DuckDB cases, and PostgreSQL integration with a verified Velox backend. That integration covers MVCC/concurrency, storage recovery/encryption, 88 aggregate comparisons, protocol failures/cancellation, online ODBC and restart. Native tests cover typed storage, TOAST, NULLs, integer limits/RLE, dropped/added attributes, index updates, MVCC snapshots, tuple-lock retries, archive/WAL-anchor repair, AES-GCM authentication, bounded offload/fallback, relational operators, ODBC and optional Flight/loading paths. These checks do not constitute crash injection at every registration boundary, a complete PITR campaign, a TPC-H performance gate or broad client conformance testing.

The acquisition report records 61 required root/requested components, with 57 satisfying their reported recursive-source checks. AFL++, Arrow, gRPC and OpenSSL retain incomplete submodules. Source archives and explicitly scoped LLVM sources are recorded separately from live Git worktrees. These source facts do not establish complete integration or transitive-license approval. Fresh source inventory/ScanCode evidence and the strict whole-runtime license audit remain release requirements. Current source changes and copied Python dependency notices have not passed that audit; native policy unit tests are a separate result.

The native source-built Arrow acceptance and full Velox/SQL rerun are recorded in
[Arrow acceptance](arrow-source-acceptance.md). Configured supervisor startup,
compatible-volume extension initialization, encrypted managed backups and the
operations overlay have separate native acceptance reports linked from the
[checkpoint audit](checkpoint-audit.md). Their complete Docker execution remains
a separate requirement.

[Stored-program/HOT](stored-programs.md), [decimal](decimal-storage.md),
[pgx](pgx-client.md) and [Node](node-client.md) reports retain their own hashes.
The newer projected-scan kernel passes the [unified native profile](full-regression.md) in
`reports/full-native-mvp-pending2/checkpoint.json`: all six stages, including the kernel,
a fresh 44-case three-engine comparison, ECPG/Flight clients and operations with
pgx/Node. Stale binary/source checkpoints are rejected. The [performance
baseline](performance-baseline.md) and [34-topic work list](review-worklist.md)
keep measured improvements separate from unfinished performance and product gates.

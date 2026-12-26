<!-- SPDX-License-Identifier: MIT -->
# DUGRES

DUGRES combines PostgreSQL 18 transactions and row tables with immutable column storage and a separate C++20 query engine. Column tables store their logical values in typed, compressed segments; PostgreSQL heap tuples contain only the MVCC directory and segment locators. Supported ordinary SQL aggregates execute through a PostgreSQL CustomScan and the engine bridge.

This is an integrated development build. It does not implement every requirement in the supplied engineering map or establish production readiness. The real Velox daemon, native spill and seven source-built GoogleTest cases now pass scoped runtime checks. Full SQL pushdown, compaction, distributed execution and configured high availability remain unfinished. The [feature map](docs/features.md) records the boundary for every requirement.

See the [development user manual](docs/user-manual.md) for build/start, SQL, configuration, limits, troubleshooting and upgrade boundaries. The [checkpoint audit](docs/checkpoint-audit.md) keeps detailed implementation evidence separate from those user instructions.

## Development status

Implementation is still in the initial integration phase. No new release number is assigned. Existing numbered archives are historical checkpoints and do not implement the complete map.

The source component inventory and acceptance criteria are in [the complete component map](docs/component-map.md). Actual acquisition evidence is written to `/workspace/dependencies/acquisition.json`; a pin alone is not a checkout or a completed integration. Large acquired source trees may be stored as verified archives to fit the working machine, with that state recorded explicitly.

Development image tags use `dugres/db:development`. A complete image is not ready until the required Velox path, component builds, integration tests and license gates pass. Do not treat the earlier image as the complete requested product.

`DUGRES_IMAGE` selects the runtime image consistently for builds, Compose, smoke
tests and CI report extraction. For example,
`DUGRES_IMAGE=dugres/db:development tools/build.sh runtime`. CI also gives the
same built image its commit SHA tag; tagging does not publish it.

The database keeps internal schema and wire-format identifiers to read existing data safely; these identifiers do not announce a product release.

## Included paths

- Pending writes: WAL/TOAST-backed single-row staging, stable locators and bounded multirow sealing; direct COPY remains. [Measured scope](docs/pending-writes.md) keeps missing reclamation and write-performance targets explicit.
- Permanent column tables: typed PostgreSQL Datums, NULLs, narrow integer/DATE encodings, exact bounded-decimal coefficients, RLE, Zstandard, CRC32C, archive copies, transactional WAL recovery anchors and optional AES-256-GCM.
- SQL bridge: approved integer filters, grouping, COUNT, SUM and MIN/MAX; ungrouped integer AVG and global bounded-batch streaming, with exact partial sums, PostgreSQL final numeric division, MVCC input and ACL/RLS fallback.
- Column scans: scan-owned attribute masks and validated integer/NULL zone proofs avoid unused values and rejected row reconstruction. [Focused acceptance and measured limits](docs/projected-zone-scans.md) keep eager decoding and the still-open heap-performance target explicit.
- Engine protocol: typed column batches, filters, projections, aggregates, hash joins, sort/top-N, limits, windows, unions and unnest. These protocol operators have broader coverage than automatic SQL translation.
- Clients: PostgreSQL protocol/libpq, an ODBC subset, authenticated Flight SQL statement-query streaming, and atomic CSV/Parquet loading. See [client instructions](docs/clients.md) and [ODBC scope](src/odbc/README.md).

Normal PostgreSQL SQL is the compatibility requirement, including aggregates
outside that engine boundary. The [native compatibility suite](docs/sql-aggregate-compatibility.md)
checks all 161 builtin signatures in the current PostgreSQL catalog, with
representative types, NULL/empty cases, complex queries and user-defined
aggregates under both offload settings. Fourteen integer signatures execute in
the engine; 147 retain PostgreSQL execution. This is measured compatibility
coverage, not universal query certification or acceleration of every aggregate.
The latest [MVP order](docs/mvp-priorities.md) keeps the full original map while
deferring the named post-MVP work.

Column tables currently reject temporary/unlogged storage, logical decoding, type changes, table rewrites and concurrent/parallel index builds. Obsolete segment files and anchors have no garbage collector; updates and aborted writes can accumulate storage. Encryption uses one configured key, which must be retained with backups. Online key rotation is absent.

Source-built native component tests also verify six PostgreSQL extensions, authenticated TLS transaction pooling with PgBouncer, encrypted pgBackRest backup and archived WAL recovery, and PostgreSQL exporter metrics with TLS and authentication. Source-built Prometheus additionally passes real scraping, persisted restart, both upstream interfaces, outage alerts and a secured launcher. [The operations overlay](docs/operations-deployment.md) connects these services using the same image; [DATE acceptance](docs/date-storage.md) records the new physical codec and legacy-payload checks. See [extension tests](docs/extension-components.md), [pooler tests](docs/pooler.md), and [backup recovery](docs/backup.md). These components still require complete Docker and release validation.

[Stored-program acceptance](docs/stored-programs.md) compares heap and encrypted column tables through functions, triggers, MERGE and procedure transaction control. The resulting HOT/index fix passes immediate-shutdown WAL recovery. [Actual pgx acceptance](docs/pgx-client.md) also verifies typed binary results, COPY, transactions, cancellation, TLS/SCRAM and encrypted restart. These later native checks record their own kernel hashes and do not imply that every earlier engine test was rerun.

[Decimal acceptance](docs/decimal-storage.md) verifies exact compact `NUMERIC(p,s)` storage for precision 1–18, all declared PostgreSQL scales, old binary payloads and encrypted restart. The combined kernel now also passes the full native SQL/storage/engine regression with real Velox and source-built Arrow, including eight CTest entries, seven GoogleTests, stored programs, DATE/decimal/HOT recovery, 88 aggregate inputs, protocol failures, online ODBC and restart. Full Docker and roadmap acceptance remain open.

Compact decimal conversion now uses exact integer arithmetic through PostgreSQL's
binary NUMERIC interface. A 2,358-type corpus covers every supported scale and
matches heap text/binary output; nineteen genuine earlier compact anchors also
remain readable. The physical coefficient format is unchanged, and the paired
native diagnostic remains slower than heap.

[Automatic-statistics acceptance](docs/column-statistics.md) additionally verifies actual autovacuum ANALYZE over logical column values, exact statistics for a known dataset and automatic refresh after updates. This supplies PostgreSQL statistics; the Velox cost model remains unfinished.

[Node client acceptance](docs/node-client.md) fixes reproduced binary-result corruption with an explicit downstream patch. Twenty scoped native checks and 78 acquired protocol assertions pass. A newly reproduced timeout occurs in cancellation teardown before portal execution; the corrected fixture passes 20 complete client repetitions. The much earlier overwritten timeout retains its unknown historical cause. This is not complete client conformance.

The decoded segment cache now uses a bounded 256-slot LRU. The measured
50,000-row alternating-index diagnostic improves from 24.551 to 0.942 ms p50;
sequential aggregates remain slower than heap. See the full [benchmark
conditions and open targets](docs/performance-baseline.md). Cached integer/DATE
rows additionally avoid temporary row contexts, with backend-local counters and
[native correctness evidence](docs/cached-row-reads.md). All six stages of
the [unified native regression](docs/full-regression.md) pass against the current
kernel, including indexed anchor recovery and actual queue-overload checks, with
stale binary/source rejection. The supplied [34-topic work
list](docs/review-worklist.md) remains tracked item by item; this progress does
not complete the full product, Docker or licensing gates.

`tools/ci/package-checkpoint.py` creates a [single source-and-reports bundle](docs/evidence-bundles.md).
It verifies the committed tested source and native inputs, includes the reports
behind passing claims, and separates current acceptance from older kernels and
failed attempts. Its offline verifier checks included hashes and scope; it does
not rerun the database or certify the remaining product gates.

## Services and limits

The supervisor starts PostgreSQL and `vexd`, restarts the engine with bounded backoff, and stops the container when PostgreSQL exits. `DUGRES_MEMORY_LIMIT` is divided between the two engine workers. Query accounting bounds request/operator/result allocations; it is not a container RSS limit. Configure Docker memory limits separately. The native Velox spill test verifies real writes, the byte threshold, cancellation and private-directory cleanup. See [spill configuration](docs/spill.md).

Set `DUGRES_FLIGHT_ENABLED=1` to supervise the bundled Flight gateway. It defaults to loopback port 8815. Non-loopback binding requires TLS certificate and key settings; see [client configuration](docs/clients.md). The loader is available as `dugres-load` inside the image. Optional clients authenticate as the supplied PostgreSQL role.

Column archive data uses the persistent archive volume. `DUGRES_SEGMENT_KEY_FILE` can identify a mounted private 32-byte encryption key. Mount the same key when restoring encrypted data. The health check exercises SQL and the bridge; it does not certify all stored segments or optional services.

## Build and verification

`tools/build.sh runtime` describes the source build, test and source-audit pipeline. The Docker recipe acquires pinned PostgreSQL, Arrow, Velox, GoogleTest and extension sources and describes their compilation; its complete image build remains unverified. Client wheels are hash-locked. `tools/dependencies/sources.lock.json` and `source-archives.lock.json` contain immutable acquisition references. The acquisition report currently records all 61 required root components, including 57 with complete reported submodules. Four have missing optional source submodules; this is recorded explicitly. Acquisition does not establish runtime integration.

Current source additions require a fresh complete license audit. The strict source/release gates remain open: reviewed source hashes are stale, the native Prometheus dependency inventory includes MPL-2.0 software, and the Ubuntu runtime contains packages outside the requested policy. The [licensing checkpoint](docs/license-checkpoint.md) distinguishes these findings from documentation and dual-license attribution. The full Docker pipeline may therefore stop at an audit gate. A functional development image is not a policy-certified production release.

Current native evidence includes 8 passing CTest groups, 7 GoogleTest cases, 44 PostgreSQL/Velox/DuckDB comparisons and actual spill. The combined PostgreSQL regression pipeline also passes. The integrated tests cover standard SQL engine execution/fallback, typed column storage, index updates, old snapshots, concurrent update retries, transaction/savepoint rollback, COPY, freezing, missing/corrupt-file recovery, authenticated encryption, protocol failures/cancellation and restart. The [checkpoint audit](docs/checkpoint-audit.md) identifies earlier sanitizer results and each client test's actual backend scope. ECPG parameters/cursors/rollback and all five online Flight/CSV/Parquet cases pass with a non-superuser SCRAM role. Test reports describe their actual execution environment. There is no demonstrated TPC-H performance target, full PITR campaign, failure-window certification or 20-second network-pull guarantee.

The source is MIT-licensed; bundled dependencies retain their own terms. All implementation comments, documentation and product messages use English.

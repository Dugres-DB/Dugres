<!-- SPDX-License-Identifier: MIT -->
# DUGRES MVP priorities and SQL compatibility

The latest user review sets the order below. It does not replace the original
F01–F44 engineering map or declare an incomplete path complete. DUGRES remains
the product name, implementation text remains English, and no product release
number is assigned at this checkpoint.

## Normal SQL is the compatibility requirement

Users must be able to write their normal PostgreSQL SQL, including complex
queries and the aggregate functions supported by the selected PostgreSQL
version. Engine acceleration is a separate, measured property. A short offload
whitelist is not the product's SQL language and must not become a reason to
reject an otherwise supported SQL query.

PostgreSQL parsing, planning and native execution provide the compatibility
path when acceleration is unavailable. That architecture alone is not proof of
full compatibility with DUGRES column storage: actual query/type, MVCC, client
and error-semantics tests are required. Existing column-table DDL and storage
restrictions remain explicit unresolved boundaries; native SQL fallback does
not implement table rewrites, logical decoding, temporary/unlogged column
tables or unsupported index-build modes.

Aggregate acceptance must cover more than integer COUNT/SUM/MIN/MAX:

* All selected-version built-in aggregate families, their supported input and
  result types, NULL and empty-input behavior, precision, overflow and errors.
  This includes AVG, NUMERIC, floating point, Boolean, bitwise, statistical and
  regression aggregates, arrays/strings, JSON/SQL-JSON, ranges and ordered-set
  or hypothetical-set aggregates.
* DISTINCT, aggregate ORDER BY and FILTER, HAVING, grouping sets/ROLLUP/CUBE,
  aggregate subqueries and joins, and aggregates used as window functions with
  their PostgreSQL frame behavior.
* User-defined aggregates, custom types, domains, collations and functions,
  preserving PostgreSQL transaction and visibility semantics.

These are requirements to verify, not a claim that an inherited PostgreSQL
feature has already been tested through every DUGRES path. Unsupported engine
translation must select native execution safely. No accelerated path may emit
partial results and then restart a native plan, silently change exactness, or
repeat volatile/side-effecting expressions while attempting fallback.

## Implementation and acceptance order

1. **One complete Docker build and smoke test.** Build the actual source recipe,
   retain the image identity and build/test logs, and run startup, health, SQL,
   persistence/restart and shutdown checks against that same image. Verify the
   `start.bat`/Compose image reference. A successful small BusyBox probe shows
   that Docker can run; it does not establish the DUGRES image. The current
   roughly 8 GiB shared overlay and roughly 270 MiB free space at the probe are
   a concrete full-build resource constraint. The retained Go SDK fix removes
   one recipe prerequisite problem; end-to-end image acceptance remains unrun.
2. **Demonstrate an analytic advantage.** Stream bounded batches beyond 32,768
   rows, combine aggregation states exactly, avoid eagerly decoding unused
   columns, and use zone metadata for actual segment skipping with a columnar
   cost model. Retain plans, row/segment/batch counts, result comparisons,
   memory/I/O evidence and timing controls. At least one reproducible scan
   aggregate must beat the heap control. The earlier measured improvements
   remain slower than heap and do not satisfy this condition.
3. **Expand acceleration without narrowing SQL compatibility.** Add measured
   AVG, DATE and text grouping paths, then joins, with end-to-end type, NULL,
   collation and differential tests. Complete ordinary aggregate/query
   compatibility is required throughout; the engine's protocol operators alone
   do not establish automatic SQL translation.
4. **Bound storage under sustained writes.** Add pending write buffers and
   compaction/reclamation with correct immediate TIDs, own writes, savepoints,
   old snapshots, indexes, crash recovery and backup retention. Measure disk
   growth under a repeatable sustained workload. Removing files without a safe
   liveness/retention design is not garbage-collection acceptance.
5. **Run a fixed-scale TPC-H or SSB benchmark.** Retain generator/source hashes,
   scale, data/query set, exact results, plans, hardware/resource limits, cache
   conditions, repetitions and all raw numbers. Native microbenchmarks do not
   replace this gate, and no result is implied before the workload runs.
6. **Separate demo and release licensing decisions.** Retain the strict release
   rule. Any MVP/demo exception must identify actual package/license pairs,
   evidence and redistribution obligations in a separate policy; suggestions
   about libc or bash do not create a broad whole-image waiver. No new blanket
   exception or passing complete license audit is asserted here.

The full native regression remains mandatory after kernel changes. It verifies
implemented paths, not every requirement above. Docker, fixed-scale performance,
steady-state storage, SQL compatibility and license acceptance retain their own
concrete evidence and statuses.

## Deferred work and reviewable evidence

F17 join indexes, F23 cooperative scans, F31 zero-copy clones, F35 multi-node
execution, F44 management console and HA are deferred until after this MVP.
They remain in the original map and must not be marked implemented or removed
to improve the apparent completion percentage. Other long-term requirements
also retain their recorded boundaries in [features.md](features.md) and
[review-worklist.md](review-worklist.md).

The primary [source/evidence bundle](evidence-bundles.md) must include the
reports named by its checkpoint in the same ZIP. Schema-aware result summaries
must distinguish Boolean check groups, explicit passed cases/stages and records
without individual outcomes. Historical programs, early driver tests and copied
source-build provenance must remain distinct from current-kernel acceptance.
GitHub CI execution, public publication and Docker success are separate observed
events; a configured workflow or a local ZIP is not evidence that they occurred.

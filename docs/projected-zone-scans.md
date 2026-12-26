<!-- SPDX-License-Identifier: MIT -->
# Projected scans and validated integer zone proofs

Eligible serial aggregate CustomScans configure their own colstore SeqScan
descriptor with a physical attribute bitmap and conservative integer predicates.
The bitmap includes every variable used by the source projection and filter.
The reader reconstructs only those attributes; unobserved attributes are NULL
placeholders inside that approved source slot. COUNT(*) can use an empty bitmap
and return validated, visible directory slots without logical row construction.
Ordinary native scans and the independent native fallback plan retain complete
logical rows. No mask changes relation-wide state or leaks into index fetching.

Each descriptor wraps the original heap descriptor instead of moving it. The
heap ReadStream keeps its original callback address. The public TableScanDesc
base is synchronized at callback boundaries, including bitmap, TID range,
sampling, ANALYZE, rescan and backward scan use. PostgreSQL still supplies MVCC,
locking, visible TIDs and snapshot semantics.

## What a zone proof permits

Only builtin comparisons of base int2/int4/int8 variables with integer constants,
and scalar IS NULL/IS NOT NULL tests, contribute proofs. Constant-left
comparisons reverse direction correctly and comparisons promote to int64
without subtracting bounds. Supported AND conjuncts can reject a segment;
individual OR or NOT arms are never hoisted. Unsupported expressions retain
their existing native eligibility/fallback behavior. The normal PostgreSQL
filter and the engine filter still check surviving rows.

Before trusting bounds, the loader authenticates/checksums and eagerly decodes
the segment, recomputes min/max from values, validates NULL bitmap padding and
schema, and checks the directory row index. Missing attributes use PostgreSQL
missing defaults; dropped physical holes preserve their attribute numbering.
An invalid segment cannot hide behind a predicate that would reject it.

The scan retains one proof for the current run of identical segment IDs, its
validated row count and the cache epoch. Every directory tuple still has its
layout, locator magic and row bounds checked. Identical ID bytes reuse the
already validated identifier; a changed ID is parsed again. Key/cache/decode
policy changes invalidate the epoch. No pointer into an evictable decoded
segment is retained by this proof.

EXPLAIN (ANALYZE) reports:

* `DUGRES Column Access`: `projected rows; eager block decoding`.
* `DUGRES Selected Attributes`: physical attributes requested by this scan.
* `DUGRES Directory Rows`: visible native directory tuples visited.
* `DUGRES Zone Checks`: predicate proofs evaluated for segment runs.
* `DUGRES Zone Runs Pruned` and `DUGRES Zone Rows Pruned`: rejected runs/rows.
* `DUGRES Rows Materialized`: owned logical tuples reconstructed after proof.

Run counters are not unique-segment counters: interleaved references can check
the same segment again. Pruning avoids row reconstruction and downstream filter,
serialization and aggregation work. It does not bypass directory visibility or
establish cold file I/O skipping.

## Focused acceptance

`test/zone_scan_acceptance.py` runs against real PostgreSQL and Velox in an
OS-owned disposable cluster. It retains 58 exact heap/native/engine comparisons
and nine check groups, covering all six comparisons, cross-width constants,
reversed operands, signed int64 endpoints, all-NULL/nonnull/mixed segments,
safe AND/OR handling, empty/sparse masks, native arithmetic fallback, old segment
defaults/dropped holes, old snapshots, own writes and committed versions.

The same suite executes actual bitmap and TID-range plans, 100% BERNOULLI/SYSTEM
sample scans, ANALYZE, a backward unsorted SeqScan cursor and a native parallel
aggregate with two launched workers. It also changes an encryption key and a
decode limit after a warm all-rejected query, checking SQLSTATE XX001/54000 and
unchanged healthy files. CRC-correct false min/max metadata in both files and
the transactional anchor must raise corruption instead of hiding matching rows.
Those deliberately modified fixture bytes are restored before cleanup.

`reports/zone-focused3` records the private candidate. The complete integrated
native profile is recorded separately in `reports/full-native-mvp-zones`;
all six stages passed against extension SHA-256
`472fcb66e0c685605eec42936721e8ae833c928bd0db64f0cb6b858350450ec1`, with an unchanged source inventory and nine native binary hashes.

## Measured limits

`test/zone_scan_benchmark.py` retains the same 50,000-row COPY fixture, a
256-byte unused text column, seven measured repetitions, rotating mode order,
all plans, result hashes and actual process CPU counters. It compares heap,
native colstore and the actual engine path. These are warm tmpfs diagnostics,
not TPC-H/SSB or production performance acceptance.

| Selective aggregate `id>=49901` | Engine p50 | Heap control p50 |
| --- | ---: | ---: |
| Previous kernel, `zone-benchmark-before1` | 26.128 ms | 4.052 ms |
| First projection/pruning candidate, `zone-benchmark-candidate1` | 6.040 ms | 3.915 ms |
| Reused-ID validation candidate, `zone-benchmark-candidate2` | 4.453 ms | 3.781 ms |
| Integrated accepted kernel, `zone-benchmark-integrated` | 4.371 ms | 3.830 ms |

The final private candidate visits all 50,000 directory tuples, checks 203
segment runs, prunes 202 runs/49,845 rows, reconstructs 155 rows and sends the
100 matching rows in one real engine batch. Global aggregates still process
50,000 rows in two engine batches and remain substantially slower than heap.
The selective median improves against the previous kernel, but remains 18%
slower than its heap control. Small sample/control variation prevents a
universal speed claim. Each report identifies its actual installed extension
SHA256; private builds and the integrated kernel have different link paths.

The integrated-kernel rerun retains identical counters and exact results with
the full-profile binary. Its selective median is 4.371 ms versus 22.075 ms on
native colstore and 3.830 ms on heap, remaining 14% slower than heap. Its global
aggregate is 41.549 ms versus 5.968 ms on heap. These numbers leave the analytic
MVP gate open.

Lazy column-block decoding, encoded-vector operators, Arrow batch transport,
connection reuse, grouped streaming, a columnar cost model and a reproducible
scan aggregate that beats heap remain open. This change does not complete R04,
R05, R06, F10 or the analytic MVP gate.

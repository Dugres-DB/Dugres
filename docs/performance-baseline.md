<!-- SPDX-License-Identifier: MIT -->
# Native diagnostic performance baseline

`test/benchmark.py` measures actual heap, colstore with offload disabled, and
colstore with offload enabled. It uses the chosen installation's libpq and
pgbench, the real Velox daemon, a private PostgreSQL cluster, fixed SQL inputs,
serial query execution, excluded warm-up and seven measured repetitions.
It records p50/p95 server execution time, backend/daemon CPU ticks, per-process
RSS high-water values, actual plans, file count/bytes, catalog size, WAL bytes
and logged single-row INSERT/UPDATE latency and throughput. All fixtures stop
before removal. Credentials and personal account metadata are unnecessary.

Run with the source-built libraries selected in the environment:

```sh
python3 test/benchmark.py --pg-prefix /opt/pg --vexd /opt/dugres/bin/vexd \
  --work-root /tmp/dugres-benchmark --reports /tmp/dugres-benchmark-reports
```

The default uses bulk COPY to isolate scan/cache behavior from the existing
single-row sealing cost. `--load-method insert-select` measures that write path
separately. The initial unbatched run, its exact source snapshot and its raw
measurements remain in `reports/benchmarks`. Bulk-COPY before/after evidence is
in `reports/benchmarks-copy` and `reports/benchmarks-lru`. Each report records its
actual extension, daemon and harness hashes. Latency includes EXPLAIN
instrumentation and is warm-cache execution time, not end-to-end application
latency. CPU tick resolution and shared RSS accounting are explicit in JSON.
These development runs place PGDATA on tmpfs in `/dev/shm`. Their write timings
measure this memory-backed environment with PostgreSQL durability settings
enabled; they do not measure SSD latency, power-loss durability or production
storage throughput. Physical-media acceptance must run separately.

| Warm native diagnostic, 50,000 COPY-loaded rows | Before LRU p50 | After LRU p50 |
| --- | ---: | ---: |
| Heap integer aggregate | 3.566 ms | 3.683 ms |
| Colstore, offload disabled, integer aggregate | 14.809 ms | 13.583 ms |
| Colstore, offload enabled, integer aggregate | 25.332 ms | 22.923 ms |
| Heap, 500 alternating indexed lookups | 0.587 ms | 0.612 ms |
| Colstore, offload disabled, 500 alternating indexed lookups | 24.551 ms | 0.942 ms |

The alternating lookup case improves about 26 times in this run because its
segments remain cached. The heap control varies between runs; these results are
diagnostics, not a broad speed claim. Sequential aggregates remain slower than
heap. At 50,000 source rows, the offload plan explicitly reports PostgreSQL
fallback at the 32,768-row bound, so its time includes collecting a rejected
batch and executing the native aggregate. The baseline makes that unfinished
streaming/costing work visible.

Single-row INSERT and UPDATE still create one local segment and one archive
copy per operation. The cache change does not fix write amplification, pending
buffers, compaction or reclamation. The unbatched analytic load shows why load
method must accompany any performance comparison.

The later `reports/benchmarks-prefilter` run retains the approved source filter
before serialization and checks every logical result against the heap control.
At 50,000 rows, its selective range query sends 264 rows to actual Velox and
reports 16.822 ms p50, compared with 20.750 ms before retaining the filter.
The same run's heap and native-colstore controls report 1.837 and 12.739 ms.
This improves the bounded offload path but remains slower than both controls;
it is not a performance-target pass. The unfiltered aggregate and grouped query
still reach the source-row bound and fall back. The report records the actual
cgroup CPU/memory limits and tmpfs filesystem. Seven observations make its
nearest-rank p95 the largest observed sample.

The review's complete benchmark requirement remains open. TPC-H SF1/SF10 or SSB,
pg_duckdb, canonical pgbench TPC-B, mixed transaction/analytics, ten-million-row
acceptance, saturated concurrency and nightly full-matrix CI are not established
by these runs. The JSON sets `review_benchmark_gate_passed` to false. Diagnostic
targets are recorded explicitly: aggregate latency no worse than heap, a target
of twice heap speed, and single-write throughput at least one tenth of heap.
`--enforce-targets` refuses full acceptance while required benchmark paths remain
missing. No production performance target or complete image is claimed.

The later paired runs `reports/benchmarks-before-cached-builtins` and
`reports/benchmarks-cached-builtins` use the unchanged harness, inputs, seven
repetitions and actual daemon. The extension changes from SHA-256 `0fd503d3`
to `f9bece51`; each JSON retains the complete hashes. The [cached builtin
path](cached-row-reads.md) removes temporary row contexts for eligible cache hits.

| Warm diagnostic, 50,000 COPY-loaded rows | Before p50 | Cached builtins p50 |
| --- | ---: | ---: |
| Heap integer aggregate control | 3.696 ms | 5.234 ms |
| Native colstore integer aggregate | 15.358 ms | 10.809 ms |
| Native colstore selective range | 11.836 ms | 9.327 ms |
| Native colstore grouped aggregate | 19.967 ms | 15.441 ms |
| Native colstore, 500 alternating indexed lookups | 0.957 ms | 0.879 ms |
| Offload-enabled aggregate, with bounded-batch fallback | 22.516 ms | 18.419 ms |

The native aggregate median is 29.6% lower in this pair. The heap aggregate
control also varies substantially between runs, so this small shared-machine
experiment cannot isolate a universal speedup. All logical results match heap,
but native sequential scans remain slower. Separate counter acceptance proves
the new path actually executes; a faster timing alone is not that proof. These
runs do not pass the complete benchmark gate, eliminate heap tuple formation,
or change the offload streaming bound.

The exact-decimal conversion diagnostic is retained in
`reports/decimal-conversion-before/decimal-conversion-test.json` and
`reports/decimal-conversion-target/decimal-conversion-test.json`. The identical
harness runs against the preceding `f9bece51` binary and the new `ac860900` binary,
on the same native PostgreSQL installation. Each case COPY-loads 10,000 rows,
disables automatic offload/JIT/parallel scans, warms the data and measures seven
serial `count`/numeric-comparison scans. All logical results equal heap. This
tests reconstruction cost rather than adding NUMERIC SQL pushdown to Velox.

| Decimal scale, precision 18 | Previous colstore p50 | Binary conversion p50 | Heap control before / after |
| --- | ---: | ---: | ---: |
| -1000 | 4.869 ms | 3.904 ms | 0.904 / 0.835 ms |
| -3 | 4.972 ms | 4.047 ms | 0.870 / 0.869 ms |
| 0 | 4.844 ms | 3.756 ms | 0.865 / 0.853 ms |
| 2 | 4.505 ms | 4.112 ms | 0.858 / 0.862 ms |
| 19 | 4.549 ms | 3.883 ms | 0.832 / 0.860 ms |
| 1000 | 4.660 ms | 4.187 ms | 0.837 / 0.838 ms |

Colstore scan medians are 8.7–22.5% lower in this pair and remain slower than
heap. The new binary ran first; this is a small shared-machine diagnostic with
limited samples, not a universal speedup or complete benchmark pass. COPY client
elapsed times are retained separately and include input parsing and transport;
they do not isolate writer conversion or establish a write-throughput target.
The [exhaustive corpus and genuine old compact anchors](decimal-storage.md)
provide independent correctness/compatibility evidence.

The later global-streaming pair is retained in
`reports/benchmarks-before-global-streaming/benchmark.json` and
`reports/benchmarks-global-streaming/benchmark.json`. The same harness, input,
seven repetitions and actual daemon compare kernels `ac860900` and `3f71ad5a`.
All logical results match the heap control.

| 50,000 COPY-loaded rows | Before p50 | Global-streaming kernel p50 |
| --- | ---: | ---: |
| Heap integer aggregate control | 3.870 ms | 5.560 ms |
| Native colstore integer aggregate | 11.294 ms | 11.087 ms |
| Offload-enabled integer aggregate | 17.944 ms, bounded fallback | 44.618 ms, two real partial batches |
| Offload-enabled selective range | 11.971 ms | 13.664 ms |

The new ungrouped path executes all 50,000 rows in actual Velox partial batches
and avoids restarting the PostgreSQL aggregate. It is substantially slower in
this diagnostic: protobuf objects, row reconstruction and repeated engine task
setup remain. The heap aggregate control also varies between runs. Streaming
is a correctness/scaling improvement here, not a performance improvement or
an analytic-target pass. Grouped queries still retain the previous bounded
fallback. Zone pruning, masks/direct batches, transport reuse and a measured
selection model remain required work; the slow result is retained explicitly.

## Projected and pruned scan diagnostic

The paired `reports/zone-benchmark-before1` and
`reports/zone-benchmark-candidate2` runs use the same new
`test/zone_scan_benchmark.py` harness and COPY fixture: 50,000 rows, int4 ID,
int8 measure and 256 bytes of unused text. The aggregate includes COUNT, SUM,
AVG, MIN and MAX, so these numbers are not directly comparable with the older
three-bigint/four-output benchmark above. Seven measured rounds rotate the
heap/native-colstore/engine order after excluded warmups; every plan, result
hash and actual CPU counter is retained.

| Selective `id>=49901`, warm tmpfs | Previous kernel p50 | Projected/pruned candidate p50 |
| --- | ---: | ---: |
| Heap control | 4.052 ms | 3.781 ms |
| Native colstore control | 23.775 ms | 22.692 ms |
| Actual engine path | 26.128 ms | 4.453 ms |

The candidate visits 50,000 visible directory tuples, rejects 49,845 rows in
202 of 203 checked runs, reconstructs 155 logical rows and sends 100 matching
rows to actual Velox in one batch. A first candidate measured 6.040 ms before
reusing already validated identical IDs. All three reports retain their own
extension hashes; private builds have different link paths from the integrated
kernel. Global aggregation still processes 50,000 rows in two batches and
remains slower than heap (41.495 versus 6.374 ms in the final private pair).

This is a substantial selective improvement against the previous kernel, but
its median remains 18% slower than heap. Full segment decoding/authentication
still precedes a zone proof; cold I/O skipping, lazy blocks and a cost model
remain unfinished. The [implementation and acceptance](projected-zone-scans.md)
keep those limits explicit. No TPC-H/SSB or complete performance gate is passed.

`reports/zone-benchmark-integrated/zone-scan-benchmark.json` reruns that exact
harness/fixture on the accepted full-profile kernel SHA472fcb66. The selective
p50 is 4.371 ms (native colstore 22.075 ms; heap 3.830 ms), with identical pruning
counters and exact results. The global aggregate remains 41.549 ms versus
5.968 ms heap. The selective path is still 14% slower than heap; the gate stays
open.

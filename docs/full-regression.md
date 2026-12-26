<!-- SPDX-License-Identifier: MIT -->
# One native regression checkpoint per kernel

`tools/ci/full-regression.py` runs a fixed six-stage profile: the image-reference
contract; all implemented kernel/extension/unit tests; the actual PostgreSQL,
Velox and DuckDB differential; actual ECPG compilation; ECPG plus the live
Flight/CSV/Parquet and offline Psycopg clients; and operations with pgx and patched Node acceptance.
The operations stage includes pooler, backup/restore, exporter, service launchers,
supervisor, managed backups and both Prometheus fixtures. Missing prerequisites
are errors, and a failed stage leaves a failed checkpoint.

The Docker test stage invokes this single command. Its build stage installs
checksum-locked test-only DuckDB/protobuf wheels under `/build/test-python` and
keeps the checked client binaries under `/build/client-tests`. These test inputs
are excluded from the final `/opt` runtime copy. ECPG is compiled by the actual
preprocessor/compiler in the test stage. The full Docker build remains a separate
unverified requirement.

```sh
python3 tools/ci/full-regression.py
python3 tools/ci/full-regression.py --check-current
```

Those defaults describe the image's test environment. Native development uses
explicit PostgreSQL/build/client/operations paths. `--evidence` supplies retained
source-build manifests, whose installed file hashes are checked by the component
harnesses. `--reports` must be fresh, so a later failure cannot reuse an older
passed result. Use a short absolute `--work-root`, such as `/tmp/dr`, to keep
PostgreSQL Unix socket paths within 107 bytes. Each fixture owns its temporary
cluster and removes it only after stopping it.

The coordinator records the extension SHA-256 before and after every stage,
the command exit status, duration, log hash, native binary and prepared-client input hashes
and the tested source-file inventory. Protocol definitions, nested build files,
extension controls, extensionless scripts, fixture data and deployment settings
are included. Installed object outputs and generated source are excluded. An
early operations check rejects manifests that no longer match the checked
source-build reports and installed client bundles. A changed binary or source makes the checkpoint stale. Added or
removed source files are detected too. `--check-current` fails unless the whole
profile passed and still matches both inventories. Every extension binary
change requires a new complete run. Historical reports retain their original
hashes and do not become current by being copied into a package.

The Python client wheel has a different Arrow compute build from the minimal
source-built engine runtime. Its own library directory is selected only for the
ECPG/Flight fixture, which disables automatic engine offloading. The kernel and
three-engine stages retain the source-built Arrow path. This avoids mixing those
native library sets in one client process; their runtime scopes remain explicit.

The profile covers implemented native paths. Passing it does not implement the
remaining roadmap, certify the unresolved historical Node portal timeout,
establish TPC-H/performance targets, approve licenses or verify Docker networking
and the complete runtime image. Those gates keep separate statuses.

The current native run passes all six stages against extension SHA-256
`7e48170872dbc804aaf474bc1f2425d636b91b762b4cbb93b285924c7d5b8003` in
`reports/full-native-mvp-pending2/checkpoint.json`. The kernel stage includes real LRU
eviction/invalidation checks, retained source filtering, unique plan IDs and an
injected runtime request-validation fallback. Actual instrumentation hooks and
ordinary-role memory protection pass; LLVM/JIT remains unrun. Separate negative checks reject a changed
kernel hash, modified source bytes and a mismatched source inventory. Earlier
failed attempts are retained: they exposed Python Arrow ABI mixing and an
overlong PostgreSQL socket path, both corrected by the coordinator's explicit
client-library scope and short-work-directory checks.

The indexed-anchor and queue-backpressure acceptance also passes in that run.
A failed preceding run reproduced a Node cancellation teardown race; its event
ordering and the corrected fixture's 20 real client repetitions are retained.
A second failed run correctly rejected an older cached client-bundle manifest
after the replacement client passed. The native manifest was rebuilt using the
source-build digest validators; an actual negative check now rejects that stale
input before running the expensive profile. These failed reports remain failed.

The current kernel also passes seven segment-limit groups: configured COPY
chunking/index TIDs, duplicate rollback, wide writer rejection, cache invalidation,
expanded RLE admission and protected settings. Both diagnostic native lane
runners execute against matching hashes. The [CI layer definition](ci-layers.md)
has local syntax and native execution evidence, while GitHub scheduling, Docker
cache export/restore and the complete image remain unrun.

The same complete run also executes [cached builtin row acceptance](cached-row-reads.md):
exact backend-counter deltas, heap equality, integer/DATE limits, NULLs, schema
changes, old snapshots, indexed DML, generic type fallbacks and the 64-attribute
boundary. Actual file/archive/anchor loss verifies that a cached builtin hit
refreshes LRU recency before another segment is admitted. All nine native input
hashes and the expanded tested source inventory remain unchanged across stages.

The latest complete kernel additionally runs exact binary decimal conversion
over 2,358 type combinations, covering every scale -1000–1000 at precision18 and
precision1–17 alignment/boundary cases. Text and wire outputs match real heap
values. Nineteen genuine compact anchors from the preceding binary also pass
cold/warm reads, alongside the original old-binary, domain, corruption, indexed
DML and encrypted-restart checks. The physical coefficient format is unchanged;
these results do not establish NUMERIC SQL offload or a complete benchmark gate.

The latest full profile also executes every installed builtin aggregate
signature with representative types: 161 signatures, four input scenarios and
both offload settings, plus 21 complex cases, prepared plans, user-defined
aggregates and error parity. Fourteen integer signatures execute in actual
Velox; 147 retain PostgreSQL execution. Global streaming processes one million
COPY rows in 31 batches, with exact integer AVG, original snapshots and one
deadline. Real later-batch disconnect/cancel/timeout tests return no partial
successful row and recover the backend.

Additional review reproduced an operator-name collision in the preceding
candidate. The corrected translator checks the operator's own pg_catalog
identity; six focused checks verify native custom semantics, ordinary roles,
RLS/ACL controls and continued builtin acceleration. The failed reproduction
remains historical evidence rather than being hidden by the catalog suite.

The kernel stage runs 99 CI/policy tests and 16 client unit cases. Its unit
discovery lists five online cases as skipped; the ECPG/Flight stage separately
requires and executes all five against a real server. Docker retains its locked
test-only Go SDK instead of deleting it before these tests, but a full image is
still unrun. [One source/evidence ZIP](evidence-bundles.md) now binds the committed
source, included reports and native inputs without conflating historical runs.

The bundle tool reads canonical committed Git blobs rather than accepting Git
archive's line-ending conversions as the tested source. Eighteen focused tests
cover exact LF/CRLF forms, declared reversible conversion, modified-source and
proof-tamper rejection, deterministic output and manifest/result consistency.
An earlier converted-batch rejection and a run invalidated by a late test edit
remain retained as rejected/failed evidence. The latest complete profile uses
the final frozen source inventory.

The current kernel stage also runs [projected scans and zone proofs](projected-zone-scans.md): 58 exact comparison cases and nine callback/snapshot/corruption groups. Two real parallel workers, native backward SeqScan, bitmap/TID/sample/ANALYZE paths and invalid negative-proof policy changes pass. All six stages match the same integrated kernel and frozen source inventory. Eager block decoding, missing costing and the open heap-performance gate remain explicit.

The integrated pending-write checkpoint additionally passes the real100,000-single-insert fixture (15groups), physical replica (8groups), old-schema/current-schema migration (12groups), prepared offline Psycopg (13groups), and real aggregation/join/sort spill pressure. Its108 input hashes include ten native binaries, the97 prepared wheel/member/manifest inputs and a retained older extension for genuine migration comparison. Ordinary SQL compatibility remains161 catalog signatures plus21complex cases. Backup tests now recover both pending WAL rows and sealed archives. The first integrated attempt retained a failed backup fixture assumption; the fresh second profile passes all six stages against kernel7e481708. The100k loop still takes about23times the heap control; complete Docker and performance/storage-growth gates remain open.

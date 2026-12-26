<!-- SPDX-License-Identifier: MIT -->
# Cached builtin row materialization

Cached segments whose live attributes are only INT2, INT4, INT8 or DATE now
materialize a logical row without creating a temporary memory context or
detaching and reinserting the cache entry. The path uses fixed arrays for at
most 64 physical attributes and forms an owned heap tuple in the destination
slot's context. NULLs, plain integer blocks, expanded RLE blocks, dropped
attributes and added builtin defaults retain the ordinary logical values.

Cold reads, uncached oversized segments, descriptors wider than 64 attributes,
NUMERIC, domains and binary-received types retain the generic temporary-context
and generation-safe cache-pin path. Those receive functions can run nested SQL
or reset the cache. The specialized path invokes none of them. It updates LRU
recency after the tuple owns its data; a hit must not become an eviction victim
merely because it avoided the generic pin/reinsert work.

`dugres_status()` exposes `column_cached_builtin_rows` and `column_context_rows`.
They count successfully materialized rows in the calling PostgreSQL backend
since that backend started. They are neither cluster totals nor a count of
unique rows; repeated scans and executor retries can count a row again. A cold
row that populates the cache uses the context counter, and later eligible hits
use the builtin counter. No reset endpoint is added.

Actual targeted evidence is retained in
`reports/cached-builtins-target/cached-builtin-rows-test.json` and
`reports/cached-builtins-lru-target/cache-lru-test.json`, against extension
SHA-256 `f9bece51ac4de6d6a857139378b1f140f556937151601f0c37fb2689bea90e59`:

* A real 4,096-row COPY supplies signed integer limits, NULLs, finite/BC/infinite
  DATE values, and both plain and RLE encodings. The cold serial scan counts
  five generic reads and 4,091 cached reads; the warm scan counts exactly 4,096
  cached reads and zero generic reads. Results match a heap table.
* Changing the protected decode budget invalidates the warm cache. A following
  scan repeats the cold counts, and the next warm scan returns to all cached
  reads. Index updates/deletes/inserts and an older repeatable-read snapshot
  preserve the same logical results as heap.
* Dropping a text attribute and adding native defaults or NULL attributes
  remains correct. A 64-attribute descriptor uses the specialized path; adding
  a 65th attribute uses the generic path. Text/NUMERIC and domain tables also
  prove their generic path through actual counter deltas.
* With a full 256-entry LRU, reading the oldest surviving integer entry makes
  it recent. Loading another segment evicts its untouched neighbor instead.
  Removing local files, archives and anchors proves the touched entry remains
  readable and the evicted neighbor fails rather than reading stale bytes.

The complete six-stage native run in
`reports/full-native-cached-builtins/checkpoint.json` passes with the same
extension hash and invokes both fixtures. It also reruns the implemented kernel,
44-case real three-engine comparison, ECPG/Flight, operations and pgx/Node clients.

The [diagnostic benchmark](performance-baseline.md) records the measured effect
and its limits. This is still eager decoding of every stored column and one
logical heap tuple per row. Column masks, lazy block decoding, a scan-owned batch
context and a direct vector feed remain unfinished work in R04/R05.

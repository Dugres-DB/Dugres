<!-- SPDX-License-Identifier: MIT -->
# Development history

## Unreleased integration work

No product release number is assigned. Internal storage, schema and protocol
identifiers exist for compatibility and do not designate a product release.

Implemented native paths include immutable typed column payloads with a native
MVCC directory, compact integer/DATE/bounded-decimal storage, authenticated
encryption and transactional recovery anchors; actual Arrow/Velox execution,
supported integer SQL offload and forced aggregation spill; HOT/index recovery,
automatic statistics, stored programs and scoped client/operational acceptance.

Recent changes retain approved source quals before serialization, allocate
distinct added plan IDs and safely select the original aggregate after runtime
request validation fails. A bounded multi-segment LRU reduces repeated indexed
lookup work. Validated primary-index anchor lookup and interruptible connection
backpressure have targeted native evidence. Each complete native checkpoint
records its own sources and binary hashes.

Configured segment row/write/decode budgets now have native failure and COPY
acceptance. Cached builtin reads avoid temporary row contexts with exact path
counters and LRU-recency fault tests. Compact decimals now convert through the
public binary NUMERIC interface using exact integer arithmetic; an exhaustive
scale corpus, genuine earlier compact anchors and paired diagnostics verify
the bounded change without assigning a new storage or product version.

Global integer aggregates now stream bounded requests through actual Velox
partials, with exact integer AVG finalization in PostgreSQL. Catalog-driven
acceptance covers all installed builtin aggregate signatures and complex SQL
while distinguishing native compatibility from engine execution. A reproduced
custom-operator name collision is fixed by requiring builtin operator identity.
The source/evidence packager now includes reports, honest result counts and
historical-kernel separation in one verified ZIP. Docker preserves its test-only
Go SDK; complete image and analytic performance acceptance remain open.

The authoritative scope and remaining work are in [features.md](docs/features.md)
and [review-worklist.md](docs/review-worklist.md). Full map acceptance, performance
targets, the complete Docker image, HA/MPP, compaction/reclamation and strict
licensing approval remain open. Historical numbered development artifacts do
not establish a product release or those gates.

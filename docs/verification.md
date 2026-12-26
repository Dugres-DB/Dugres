<!-- SPDX-License-Identifier: MIT -->
# DUGRES 0.2 verification

**Historical evidence.** This retained checkpoint used the earlier reference
evaluator. Its observations and gaps do not describe the later actual Velox
kernel. See [current feature coverage](features.md) and the hash-scoped
[checkpoint audit](checkpoint-audit.md) for current implementation evidence.

This records a functional development milestone, not completion of the entire engineering map or production certification.

## Executed checks

The native integrated suite and the Ubuntu Docker build both passed five CTest suites: legacy aggregation, typed relational operators, framed daemon protocol, standalone immutable segments, and the ODBC ABI tests. The Docker build also passed 49 license-policy unit tests and the optional-client standard-library tests; dependency-dependent client integration tests were explicitly skipped in that build runner.

Four PostgreSQL SQL suites cover column storage/indexes, supported planner offload, general integration and typed storage. Additional executable checks passed old repeatable snapshots and index versions, concurrent update/EPQ retries, archive and transactional-anchor repair, authenticated encryption tampering/key-cache changes, 88 differential aggregate inputs, seven malformed/failed socket cases, cancellation and PostgreSQL restart. The planner suite includes ACL denial, RLS fallback, exact decimal128 SUM(bigint), sorted groups and bounded fallback after 33,000 input rows.

Separate real PostgreSQL 18 client tests passed Flight SQL authentication, ticket isolation/expiry, Arrow batches, CSV/Parquet type handling and atomic rollback/replacement. Native ODBC tests passed TCP authentication, DSN configuration, Unicode, bindings, diagnostics, metadata and transactions; an external unixODBC manager was used only for a separate test. Engine and ODBC ASAN/UBSAN tests passed on the development host.

The assembled Docker runtime passed SCRAM acceptance/rejection, actual column-table SQL offload, bundled Flight SQL authentication and Arrow results, engine crash restart, indexed column-row persistence across container restart, invalid-secret rejection and private password logs. With the image already local, the measured time from container creation to SQL and engine readiness was **8.04 seconds** on this machine. Network download time was not measured and is not guaranteed.

## Build provenance

The resource-constrained session reused the checksum-pinned, source-built PostgreSQL 18.7 installation from the earlier 0.1 image. All changed native components were rebuilt from clean source inside Ubuntu 24.04, tested there, and installed together with hash-locked Python clients. Host object files were excluded. Compiler packages were removed before the runtime image was committed. The image's `/opt/dugres/share/reports` includes test reports and a provenance notice.

The repository Dockerfile describes the full source-build pipeline. Its source and whole-runtime license gates have **not passed for this revision**. Changed reviewed hashes, third-party notice inventory, MIT-0 and bundled/runtime dependency terms remain release blockers. Policy unit-test success does not waive those gates. The functional session image is a development artifact.

## Remaining work

See [the feature map](features.md) for all F01–F44 entries. Velox integration, wider SQL translation, disk spill, encoded-vector execution, scan pruning/index structures, compaction/garbage collection, row-to-column synchronization, zero-copy clones, distributed execution, configured backup/PITR/HA, full observability and management console remain incomplete. The acquisition lock records public immutable references; it does not prove 59 projects were cloned or integrated.

The source and image have not been published to GitHub or a public container registry by this work. Artifact manifests identify local files and hashes only.

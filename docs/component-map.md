<!-- SPDX-License-Identifier: MIT -->
# Engineering map, source inventory and acceptance evidence

This document audits the complete Chinese engineering map supplied in
`attachments/2d8c689a-04f7-49b5-aa58-f66727f26ad5/Pasted text.txt` (917 lines,
dated 2026-12-02). Its decisions, component inventory, interfaces, F01–F44,
deployment requirements and release gates are requirements. A component listed
only for tests must still be acquired; its test-only status controls packaging,
not whether it may be omitted from the source inventory. Velox is required.

This is an implementation audit, not a new product release. It introduces no
product version or release number. Names from the map use the `pvx` spelling;
existing implementation paths use `dugres` where applicable.

## Evidence and status vocabulary

Source acquisition, compilation, integration, runtime use and acceptance are
five separate claims. They require separate evidence:

| Claim | Evidence required |
| --- | --- |
| Pinned | An upstream URL and immutable commit, or an immutable source archive and checksum. A resolved remote HEAD is only a pin. |
| Acquired | A real local source worktree at the pin, readable tracked source files, matching origin and commit, and initialized required submodules at their recorded commits. A no-checkout filtered Git repository is insufficient. |
| Built | Successful compiler/install logs identifying the acquired source, exact configuration, dependency versions and resulting artifacts. A system package or Python wheel is not evidence that its locked Git source was built. |
| Integrated | The production build links, loads or launches the component and exercises its intended interface. A source clone or standalone demonstration is insufficient. |
| Accepted | The concrete behavioral checks below pass with retained output, including error/recovery paths where specified. Native PostgreSQL support does not by itself establish Velox support. |

The initial audited checkout has 59 entries in
[`sources.lock.json`](../tools/dependencies/sources.lock.json). Each explicitly
sets `license_verified` to false. At the initial audit, neither the default
`/workspace/dependencies` directory nor a repository `dependencies` directory
exists; there are no registered Git submodules. The original fetcher uses
`--no-checkout`, so a successful message from that implementation does not prove
source worktree acquisition. These observations describe the audit baseline;
later acquisition reports must establish actual final counts and paths.

The source-acquisition column preserves these labels from the initial audit;
they are not assertions that the corresponding sources are still absent:

* **Lock**: an upstream Git pin exists; a checked-out source tree was not verified.
* **PG tree**: the component is part of PostgreSQL, so its source belongs to the
  PostgreSQL acquisition rather than a fictional separate upstream repository.
* **Missing pin**: no corresponding entry exists in the initial Git source lock.
* **First-party**: source is already in this repository; implementation may still
  be incomplete.

The current acquisition report records 61 required root/requested components,
57 satisfying their reported recursive checks, and 35 persistent source archives.
AFL++, Arrow, gRPC and OpenSSL retain incomplete optional source modules. A
verified archive/snapshot is distinguished from a populated Git worktree; these
counts do not establish integration or license approval. A read-only recheck in
`reports/source-evidence-recheck-dec13.json` confirms six AFL child paths lack
archived regular worktree files despite earlier pin-match observations. Retained
object packs may support an offline export, but do not by themselves establish
populated source content or recursive closure.

The build/runtime column below now describes verified native work and remaining
proof, rather than the initial implementation baseline. Its authority is the
[feature table](features.md) and hash-scoped [checkpoint audit](checkpoint-audit.md). The current build
consumes the PostgreSQL tarball in `versions.lock`; that tarball is independent
of the arbitrary PostgreSQL reference commit in the acquisition lock. Current
Python wheels are likewise independent of the reference Arrow/gRPC commits.
The actual Velox build uses the compatibility archive versions and hashes in
`velox-build.lock.json`; independently acquired root pins for those libraries
are not automatically the sources compiled in that dependency closure. Native
package prerequisites, including gRPC/Protobuf, OpenSSL and Boost, retain their
own package provenance. The complete current Docker image remains unverified.

## Complete external component inventory

Every non-excluded component explicitly named by the map is accounted for here.
Arrow Flight, Flight SQL and Parquet share the Arrow source repository; PostgreSQL
bundled components share its source repository. They remain separately testable
integration requirements.

### Database, libraries and extensions

| Component | Source acquisition baseline | Required role | Current native build/runtime evidence and remaining proof |
| --- | --- | --- | --- |
| PostgreSQL 18.x | Lock: `postgresql`; separately checksum-pinned source tarball in `versions.lock` | Source-built SQL front end, optimizer, MVCC, WAL, buffers and checkpoints in Docker | PostgreSQL 18.7 is source-built from the checksum-pinned tarball and executes the native regression. Dockerfile builds world-bin from that tarball. The independent reference Git acquisition does not identify this build; retain both provenances. Complete current Docker execution remains unverified. |
| libpq | PG tree: `src/interfaces/libpq` | Runtime client library and base for the first-party ODBC driver | The source-built PostgreSQL world installation supplies the actual libpq used by psql, the libpq-backed ODBC subset and native client fixtures. No separate libpq clone is needed; broad driver compatibility remains separate. |
| psql | PG tree: `src/bin/psql` | Runtime command line, with libedit | Built by world-bin and used by real native tests. Link inspection selects libedit and excludes readline. Interactive editing/history and complete current image execution still need acceptance. |
| ECPG | PG tree: `src/interfaces/ecpg` | Embedded SQL compiler and client support | Actual preprocessing, C compilation, libecpg execution, typed parameters/cursors, non-superuser SCRAM, savepoints and rollback pass against heap and colstore. This fixture disables automatic Velox offload; Docker execution remains unverified. |
| PL/pgSQL | PG tree: `src/pl/plpgsql` | Procedures, functions and triggers, including colstore access | Ten native stored-program groups compare heap and encrypted column tables through SQL/PL/pgSQL functions, dynamic SQL, row/statement triggers and transition tables, cascades, MERGE and procedure transaction control. Broader compatibility and complete Docker acceptance remain open. |
| heap, btree, GIN, BRIN, native executor and parallel workers | PG tree: PostgreSQL core | Row storage, indexes, fallback and native parallel execution | PostgreSQL core is used. These do not substitute for column bitmap/bit-slice indexes or coordinated Velox parallelism. |
| pgcrypto | PG tree: `contrib/pgcrypto` | Runtime cryptographic extension | World build makes bundled extension artifacts; deployment/extension-creation smoke evidence is required. |
| postgres_fdw | PG tree: `contrib/postgres_fdw` | External PostgreSQL data gateway | Bundled build capability; end-to-end FDW configuration and mixed-query tests are required. |
| file_fdw | PG tree: `contrib/file_fdw` | External file gateway | Bundled build capability; configured external-table smoke test is required. |
| pg_stat_statements | PG tree: `contrib/pg_stat_statements` | Runtime query statistics | Preloaded/created in native integration and executed with the CustomScan planner acceptance. Query statistics and real auto_explain hooks pass the tested boundary; broad deployed view/reset/privilege acceptance remains separate. |
| auto_explain | PG tree: `contrib/auto_explain` | Runtime plan diagnostics | The real module is loaded by native planner acceptance and logs actual instrumented execution with unique added plan IDs. LLVM/JIT is unrun in the installation without LLVM; complete Docker diagnostics remain separate. |
| libedit | **Missing pin** | Build/runtime psql line editing; replaces readline | Initially missing from the source lock; a checksum-pinned archive and acquired source are now recorded. The PG native build uses a packaged libedit prerequisite and linkage is verified; acquisition does not prove that independent archive was built. |
| OpenSSL 3 | Lock: `openssl` | Runtime TLS and AES-256-GCM; build headers | Native TLS and AES-GCM tests use packaged/system OpenSSL 3.5.7; this is not a build of the separately acquired OpenSSL root. Its 3.5.7 root is durably archived, while optional interoperability/fuzz modules remain incomplete. Complete image and fresh licensing approval remain open. |
| libxml2 | Lock: `libxml2` | SQL/XML build/runtime dependency | The native pgBackRest build source-builds its selected libxml2 dependency. PostgreSQL SQL/XML uses its configured package prerequisite; that distinct provenance and broader SQL/XML behavior remain to be accepted. |
| LZ4 library | Lock: `lz4` | PostgreSQL and segment compression dependency | Native PG/Velox/Arrow builds select packaged LZ4 prerequisites, including the recorded static Velox dependency. The separately acquired root pin is not a source-build claim. Library/CLI license branches and full runtime closure remain audit requirements. |
| Zstd | Lock: `zstd` | PG and segment compression | Integrated colstore calls the actual Zstd library and typed compression/recovery tests pass; native PG/Velox/Arrow select packaged prerequisites. The selected BSD branch and each source/package provenance remain separate from fresh complete audit approval. |
| pgaudit | Lock: `pgaudit` | Runtime audit extension; security and preload configuration | Source-built for the selected PG18 installation. Fourteen extension pgTAP assertions include actual audit events; the native supervisor additionally exercises audit configuration and hook ordering. Complete image execution remains unverified. |
| pgvector | Lock: `pgvector` | Runtime vector retrieval extension | Source-built and installed; actual extension creation, vector queries and HNSW plans pass within the 14-assertion extension fixture. This does not provide dedicated column-store bitmap/join indexes or full deployment acceptance. |
| HypoPG | Lock: `hypopg` | Planner hypothetical-index support | Source-built and installed; native pgTAP checks verify hypothetical-index plans. A statistics-sensitive PostgreSQL/Velox cost model remains missing. |
| pg_cron | Lock: `pg-cron` | Runtime scheduled jobs and preload configuration | Source-built, preloaded and configured in native fixtures. A real background job runs and the supervisor tests cron integration; comprehensive maintenance/failure campaigns and complete Docker execution remain open. |
| pg_partman | Lock: `pg-partman` | Runtime partition management | Source-built and installed with the selected PG18 installation; extension tests exercise partition routing, and the supervisor configures its background worker. Broader partition lifecycle and full-image acceptance remain open. |
| pgTAP | Lock: `pgtap` | Test-only database unit-test framework; built extension in test image | Source-built and actually runs 14 extension assertions in the native regression. Those assertions do not substitute for the complete roadmap, image or license gates. |

### Column engine, formats and native dependencies

| Component | Source acquisition baseline | Required role | Current native build/runtime evidence and remaining proof |
| --- | --- | --- | --- |
| Velox | Lock: `velox` | Required runtime execution library in C++20 `vexd` | The real compatibility-pinned source is compiled into libvelox.a and linked into the C++20 daemon through the Arrow adapter. Actual operator, seven GoogleTest, spill and 44 three-engine scopes pass; broad SQL translation, coordinated parallelism and complete image acceptance remain open. |
| Apache Arrow C++ | Lock: `arrow` | Native column batches, IPC, bridge and gateway results | Arrow IPC, Parquet, Flight and Flight SQL 19.0.1 are compiled from the verified root and pass actual loaded-library/C++ acceptance. The real Velox runtime passes with those shared libraries. Optional test datasets remain incomplete; Python clients retain a separate locked wheel ABI. PG transport is still per-value protobuf, without direct columnar feeding. |
| Arrow Flight | Arrow tree: `cpp/src/arrow/flight` | Runtime interprocess/node transport and gateway | The source-built native library passes actual loopback transport/typed batch acceptance. The authenticated Python gateway uses its separate wheel-provided runtime; inter-node MPP exchanges and complete gateway/driver coverage remain incomplete. |
| Arrow Flight SQL | Arrow tree: Flight SQL implementation | Runtime analytical SQL protocol and ADBC interoperability | The actual upstream native library executes statement encoding/dispatch and ticket-based DoGet acceptance. The Python service separately supports a tested statement-query subset; prepared statements, updates, general metadata and ADBC conformance remain open. |
| Apache Parquet C++ | Arrow tree: `cpp/src/parquet` | Runtime external-table scans and CSV/Parquet loading | The source-built native library passes real typed file roundtrips; the separate PyArrow client loader passes atomic Parquet imports. External unimported Parquet table scanning/pushdown in vexd remains absent. |
| gRPC | Lock: `grpc` | Flight transport's runtime dependency | Native source-built Arrow Flight links one recorded packaged gRPC/Protobuf prerequisite installation; Python Flight has its own wheel closure. The independently acquired gRPC root has incomplete modules and is not the source of those package binaries. No locked-root gRPC source build is claimed. |
| Protobuf | Lock: `protobuf` | PlanIR generator and runtime serialization | The actual packaged protoc/C++ runtime and protoc-c/C runtime generate/link the PlanIR implementations. Source-built Arrow uses a matching packaged native installation. Independently acquired reference roots remain separate; package use does not prove a build of their Git pins. |
| Folly | Lock: `folly` | Velox runtime/build dependency | A verified compatibility archive is built and linked in the real Velox closure. Its version/hash are in velox-build.lock.json and need not equal the independently acquired Folly root pin. Complete transitive license approval remains open. |
| Abseil | Lock: `abseil` | Velox/gRPC/Protobuf dependency as selected by compatible builds | The Velox build compiles its compatibility-pinned bundled Abseil; native Arrow/gRPC select a separately recorded packaged prerequisite. Those actual selections, not independently pinned latest roots, define the tested ABI boundaries. |
| fmt | Lock: `fmt` | Velox runtime/build dependency | The real Velox build compiles and links the compatibility-pinned fmt archive. Its exact selected version/hash are recorded separately from the acquired root reference. |
| glog | Lock: `glog` | Native logging dependency | Compatibility-pinned glog source is built and linked in the actual Velox closure. The source/archive selection is distinct from independently acquired root pins and still requires full closure licensing approval. |
| gflags | Lock: `gflags` | Native option dependency | Compatibility-pinned gflags source is built and linked in the actual Velox closure; selected archive/version hashes are retained independently of the reference acquisition root. |
| double-conversion | Lock: `double-conversion` | Numeric conversion dependency | The selected native Velox/Folly build uses a packaged double-conversion prerequisite, with package provenance rather than a build of the independently acquired root. Preserve ABI and runtime-license evidence. |
| re2 | Lock: `re2` | Regular-expression dependency | The actual Velox build compiles its compatibility-pinned RE2 with ICU disabled; native Arrow uses a packaged RE2 prerequisite. The acquired root is a separate reference, and full SQL collation/regex translation remains outside the tested automatic bridge. |
| Boost | Lock: `boost` | Velox dependency under BSL terms | Acquired source/snapshot evidence is recorded separately. The tested native Velox closure uses packaged Boost 1.83 headers/libraries; no source build of the independent Boost root is claimed. Record actual selected modules and runtime terms. |
| xsimd | Lock: `xsimd` | Required SIMD abstraction for F09 | Compatibility-pinned xsimd is selected by the real Velox build, with actual AVX2/SIMD operator tests and scalar/reference comparisons. Broad CPU dispatch and performance acceptance remain unverified; the independent source pin is not the build selection. |
| Roaring bitmaps / CRoaring | Lock: `roaring` | Value-list/bit-slice indexes and delete vectors | Native PostgreSQL bitmap scans do not satisfy this integration. No column Roaring indexes/delete vectors in current implementation. |
| jemalloc | Lock: `jemalloc` | Engine allocator | The selected Arrow profile disables jemalloc and the native Velox/Folly build does not establish its required allocator selection. The acquired component remains in the map inventory; allocator integration/ownership acceptance is still missing. |
| Snappy | Lock: `snappy` | Parquet codec dependency | Recorded package prerequisites are selected by native Arrow/Velox, while the Python wheel has a separate codec closure. The independent root acquisition is not a source-build claim; explicit codec and complete provenance/license acceptance remain separate. |
| simdjson | Lock: `simdjson` | Runtime JSON parsing dependency | The compatibility-pinned simdjson archive is built and linked in the real Velox closure. Independently acquired root pins and full JSON SQL translation are separate claims. |
| Other Velox transitive dependencies | Not enumerable from top-level pins alone | Acquire, pin, license-check and build the complete enabled dependency closure | The core profile records compatibility archives, selected package prerequisites and linked artifacts. Broader enabled dependency/source inventories and fresh transitive licensing remain open; the recorded optional exclusions do not erase required map components. |
| libstdc++ / GCC runtime | Missing independent source inventory | Compiler runtime; only the precise runtime exception is allowed | Current binary toolchain uses system compiler/runtime packages. Record source/package provenance and exact SPDX expression. A bare exception is not an adequate license grant. |

### Access, operations, availability and management

| Component | Source acquisition baseline | Required role | Current native build/runtime evidence and remaining proof |
| --- | --- | --- | --- |
| PgBouncer | Lock: `pgbouncer` | Separate pooler service, TLS and SCRAM | Actually source-built and tested natively with libevent/c-ares: TLS/SCRAM, commit/rollback, six clients over two backend connections and prepared statements pass. The secured launcher and same-image operations overlay exist; complete container networking/runtime remains unverified. |
| libevent | Lock: `libevent` | PgBouncer build/runtime dependency | Source-built for the selected PgBouncer build and tested through real pooler integration. Velox may select a separate packaged prerequisite; retain those distinct source/package boundaries. |
| c-ares | Lock: `c-ares` | PgBouncer DNS dependency | Source-built for the actual PgBouncer executable and identified in its version/build report. Integration passes in the recorded pooler scope; exhaustive DNS/failure behavior and full image remain separate. |
| pgBackRest | Lock: `pgbackrest` | Scheduled backup and PITR, integrated segment archive recovery | Actually source-built with selected libxml2. Encrypted full/differential backup, later WAL replay and forced encrypted-column archive reads recover equal 1,489-row tables. A serialized native scheduler/supervisor path passes. Chosen PITR boundaries, trimming/retention, scheduled restore and complete image acceptance remain open. |
| Patroni | Lock: `patroni` | HA orchestration profile | Not installed/configured. Verify promotion, fencing, client reconnection and colstore visibility after failure. |
| etcd | Lock: `etcd` | Patroni consensus service | No HA compose profile. Verify quorum behavior, failure cases and pinned service build/artifact provenance. |
| tini | Lock: `tini` | Runtime container init | Docker installs the package and uses it as entrypoint. Source clone/build proof is separate from package use. |
| Prometheus | Lock: `prometheus` | Runtime metrics scraping and alert rules | Actually source-built with both upstream interfaces. Real authenticated TLS scrapes, persisted TSDB restart, outage alerts/recovery and private secured launcher pass; the same-image overlay is wired. Complete container deployment, DUGRES operator metrics, tracing and strict license approval remain open. |
| postgres_exporter | Lock: `postgres-exporter` | PostgreSQL metrics endpoint | Actually source-built from the pinned source with checked Go/module inputs. Real PostgreSQL metrics, SCRAM pg_monitor access, endpoint TLS/authentication and launcher integration pass. Dedicated DUGRES operator metrics and full image acceptance remain open. |
| OpenTelemetry Collector | Lock: `opentelemetry` | Trace collection service | No collector service or engine-to-collector trace path. Collector acquisition does not supply an instrumentation SDK automatically. |
| OpenTelemetry instrumentation dependencies | Missing specific SDK/source selection | Trace production by bridge/engine components | The map requires tracing, not just an idle collector. Select, pin, acquire and audit the necessary SDK/exporter dependencies when implementing that path. |
| pgwatch | Lock: `pgwatch` | PG monitoring | No runtime service/configuration. Verify collected metrics/history and database permissions. |
| pgAdmin | Lock: `pgadmin` | Separate management-console compose service | No console service. Verify login, connection through configured network and colstore browsing/query results. |

### Quality, build and compliance tools

| Component | Source acquisition baseline | Required role | Current native build/runtime evidence and remaining proof |
| --- | --- | --- | --- |
| GoogleTest | Lock: `googletest` | Test-only C++ unit tests | Actual source-built GoogleTest links the native Velox test target; seven cases pass, alongside eight product CTest entries. Complete upstream suites, sanitizer/fuzz campaigns and Docker acceptance remain separate. |
| Google Benchmark | Lock: `benchmark` | Test-only microbenchmarks | Not used by current CMake. Build/run representative segment/operator benchmarks and retain parameters/results. |
| sqllogictest-rs | Lock: `sqllogictest` | Test-only SQL logic regression runner | Not installed/run by current test stage. Run real fixture sets against PostgreSQL and engine paths. |
| SQLancer | Lock: `sqlancer` | Test-only nightly SQL logic fuzzing | Not installed/run. Retain seed, duration, configuration and minimized failures. |
| AFL++ | Lock: `afl` | Test-only coverage-guided segment and PlanIR fuzzing | No harness/fuzz job. Compile instrumented decoders and retain corpus, coverage and crash-reproduction evidence. |
| DuckDB | Lock: `duckdb` | **Test image only**: third differential engine and TPC data generation | The test-only locked DuckDB wheel participates in 44 actual PostgreSQL/Velox/DuckDB differential cases. Docker installs it under the build/test-only prefix, outside the final runtime copy. This is neither a source build of the separately acquired DuckDB pin nor TPC-H acceptance. |
| LLVM / ASan / UBSan / TSan | Lock: `llvm`; sanitizer sources within LLVM/compiler-rt | Test/build-only sanitizer configurations | CMake has an address/undefined sanitizer option using the selected compiler; no complete TSan nightly pipeline. Preserve exact compiler/runtime identity and sanitizer findings. |
| CMake | Lock: `cmake` | Build-only native build generator | System package is used. Locked source clone is independent; no source build of CMake is established. |
| Ninja | Lock: `ninja` | Build-only executor | System package is used. Source acquisition is still required by the component inventory. |
| vcpkg | Lock: `vcpkg` | Build-only dependency management | Not used by current build. If used, pin baseline/ports and all fetched archives; clone alone does not establish reproducibility. |
| ScanCode Toolkit | Lock: `scancode` | Build/audit-only source/license scanner | Scanner Docker stage installs a selected Python package version with constraints. Full source/reference audit has not passed for current changes. Source pin is separate. |
| Syft | Lock: `syft` | Build/audit-only SBOM generator | Scanner stage downloads a checksum-pinned release binary. This proves a downloaded binary's identity, not a build from locked Git source. |

### Client source projects

| Component | Source acquisition baseline | Required role | Current native build/runtime evidence and remaining proof |
| --- | --- | --- | --- |
| pgjdbc | Lock: `pgjdbc` | JDBC client interoperability; separately distributed client | No driver build or compatibility suite. Test connection, parameters, numeric/date/NULL, transactions and colstore results. |
| Npgsql | Lock: `npgsql` | .NET client interoperability | No driver build or compatibility suite. Verify the same database/transaction behavior through .NET. |
| asyncpg | Lock: `asyncpg` | Python PostgreSQL client interoperability | Not used by the current loader/gateway, which use pg8000. Acquire and test asyncpg independently. |
| node-postgres | Acquired immutable source with explicit downstream patch | Node.js PostgreSQL client interoperability | The separately patched acquired source passes 20 native groups and 78 acquired parser/serializer assertions. A retained current hang reproduces cancellation teardown before portal execution; the corrected fixture passes 20 complete client workloads. The much earlier overwritten timeout cannot be conclusively assigned the same cause. Full conformance, controlled upstream/fork publication and complete image execution remain open. |
| pgx | Acquired immutable `pgx` source; see native checkpoint | Go PostgreSQL client interoperability | Actual source-built client passes 17 native TLS/SCRAM, binary prepared results, COPY, rollback, cancellation and encrypted-restart checks. Complete image execution and the remaining client matrix remain open. |
| ADBC | Lock: `adbc` | Arrow database connectivity and Flight SQL interoperability | No ADBC driver build/compatibility suite. A Flight statement service alone does not prove ADBC client support. |
| libpq-based clients | PG tree plus explicitly selected clients | PostgreSQL protocol interoperability | libpq-backed first-party ODBC exists; this does not certify every client implementation. |

### Additional dependencies introduced by this implementation

These are not replacements for required map components. They expand the actual
source and license closure and must also be recorded accurately.

| Component | Source acquisition baseline | Actual role and required follow-up |
| --- | --- | --- |
| protobuf-c and protoc-c | Initially missing; now acquired root lock | Source pin/acquisition now exist, separately from the native packaged generator/runtime actually used by the C bridge. Generated PlanIR and real bridge tests pass; source/package compatibility and strict licensing remain distinct gates. |
| PyArrow | Arrow project; Python artifact lock exists | Runtime Python wheel for Flight/Parquet. Record bundled native libraries/codecs, not only the top-level Apache license label. Its wheel versions are independent of acquisition HEADs. |
| pg8000 | Lock: `pg8000` (Codeberg upstream); Python artifact lock | Runtime Python PostgreSQL driver in gateway/loader. Anonymous Git access must not fall back to account credentials. |
| asn1crypto | Python artifact lock only; missing Git source pin | Runtime transitive Python dependency; acquire source and retain artifact/license evidence. |
| python-dateutil | Python artifact lock only; missing Git source pin | Runtime transitive Python dependency; acquire source and retain artifact/license evidence. |
| six | Python artifact lock only; missing Git source pin | Runtime transitive Python dependency; acquire source and retain artifact/license evidence. |
| scramp | Python artifact lock only; missing Git source pin | Runtime SCRAM dependency. Existing MIT-0 declaration is outside the current allowlist; a new top-level label cannot erase this finding. |
| ODBC driver manager used by tests | Conditional system library; missing source selection | Test-only driver-manager interoperability check. Identify the actual selected manager and audit it before claiming permissive packaging. Do not introduce excluded psqlODBC. |

The map's illustrative toolchain additionally names Docker/BuildKit, Compose,
Docker Desktop on Windows, Ubuntu, build-essential/GCC/g++, Clang, Git, curl,
CA certificates, pkg-config, Python/pip/venv, Bison, Flex, Perl, Cargo/Rust and
the Perl pgTAP TAP harness. These are host/build/test prerequisites, not all
product libraries. Their binaries, package sources, versions, licenses and
transitive closure still belong in the appropriate build-environment inventory.
Compiler tools with copyleft terms must not be confused with the narrow GCC
runtime exception. The map's Ubuntu package list and example Dockerfile do not
override its stricter distribution policy.

## First-party modules and interfaces

First-party source exists locally where indicated, so no upstream clone can
complete these modules. All nine named modules remain required.

| Map module | Current source | Required interface/behavior and current gap |
| --- | --- | --- |
| pvbridge | `src/pvbridge`, `include/dugres` | C PG extension covering B1–B9. The tested whitelist translates bounded integer aggregates and retained immutable filters into actual Velox plans. Unique added plan IDs and runtime fallback pass native instrumentation. The required Arrow hybrid feeder, broad SQL translator, full snapshot coordinator, streaming/cost model and resource groups remain missing. |
| colstore | `src/colstore` | C TableAM, immutable segments/row groups/column blocks, hot heap, delete vectors, compactor, custom WAL resource manager, archive, ANALYZE, cloning and encryption. Current heap MVCC directory plus WAL-logged anchors is implemented, but differs from the map's custom WAL/hot-row/delete-vector design. |
| vexd | `src/vexd` | C++20 daemon linking Velox, PlanIR translation, direct segment reading, Arrow source/result, cooperative scan scheduler, spill and metrics. The daemon links and executes actual Velox through the Arrow adapter. Real aggregation spill, worker requests and restart/backpressure tests pass; direct storage feeding, cooperative scans, coordinated parallelism, broader metrics and complete image acceptance remain open. |
| pvx-flight | `src/flight` | Flight SQL gateway and large Arrow result path. Python statement-query subset exists; direct native engine results/full chosen protocol coverage remain incomplete. |
| pvx-governor | Some limits in bridge/daemon | Admission, concurrency, memory, priority, queueing and release inside bridge. No complete named resource-group implementation. |
| pvx-sync | No dedicated module | Internal logical-decoding subscription implementing `pvx_sync_table(src,dst)`. Pending. |
| pvx-load | `src/load` | Parallel CSV/Parquet loader using COPY/bulk segments. Existing atomic serial client loading is partial; a parallel loader is required. |
| pvx-odbc | `src/odbc` | libpq-based first-party ODBC driver. Existing Linux subset has prepared inputs, buffered results, fetch/binding, metadata and transactions; document and test selected conformance scope. |
| pvx-ctl | `tools/dugres-ctl`, standalone segment CLI | Operational status, archive checks and clone operations. Health/segment utilities exist; full required archive/clone lifecycle commands remain incomplete. |

| Bridge part | Exact map responsibility | Acceptance evidence |
| --- | --- | --- |
| B1 | `planner_hook` and `CustomScan`, colstore-aware cost model and engine selection | EXPLAIN plus actual execution shows eligible colstore paths, realistic cost-based choice and safe fallback. |
| B2 | PG optimized plan to PlanIR, needed flattening, subtree reuse, functional-dependency simplification | Translated plans cover every required node; SQL differential cases prove rewrites and one-evaluation subtree reuse. |
| B3 | Type/function whitelist generated from registries | Generated registry is used by build/runtime; unknown types/functions reject the complete unsafe subtree. |
| B4 | Native PG executor fallback | Unsupported expressions, errors, parallel plans, RLS and volatile functions retain correct PG semantics without partial duplicate results. |
| B5 | PG row-side subplans to Arrow batches to vexd sources | A real mixed heap/colstore join executes in Velox, with bounded streaming, NULL/type fidelity and cancellation. |
| B6 | Commit/rollback/subtransaction coordination and one PG snapshot | Concurrent and savepoint tests prove a common snapshot and cleanup, including engine restart and cancellation. |
| B7 | TableAM callbacks and event triggers synchronize DDL | Transactional create/drop/alter/truncate tests prevent stale engine catalog/schema handles. |
| B8 | Governor with PG worker coordination | Concurrent workloads prove combined worker/memory/spill/concurrency limits and queue priority. |
| B9 | Arrow results to tuple slots or Flight | Small and large results preserve schema/order/NULLs, obey bounded backpressure and terminate cleanly on errors/cancel. |

The map's layer interfaces are also requirements, not documentation placeholders:
PlanIR; `IEngine` implemented by `VeloxEngine`; `ISegmentStore` implemented by
`LocalSegmentStore`; `ICatalog` implemented by `PgCatalog`;
`ISnapshotProvider` implemented by `PgSnapshotProvider`; `ITypeRegistry` and
`IFunctionRegistry` generated from registries; `IResourceGovernor` implemented
by `pvx-governor`; and `IArchive` implemented by `VolumeArchive`.
`IEngine` must submit/fetch/cancel/report statistics; `ISegmentStore` must
open/list/seal/archive/fetch missing segments; snapshot export includes xmin,
xmax and the active-transaction list; governor admission returns a ticket that
is always released.

PlanIR must represent Scan, Filter, Project, Aggregate, Join, Sort, TopN, Limit,
Window, Union, ArrowSource and Unnest. Expressions must cover ColumnRef,
Literal, Call by whitelisted function ID, Cast, Case, IsNull and In. Every node
must carry output types. A protocol enum or a standalone evaluator operator
does not establish SQL translation or a Velox adapter for that operator.

The required process boundary uses a shared-memory ring and Arrow IPC. Current
length-framed Unix-socket protobuf values are an implementation divergence.
Any replacement requires an explicit design change; passing current protocol
tests does not imply this requirement has been met.

## F01–F44 exact requirements and concrete acceptance

The requirement column translates the map faithfully. Status is the initial
implementation baseline; passing acceptance needs retained evidence from the
final assembled configuration. Native PostgreSQL behavior is useful but does
not waive explicitly required colstore/Velox behavior.

| ID | Exact map requirement and owner | Initial implementation baseline | Concrete acceptance |
| --- | --- | --- | --- |
| F01 | Column table type: `CREATE TABLE ... USING colstore WITH (row_group_rows, compression, cluster_key, index_cols)`; colstore | TableAM exists; required reloptions do not | Create each option combination, inspect effective metadata/layout, reject invalid values, load data and compare with heap. |
| F02 | Row and column tables coexist in the same database and SQL front end; PG + colstore | Available for implemented paths | Join/union/query both relation types in one session and transaction; identical privileges, errors and results. |
| F03 | Unified SQL front end/optimizer: PG parsing/planning with colstore paths in cost model; PG + pvbridge | PG planner plus narrow aggregate hook; no column cost model | EXPLAIN demonstrates alternative colstore/native/Velox paths with statistics-sensitive costs and correct cost-based choice. |
| F04 | Subquery flattening and join reordering by PG; translator supplements flattening needed by column engine; PG + B2 | PG optimization inherited; broad translation absent | Equivalent nested/subquery and reordered-join SQL gives equal results through real translated plans; unsupported transformations fall back safely. |
| F05 | Optimized PG plan → PlanIR → Velox plan; B2 + vexd | Selected SQL → protobuf → custom evaluator | Inspect adapter output and execute every required supported node in actual Velox; prove correct rejection of unsupported nodes. |
| F06 | Narrow integers, decimal and dates to the smallest integer width using min/max; colstore reader + vexd | Actual narrowed integer/DATE and exact NUMERIC(p,s) coefficients for precision 1–18 and scales -1000 to 1000; wide/special/domain values retain binary fallback | Boundary/negative/NULL/decimal-scale/date cases round-trip exactly; inspect physical widths and Velox decoding at transitions. |
| F07 | Column-block NULL bitmap and native Velox NULL support; colstore + vexd | NULL bitmaps and custom evaluator semantics | All-NULL/mixed/empty columns, filters, aggregates and joins agree with PG using real Velox vectors. |
| F08 | Multicore execution via vexd thread pool plus PG parallel-worker quotas; vexd + B8 | Separate requests have workers; each query serial | One large query uses multiple Velox drivers; simultaneous PG/Velox work cannot exceed configured combined worker limits. |
| F09 | Vectorization and SIMD using Velox + xsimd; Velox | Actual Velox/xsimd AVX2 operator execution with tested scalar/reference equivalence; broad CPU dispatch/performance acceptance remains open | Execute selected operators in Velox with verified SIMD build/dispatch and scalar-equivalent boundary/NULL results. |
| F10 | Dictionary/RLE/constant vectors compute while encoded; defer decompression to the last stage; colstore + Velox | Storage RLE/Zstd decoded before operators | Instrument eligible paths to show encoded vectors reaching operators and delayed materialization; match PG results for each encoding. |
| F11 | Hash and sort spill to a restricted directory; Velox spill + B8 | Real Velox aggregation spill verifies 5,366,390 bytes, byte limits, cancellation and cleanup; forced join/sort spill and crash cleanup remain unverified | Force hash join/aggregation and sort spills under low memory, verify directory/byte limits, correct results and cleanup on success/cancel/crash. |
| F12 | Window functions via Velox Window operator; vexd | Some protocol-only custom window operations | SQL windows with partitions, ordering, ties, NULLs and frames translate to Velox and match PG. |
| F13 | B2 detects identical subtrees, computes once and supports multiple readers; B2 + vexd | No engine subtree reuse | Repeated expensive deterministic subtree has a single instrumented execution and multiple consumers; volatile expressions preserve semantics. |
| F14 | Segments → row groups → column blocks; indexed columns stored together; colstore | Multicolumn segments, a byte-bounded decoded LRU and scan-owned attribute masks exist; lazy block decode, direct vectors and required row-group/indexed-column layout remain open | Inspect multi-row-group file metadata and indexed-column co-location, validate bounds/checksums and scan across groups. |
| F15 | Every column block has min/max and NULL count; optional Bloom skipping; colstore | Validated integer/NULL proofs prune logical row reconstruction in approved aggregate scans with actual EXPLAIN counters; eager decoding, cold I/O skipping, costing and Bloom filters remain open | Predicate queries demonstrably skip nonmatching blocks, retain NULL correctness and avoid false negatives; test optional Bloom if enabled. |
| F16 | Value-list bitmap and bit-slice indexes using Roaring; colstore | Pending; PG bitmap scans are different | Build/use both index kinds, inspect planner choice and Roaring data, compare equality/range/NULL results before and after writes/merge. |
| F17 | Join index pre-materializes matching positions along foreign keys; colstore | Pending | Build FK join index, demonstrate use and correct transactional maintenance under insert/update/delete/constraint changes. |
| F18 | `cluster_key` and ordered planner path for aggregation; colstore + B1 | Pending for required colstore path | Load unsorted input, verify cluster order and planner-advertised ordering; ordered aggregate matches PG without unnecessary sorting. |
| F19 | Simplify grouping from primary-key/unique-constraint functional dependencies; B2 | Only native PG optimizations | Eligible grouping translates with redundant keys removed; NULL/partial/invalid uniqueness cases are not simplified incorrectly. |
| F20 | INSERT/UPDATE/DELETE/MERGE via hot heap + delete vectors + merge worker; colstore | Tested native directory DML includes all four MERGE actions, RETURNING, cascade/trigger behavior and HOT/index crash recovery; required hot-row/delete-vector/merge architecture absent | Preserve tested SQL/MVCC behavior after introducing hot/deletion/merge structures and compaction; complete Docker acceptance remains required. |
| F21 | Single INSERT to hot heap; INSERT..SELECT, CTAS and COPY write segments in batches; colstore | Single writes and COPY segment batches exist, architecture differs | Inspect hot-row placement and bulk segment batching for all three bulk forms; rollback/interruption leaves no visible partial data. |
| F22 | Background compactor merges small segments, applies delete vectors and reorders; colstore | Pending; no obsolete-segment GC | Force merges with active old snapshots and deletions, prove row/checksum equality and reclaim only unreferenced safe storage. |
| F23 | Shared scan scheduler lets concurrent queries share one physical scan; vexd | Pending | Two overlapping scans return independent correct results while instrumented physical reads show shared scan work; cancel one safely. |
| F24 | Independent vexd starts on demand and restarts after crash; vexd + pvbridge | The actual Velox daemon is started eagerly and passes owned-process crash/restart plus bounded queue/connect behavior; first-query startup remains absent | No daemon before first eligible query; first query starts actual Velox daemon; forced crash restarts with bounded behavior and explicit in-flight error handling. |
| F25 | Commit, rollback and subtransactions notify engine; single PG snapshot; B6 | PG scans visible tuples for stateless requests; full coordinator absent | Snapshot includes xmin/xmax/active XIDs, repeatable-read visibility agrees across heap/segments, and savepoint/abort/commit clean engine state. |
| F26 | DDL synchronization via TableAM callbacks and event triggers; B7 | Some transactional catalog/default/drop support | Create/alter/drop/truncate, rollback and concurrent DDL keep schemas/catalogs/engine handles consistent; required triggers are exercised. |
| F27 | Hybrid join feeds PG subplan results as Arrow batches into vexd; B5 | PG can join both AMs; engine join protocol is separate | EXPLAIN and counters show PG row-side subtree feeding ArrowSource into a Velox join with colstore; bounded streaming/cancel tested. |
| F28 | ANALYZE sampling callback; autovacuum ANALYZE covers column tables; colstore | Two actual autovacuum ANALYZE runs verify logical typed samples, NULL/distinct/MCV/histograms and automatic refresh with zero manual calls; broader distributions and costed selection remain open | Manual and autovacuum-triggered ANALYZE update representative statistics; planner estimates react; sampling remains snapshot-correct. |
| F29 | `pvx_sync_table(src,dst)` uses internal logical-decoding subscription; pvx-sync | Pending; colstore logical decoding unsupported | Initial snapshot plus ongoing insert/update/delete replicate transactionally to destination, resume from durable LSN after restart without duplicates/loss. |
| F30 | Resource groups control concurrency, memory, priority and queueing; B8 | Bounded frames/workers/memory/deadlines, configurable listen backlog and interruptible EAGAIN retries; coordinated groups/fairness/priority remain absent | Overload two groups, observe admission/queue/priority policy, bounded memory and cancellation, with all tickets/resources released. |
| F31 | `CREATE TABLE ... CLONE` shares immutable segments with reference counts; colstore | Pending | Clone without copying payload bytes, independently update/drop source/clone and verify MVCC isolation and last-reference reclamation. |
| F32 | postgres_fdw and file_fdw; Parquet external tables read through vexd; PG + vexd | Bundled FDWs; client Parquet import only | Query configured PostgreSQL/file foreign tables and an unimported Parquet external table through actual vexd scan; types/pushdown/errors match specification. |
| F33 | pgBackRest + segment archive; PITR trims segments by transaction ID; ops | Actual encrypted pgBackRest full/differential backup, later WAL replay, archive reads and native scheduler pass; selected PITR/trim/retention and complete Docker acceptance remain open | Back up, write/merge/delete, restore to two chosen transaction boundaries and validate exact rows/checksums and segment catalog/archive reachability. |
| F34 | Streaming replication + Patroni; standby fetches segments from archive; ops | Native replication capability, no validated deployment | Stream WAL to standby, remove local segments, verify archive fetch, promote via Patroni and compare committed rows/checksums after failure. |
| F35 | MPP uses node-to-node Arrow Flight exchange and vexd cluster mode; vexd | Pending | Run three nodes with distributed scan/join/aggregate, prove network exchanges and equal results; report TPC-H scaling and node-loss behavior. |
| F36 | Roles, RLS, pgaudit, TLS, SCRAM and AES-256-GCM segment encryption; security | Actual native supervisor TLS/SCRAM, pgAudit, private mounted-key copies, restricted monitor roles and encrypted columns pass; complete image and online key rotation remain open | Authorized/denied/RLS cases, SCRAM/TLS connections, retained audit records, encrypted segment/archive recovery and tamper rejection all pass. |
| F37 | Prometheus metrics + alert rules + OpenTelemetry tracing; ops | Actual source-built Prometheus/exporter, authenticated TLS, persisted TSDB restart and outage rules pass; DUGRES operator metrics and OpenTelemetry spans remain absent | Real metrics scrape and alert firing; a SQL request produces linked bridge/engine/storage spans received by the collector. |
| F38 | JDBC, .NET, libpq-family, ADBC; first-party libpq-based ODBC; drivers | Tested libpq/ODBC and Python Flight subsets, actual pgx 17 groups, patched Node 20 groups and ECPG; other named drivers/full conformance remain unrun | Build/acquire named clients, run parameter/type/transaction/error suites for each, and verify ADBC ↔ Flight SQL interoperability and documented ODBC scope. |
| F39 | psql command line with libedit; PG | Source world build config chooses libedit | Interactive editing/history and scripted query/error handling work; linkage inspection confirms libedit and no readline. |
| F40 | ECPG embedded SQL; PG | Actual ECPG preprocess/compile/link/run verifies parameters, cursors, typed values, SCRAM and transaction rollback with offload disabled | Preprocess/compile/link/run an embedded-SQL program accessing heap and colstore with parameters and transaction rollback. |
| F41 | PL/pgSQL procedures/functions/triggers can access column tables; PG | Ten native groups compare heap/encrypted-column functions, cursors, dynamic SQL, row/statement triggers, transition tables, MERGE, exceptions, cascades and procedure transaction control | Broader compatibility and authoritative Docker execution remain required; native scope is documented in stored-programs.md. |
| F42 | `pg_catalog`, `information_schema` cover colstore; `pvx_*` statistics views; colstore | PG catalogs plus private segment/status functions | Catalog queries expose accurate columns/types/AM/statistics/ownership; required public views exist and enforce privilege boundaries. |
| F43 | COPY plus parallel CSV/Parquet `pvx-load`; loader | COPY and atomic Python loader; no parallel coordinator | Parallel load both formats with bounded memory, valid conversions and accurate totals; injected worker failure rolls back or resumes under documented atomicity. |
| F44 | pgAdmin as compose service; ops | Pending | Start console with compose, connect using configured credentials, inspect/query heap and colstore and verify service health. |

## Cross-cutting constraints and release acceptance

### Source and dependency constraints

All named non-excluded upstreams must have local source worktrees, including
runtime services, client projects and build/test tools. A checkout must be
readable without on-demand network blob retrieval; required submodules must
exist at the superproject's recorded revisions. A Git LFS pointer or absent
vendored source is not the referenced source content. Record explicit failures
and remaining bytes/components rather than counting those entries as acquired.

Anonymous public HTTPS Git is the authorized source-access path. Disable
credential helpers, tokens, interactive prompts and inherited account-specific
Git configuration for acquisition and submodule fetches. Do not query GitHub
account connectors, authenticated repository lists, personal emails or account
identity to complete this work. Read-only public-source access needs no account
lookup. Keep private URLs and credentials out of logs.

Resolve a compatible Velox dependency closure from the selected source tree,
not 59 unrelated current HEADs. Every setup-script download, submodule,
FetchContent source, vcpkg port and vendored dependency must be immutable and
represented in acquisition/SBOM evidence. Version pinning is necessary but does
not establish ABI compatibility, permissive licensing or product integration.

### Excluded components

The map explicitly excludes PostGIS, repmgr, Barman, netdata, psqlODBC,
Psycopg, Citus, Citus columnar, Hydra columnar, storage_engine, MinIO, Grafana,
Metabase, ParadeDB pg_analytics, LZO, sysbench, HammerDB, SQLsmith, readline
and ICU. It also expressly says not to introduce RocksDB. These exclusions
apply even if an optional upstream setup script would normally download one.
Do not replace pg8000 with excluded Psycopg or first-party ODBC with psqlODBC.
Use libc collations and libedit as specified. This inventory repeats the
user's exclusion decisions; it is not an independent legal classification of
each project.

### License and distribution constraints

The map's allowlist includes MIT, BSD-2-Clause, BSD-3-Clause, Apache-2.0, ISC,
PostgreSQL, BSL-1.0, Zlib, 0BSD, Unlicense and CC0-1.0, plus a narrowly applied
GCC runtime exception. Its quality section also explicitly calls for the LLVM
exception for sanitizer tooling, while the current checker does not admit that
exception. This inconsistency needs an explicit scoped policy resolution;
silently relabeling LLVM as plain Apache-2.0 is invalid.

GPL/LGPL/AGPL, SSPL, BUSL and unknown findings must fail the distribution gate.
Dual-license choices must be recorded against exact source content; use BSD
for Zstd and only the LZ4 library. Unverified manifest labels are not scanner
results. Source, package and bundled-wheel notices must all be retained.
DuckDB belongs only in test images and must not be copied into the runtime.

The chosen Ubuntu runtime includes glibc and other GPL/LGPL packages, which
conflict with the map's strict whole-image policy. The GCC runtime exception
does not exempt glibc or arbitrary OS packages. A passing first-party source
gate cannot remove this blocker. Current `runtime` depends on source audit
and tests, but strict `release-check` is a separate target: the map requires
the distributable image itself to depend on successful required audit gates.
Do not claim a permissive-only approved release while that gate fails or is
not exercised.

### Build, deployment and lifecycle constraints

* All authoritative builds, tests and scans run in Docker; the host requires
  Docker only. Host-native experiments may assist development but do not
  replace Docker acceptance.
* Preserve the map's toolchain, Velox, PostgreSQL, extension, first-party,
  test, SBOM, runtime and pooler stages. Final runtime construction must depend
  on successful tests and required license/SBOM scans. Pin base-image digest,
  source commits/archive hashes and all service images; floating compose tags
  in the illustrative map are not acceptable immutable release inputs.
* PostgreSQL config requires OpenSSL, LZ4, Zstd, libxml and libedit, and disables
  ICU/zlib as specified. Disabling PostgreSQL zlib does not prove zlib is absent
  from every other enabled dependency.
* Compose must include database, pooler, Flight gateway, exporter, Prometheus,
  OpenTelemetry and pgAdmin; the HA profile adds Patroni and etcd. pgwatch and
  backup scheduling must have explicit deployment/configuration too.
* Required endpoints are PostgreSQL 5432, pooler 6432, Flight SQL 8815,
  Prometheus 9090, OpenTelemetry 4317 and pgAdmin 5050, with appropriate local
  binding, credentials and TLS configuration. An exposed port is not evidence
  that its service works.
* Required persistent storage includes PG data/segments, the sealed-segment
  archive and the pgBackRest repository. Restore and standby paths must fetch
  missing segments from the archive. Retain encryption keys with backups.
* Required processes include PG/backend workers, colstore compactor and
  archiver, sync worker, on-demand/restarting vexd, Flight gateway, pooler,
  scheduled backup and HA services. An empty service definition is incomplete.
* Required preload/configuration covers bridge, colstore, pg_stat_statements,
  pgaudit and pg_cron, plus daemon path, degree of parallelism, engine memory,
  spill/archive directories, row-group size, compactor interval, segment-key
  file and default resource group. Existing `dugres` names may implement the
  interfaces, but all behaviors need observable settings.
* Windows `start.bat` must check Docker Desktop, initialize environment/secret
  files and build/start compose; `stop.bat` stops compose. Demonstrate a fresh
  start and a restart with persistent data. No new product version is needed
  to perform or document this work.

### Required test/release gates

| Gate from map | Concrete retained evidence | Initial gap |
| --- | --- | --- |
| Every commit: compile, GoogleTest, pgTAP, sqllogictest | Docker logs and machine-readable test results for all four | Custom tests exist; named frameworks are not all run. |
| PG native vs vexd/Velox vs DuckDB row-by-row differential SQL | Same inputs/queries, explicit NULL/order/numeric comparison policy, failure on any disagreement | Existing script only covers custom SUM/COUNT vs PG; neither Velox nor DuckDB is the third engine. |
| Crash injection at every segment-write, merge and archive step | Named injection points, forced process kills, recovery plus exact row counts/checksums | Repair/restart tests do not cover every commit/publication/power-loss window; merge is absent. |
| Nightly SQLancer and AFL++ | Reproducible seeds, corpus, coverage, duration and minimized crashes | Jobs/harnesses absent. |
| Nightly ASan, UBSan and TSan | Separate configurations and complete clean logs | Optional address/undefined flags alone do not establish all three full runs. |
| TPC-H SF1 build test; TPC-H SF10 performance regression | All 22 results correct, retained baseline/hardware/settings, merge blocked above 5% degradation | No complete correctness or performance gate is established. |
| SBOM/license gate every build | Syft + actual ScanCode source and full selected-runtime dependency evidence; nonzero failure prevents approved image | Current source changes and strict whole-runtime scope are not approved. |
| Weekly pgBackRest restore | Backup identity, restore target, exact row counts/checksums and archive/key reachability | Not configured or demonstrated. |

The map's milestones remain cumulative acceptance targets: supply-chain image;
read-only colstore; Velox scan/filter/project/aggregate with correct and faster
TPC-H Q1/Q6; all 22 TPC-H queries; DML/MVCC/compaction/custom-WAL recovery;
hybrid transactions/DDL/sync; optimizer/index improvements without benchmark
regression; operations/PITR/HA; security/drivers; three-node MPP scaling; and
ongoing fuzz/differential/performance hardening. Its own estimate is roughly
60–90 person-months. The user's 24-hour work window authorizes sustained work;
it does not turn unrun tests or missing implementations into completed items.
Report measured progress and unresolved requirements at that boundary, without
inventing another release number or reclassifying required components as
optional.

## Audit corrections to carry into acquisition and implementation

1. Add libedit to the named source manifest and acquire its actual source.
2. Replace no-checkout-only success with verified local worktree/source-file
   evidence; recursively acquire required submodules. Do not reuse the stale
   hard-coded count of 59 as a completeness assertion.
3. Reconcile PostgreSQL source acquisition with its actual source-built major
   and tarball checksum; keep reference-only heads clearly labeled.
4. Acquire a compatible full Velox dependency closure and make actual production
   `vexd` use Velox. Cloning Velox is only the first of those steps.
5. Inventory additional protobuf-c, Python, instrumentation and driver-manager
   sources introduced by the chosen implementation.
6. Preserve every required operations/client/build/test project in the source
   inventory even when it has no product-runtime packaging role.
7. Keep license findings, source-acquisition results, compile logs, integration
   tests and full feature acceptance in separate reports. Never infer one from
   another.

## Native integration checkpoint

* Arrow IPC, Parquet, Flight and Flight SQL are compiled from verified upstream
  source and pass native C++ acceptance. The recorded Velox runtime passes with
  those source-built libraries selected; later daemon relinks retain their own
  hashes and complete native checkpoints.
  Separate Python client fixtures retain their own locked wheel runtime.
* Six required PostgreSQL extensions are source-built and pass 14 real pgTAP
  assertions, including pg_cron's running background worker and pgAudit logs.
* Source-built PgBouncer, libevent, and c-ares pass SCRAM acceptance/rejection,
  TLS, transaction pooling, concurrency, and prepared-statement integration.
* The real postgres_exporter is built from its pinned source with the verified
  Go toolchain and upstream module checksums. A disposable PostgreSQL 18 test
  verifies SCRAM authentication as a `pg_monitor` role, real database statistics
  after a 111-row workload, `pg_up=1`, validated endpoint TLS, and HTTP basic
  authentication acceptance/rejection. Actual source-built Prometheus with both
  upstream interfaces also passes authenticated scraping, persisted TSDB restart,
  outage alerts/recovery and secured-launcher tests. The same-image overlay wires
  monitoring; DUGRES operator metrics, full Docker operation and license approval
  remain incomplete.
* Source-built pgBackRest and libxml2 pass encrypted full backup, archived WAL
  replay of later inserts/updates/deletes, and exact heap/column checksum
  comparison after restore. Removing primary column payloads proves reads from
  the retained encrypted archive. Both tables recover 1,489 rows. The archive
  and segment key remain external prerequisites; operational packaging and
  scheduled restore coverage are incomplete.
* The real Velox core and DUGRES daemon are source-built and linked. Eight
  native CTest groups, seven source-built GoogleTest cases and all 44
  PostgreSQL/Velox/DuckDB comparisons pass. Forced hash aggregation spill writes
  5,366,390 actual bytes; byte limits, cancellation and private-directory cleanup
  pass. The combined PostgreSQL SQL/MVCC/storage/88-aggregate/ODBC/restart pipeline
  passes with the real backend. Complete Docker and release approval remain open.
* Actual ECPG preprocessing, C compilation, libecpg execution, prepared
  parameters, int64 boundaries, NULL indicators, heap/column cursors and
  savepoint/full rollback pass with a non-superuser SCRAM role. All five online
  Flight SQL/CSV/Parquet cases pass in that private role fixture. That client
  fixture disables automatic offloading; the separate kernel pipeline above
  verifies Velox execution.
* Real source-built pgx passes 17 non-superuser TLS/SCRAM, typed binary result,
  COPY, savepoint/rollback, cancellation and encrypted-restart checks. Its client
  is retained for the Docker test stage and excluded from the runtime programs;
  the complete image has not been built or tested.
* Acquired node-postgres sources plus a separately recorded downstream patch
  pass 20 scoped native groups and 78 acquired protocol assertions. Real binary
  corruption observed in the unmodified client is fixed. A retained reproduction
  locates a current timeout in cancellation-only connection teardown before
  portal execution. The corrected fixture passes 20 complete client workloads,
  including exact binary bytes, prepared format transitions, buffer retention
  and suspended portals. The much earlier overwritten timeout retains its
  unknown historical cause. The client bundle is only a build/test input;
  complete image execution and broad conformance remain open.
* Encrypted stored-program checks pass ten groups against the HOT-fixed
  access method. Eleven HOT/index groups additionally verify root TIDs, old
  snapshots, uniqueness, pruning, concurrent last-index removal and actual WAL
  redo after immediate shutdown. Targeted storage/DATE/MVCC/recovery regressions
  pass with that kernel. These later fixtures disable automatic offloading and
  do not imply a rerun of every earlier Velox test.
* Exact decimal coefficients now narrow base NUMERIC(p,s) with precision 1–18
  across scales -1000 through 1000. Nine native groups verify exact text and
  binary values, widths, rounding, old binary payloads, fallback, corruption,
  indexed DML, typmod-change rejection and encrypted restart. The combined decimal/HOT kernel additionally
  passes the full PostgreSQL/real-Velox pipeline with source-built Arrow, eight
  CTests and seven GoogleTests. The earlier 44 three-engine cases were not rerun.
* Real autovacuum ANALYZE samples the logical column values, including compact
  DATE/decimal storage. Six native groups verify NULL/distinct/MCV/histogram
  values, independent input bounds and a second automatic refresh after updates.
  Manual ANALYZE count remains zero; both actual workers appear in the log.
  This does not establish statistics-sensitive Velox costing.
* The required OpenSSL source is pinned to 3.5.7, with all 5,818 root files
  acquired and durably archived. Its optional interoperability/fuzz submodules
  remain incomplete. Native TLS tests use the system OpenSSL 3.5.7 library.

* The latest accepted unified profile is
  `reports/full-native-mvp-pending2/checkpoint.json`, with extension SHA-256
  `7e48170872dbc804aaf474bc1f2425d636b91b762b4cbb93b285924c7d5b8003`
  and real daemon SHA-256
  `b945e4613bf5936617ac920855ecbc56c57e257f0a451c4aa75a879cd9bb0f1b`.
  All six fixed native stages pass, including a fresh 44-case comparison,
  actual ECPG/Flight, operations and both retained driver clients. Nine native
  input hashes and an expanded source inventory bind the evidence; stale
  source, binary or client-bundle manifests are rejected. This checkpoint
  remains explicitly native, and newer development changes require another
  matching complete run.

Evidence remains under `reports/components` and the dependency acquisition
manifest. These component tests do not satisfy the full feature, image, license,
backup, HA, performance, or crash-recovery gates above.

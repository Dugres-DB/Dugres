# Source-built engine image

The Docker recipe now acquires the immutable Arrow, Velox, and six PostgreSQL
extension source pins before compilation. It builds shared Arrow C++ IPC,
Parquet, Flight, and Flight SQL libraries from the Arrow checkout. The Python
client environment remains a separate hash-locked binary distribution; it is
not used as the C++ worker's Arrow installation.
The worker locates its Arrow libraries through its ELF runtime path. The global
library path does not include that prefix, so the Python clients can retain
their matching wheel libraries in their separate processes.

Arrow and DUGRES use the same Ubuntu system shared protobuf and gRPC libraries.
The Arrow profile explicitly disables static output, avoiding private static
dependency imports that can conflict with Velox's bundled dependency targets.
Velox uses the verified patch manifest and the actual core execution profile.
The worker cannot build through a reference-evaluator fallback.

The build stage also compiles pgAudit, pgvector, HypoPG, pg_cron, pg_partman,
and pgTAP from their source pins. It builds PgBouncer, libevent, c-ares,
pgBackRest, libxml2, postgres_exporter and Prometheus from acquired sources in the same
Ubuntu toolchain. These programs are included in the runtime library closure;
the exporter and Prometheus are static Go executables. Prometheus includes both
upstream web applications and the full upstream discovery dependency graph;
its transitive-license conflicts remain an open gate. No native development binary is copied
into the image. The test stage runs the DUGRES native checks
and the extension tests with their required preload configuration. Runtime
libraries are collected from the actual linked executables and extension
modules in the same Ubuntu build, with package copyright files retained.
The runtime includes the source-built Arrow prefix and these libraries.
The closure inspection explicitly covers every packaged Arrow shared library,
including Flight SQL, and the PostgreSQL server, client, dump, and base-backup
tools. This includes libraries that the worker's linker may omit when it does
not call their APIs. The report identifies each inspected binary and whether
each dependency comes from the runtime OS, a retained prefix, or a copied file.

The acquisition stage also fetches the immutable pgx source pin. While the
Prometheus build's private Go SDK and checked official archive are available,
the build stage compiles the real pgx acceptance client using that source export
and verified public Go modules. Its executable stays in
`/build/client-tests/pgx/pgx_acceptance`, outside the operations work directory
removed at the end of compilation. `DUGRES_IMAGE_CLIENT_TEST_ROOT` controls this
build/test location. The final runtime copies only `/opt`, so the acceptance
client is absent from the runtime programs and their ELF dependency closure.
The test stage runs the client against a real disposable TLS/SCRAM PostgreSQL
cluster with heap and encrypted DUGRES column tables. It checks the retained
binary against its source-build and integration hashes before marking client
acceptance verified in `operations-build.json`. The separate native run passed
17 checks, including typed binary results, COPY, rollback, cancellation, DATE
storage widths, and encrypted restart persistence. This F38 subset keeps
automatic Velox offloading disabled; see [pgx acceptance](pgx-client.md).

The build also acquires `node-postgres` and compiles its actual TypeScript
protocol sources with the locked Node SDK and upstream dependency integrity
checks. An explicit downstream patch preserves binary result bytes; its hash
and changed-source hashes remain in the build evidence. The acceptance bundle
stays at `/build/client-tests/node/node-client-runtime.tar.gz` across operations
cleanup and is excluded from the final runtime. The test stage extracts this
bundle into a private fixture and runs the real Node client against TLS/SCRAM
PostgreSQL and encrypted column tables. Its manifest check requires matching
bundle hashes, every reported client check to pass, and explicit successful
binary-result acceptance in both build and integration reports. Neither this
wiring nor the native verifier run establishes a completed Docker image.
The patched native bundle passes 19 checks, including exact arbitrary binary
bytes, prepared-result format transitions, real suspended-portal continuation,
cancellation and encrypted restart persistence. The unchanged upstream parser
and serializer tests also pass all 78 assertions. The earlier unpatched binary
failure is retained separately in the evidence; the patch is required for this
tested path. `reports/components/image-node-verifier-review.json` records the
native manifest verifier and its rejection of mismatched or failed evidence.

The optional `build_ca` secret remains available to anonymous Git fetches as a
TLS trust-store path. Authentication tokens, inherited Git configuration, and
interactive authentication helpers are still removed from those fetches.

Use a machine with sufficient build memory and disk space for the complete
source trees, dependency builds, intermediate layers, test binaries, and audit
tools. `BUILD_JOBS` defaults to one because some Velox template compilations
consume several GiB each. The current Velox core profile requires AVX2 CPU
instructions. For example, to run the image build's native test stage:

```sh
docker build --target test --build-arg BUILD_JOBS=1 --progress=plain .
```

`tools/dependencies/build_arrow.sh verify` checks the actual Arrow checkout
against its immutable pin. `configure` configures a source build; `build`
compiles and installs it, recording shared-library hashes. Verification alone
does not claim a completed build. Arrow's upstream test datasets are reported
independently from the source files used by this profile; the Docker acquisition
stage still attempts their recursive pinned acquisition.

The new complete Docker build has not been run in the current disk-limited
environment. Native Arrow/Velox work and component tests are separate evidence.
The recipe still needs a full Ubuntu build, linked/runtime checks, image smoke
tests, and source/runtime license approval. Ubuntu package versions are not yet
locked to a repository snapshot. The existing strict license targets remain in
place and have not been waived. This change does not publish a registry image
or establish a pull/start time.

The operations test target exercises the packaged binaries and the installed
`dugres-service` launcher against disposable PostgreSQL clusters. See
[operations image wiring](operations-image.md) and
[service configuration](service-launchers.md). HA, OpenTelemetry,
pgwatch, and the other required deployment services still need their own
implementation and deployment evidence. Native operations tests do not
establish a complete deployed topology or a completed image build.

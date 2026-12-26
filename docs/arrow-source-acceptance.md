# Source-built Arrow acceptance

`tools/dependencies/build_arrow.sh` compiles the locked Apache Arrow root and
installs shared IPC, Parquet, Flight and Flight SQL libraries. The native
prerequisites use the checksum-locked packages described in
[the native build instructions](../tools/dependencies/ARROW_NATIVE_BUILD.md).
Their package provenance remains separate from the Arrow source build.

Run the actual C++ bridge acceptance against that installation:

```sh
source /workspace/scratch/native-env.sh
python3 test/arrow_source_acceptance.py \
  --arrow-prefix /workspace/scratch/dugres-arrow-source \
  --prerequisite-prefix /dev/shm/dugres-arrow-native/usr \
  --build-dir /dev/shm/dugres-arrow-source-acceptance
```

The helper verifies the immutable Arrow pin and each installed library's hash
against `reports/components/arrow-source-build.json`. It configures the product
with Velox disabled solely to build `arrow_bridge_tests`; it does not build or
run the isolated reference evaluator. It checks `ldd` output before executing
the test, requiring all four installed Arrow libraries and one shared native
protobuf/gRPC installation. A user-installed CMake runtime can be selected
with `--toolchain-prefix`; this defaults to `DUGRES_NATIVE_ROOT` when set.

The test covers exact nested types, NULL and empty lists, 38-digit decimals,
malformed input, real IPC and Parquet files, real loopback gRPC Flight transport,
and upstream Flight SQL statement encoding, dispatch and ticket-based DoGet.
Its Flight servers serve typed protocol fixtures. Database queries,
authentication, TLS and driver conformance have separate integration tests.

The helper writes `arrow-source-acceptance.json` and configuration, compilation,
dependency and CTest logs in the reports directory. Its report records loaded
library paths and hashes, rather than treating a matching version number as
proof of which binary executed. Shared-library settings apply only to the
native commands; Python client processes should keep their own wheel runtime.

The preserved real Velox daemon can also be tested with these matching Arrow
shared libraries without changing its bytes or its baseline checkpoint. That
is runtime compatibility evidence, not a new compilation or relink. Its
original build provenance remains the recorded Velox build. A separate full
native regression must verify that runtime selection before claiming the SQL
bridge, MVCC, recovery, concurrency and spill behavior passed with it.

`reports/components/velox-source-arrow-acceptance.json` records that completed
native regression, including the unchanged daemon hash and the actual loaded
Arrow, protobuf and gRPC libraries. Its underlying results are retained in
`reports/native-source-arrow-full/`: eight CTests, seven GoogleTest cases,
fourteen upstream-extension assertions, SQL and column access tests,
concurrent MVCC and tuple-lock retries, archive/WAL repair and authenticated
segment recovery, 88 differential aggregate arrays, protocol failures and
cancellation, online ODBC, and database restart. The Python client suite runs
21 tests, with 16 passing and five separately enabled live tests skipped; the 65 CI
unit tests do not constitute license approval.

The first pipeline attempt used the host's incompatible `libpq` for the native
PostgreSQL client. Its failed log is retained. The successful rerun explicitly
adds the built PostgreSQL prefix's `lib` directory alongside the source Arrow,
native prerequisites, native Boost and CMake runtime library directories. All
SQL sessions and disposable servers finish before cleanup. The four large
Velox test executables restored for CTest are then removed from temporary
storage; their hashes are recorded and the durable build checkpoint is kept.

Native source compilation and acceptance do not establish a completed Docker
image, image startup or pull time, full upstream test-suite conformance,
recursive acquisition of the optional test datasets, or license approval.

# Native Apache Arrow source build

`build_arrow.sh` verifies the locked Arrow Git root, including every tracked
file's blob hash and executable mode, before configuring its C++ sources.
The two upstream test-dataset gitlinks are reported separately. They are not
used by this profile, which disables upstream Arrow tests; this is not a claim
that their recursive acquisition is complete.

The profile builds real shared Arrow IPC, Parquet, Flight, and Flight SQL
libraries. It uses one shared protobuf/gRPC installation throughout the process.
Compute's optional public kernels, CSV, JSON, datasets, cloud filesystems,
allocators, and upstream benchmark/test programs remain disabled. Core casts
and other Arrow internals can still be compiled as dependencies of these
selected libraries.

For the unprivileged Debian 13 development environment, the native bootstrap
extracts the SHA-256-locked `.deb` files into a user-owned prefix. It does not
install system packages or claim those prerequisite libraries were built from
source. Matching compression runtime packages accompany their development
headers, so the shared profile does not silently select incomplete static
archives. Boost supplies the headers required by Thrift, and Flight's actual
configuration requires gflags. The SIMD profile uses xsimd and its xtl headers.
LZ4's private link dependency requires the matching xxHash development and
runtime packages too. `LIBRARY_PATH` in the generated environment supplies the
native prefix to the compiler driver when upstream metadata emits `-lxxhash`;
`LD_LIBRARY_PATH` alone controls runtime loading and cannot resolve that link.

```sh
source /workspace/scratch/native-env.sh
python3 tools/dependencies/bootstrap_arrow_native.py \
  --env-file /workspace/scratch/arrow-source-native-env.sh \
  --report reports/components/arrow-native-prerequisites.json
source /workspace/scratch/arrow-source-native-env.sh
export DUGRES_ARROW_WORK_DIR=/dev/shm/dugres-arrow-source-build
export DUGRES_ARROW_PREFIX=/workspace/scratch/dugres-arrow-source
DUGRES_BUILD_JOBS=1 tools/dependencies/build_arrow.sh build
```

Long native builds can preserve completed Ninja outputs in a durable archive:

```sh
python3 tools/dependencies/checkpoint_velox_build.py \
  --work-dir "$DUGRES_ARROW_WORK_DIR" \
  --output /workspace/scratch/arrow-source-build-checkpoint.tar.gz
```

Restore the archive into the same absolute work directory with GNU tar, for
example `tar -xzf /workspace/scratch/arrow-source-build-checkpoint.tar.gz -C
"$DUGRES_ARROW_WORK_DIR"`. The archive records exact nanosecond PAX timestamps;
GNU tar retains them along with `.ninja_deps` and `.ninja_log`, allowing Ninja
to reuse completed objects. Python's `tarfile.extractall()` converts those
timestamps to floating point and can trigger unnecessary rebuilds. Verify the
archive SHA-256 against its sidecar before restoration. Restore the locked
source checkout and native prerequisite prefix separately.

Native development pkg-config and CMake files sometimes contain absolute
`/usr` paths. The bootstrap relocates only its extracted metadata copies and
records which files changed. The Arrow helper passes `CMAKE_PREFIX_PATH`
explicitly as a CMake list; an exported semicolon-separated list alone is not a
valid Unix environment search path.

Runtime C++ checks must include the source-built prefix's `lib` directory and
the native prerequisite library directory in `LD_LIBRARY_PATH`. Scope these
settings to the C++ worker and native tests. The separate Python client wheel
environment retains its own matching Arrow libraries.

Source verification, compilation, runtime tests, Docker packaging, and license
approval are separate evidence. `arrow-source-build.json` records compiled
library hashes only after installation. Source compilation and scoped native runtime acceptance have passed; see
[the acceptance evidence](../../docs/arrow-source-acceptance.md). The complete
Docker and licensing gates remain open.

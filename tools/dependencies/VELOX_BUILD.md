# Actual Velox build

`build_velox.sh` compiles the acquired Velox commit recorded in
`velox-build.lock.json`. It verifies the checkout commit, archives that exact
commit into a separate build source directory, verifies and applies the listed
patches in order, and configures the DUGRES project with Velox as a CMake
subproject. The acquired source checkout is preserved. There is no substitute
implementation when Velox is enabled.

The default `core` profile includes actual execution, expressions, aggregates,
Presto scalar and window functions, hash joins, sorting and spill. Apache Arrow
C++ supplies Parquet, IPC, Flight and Flight SQL outside the Velox Hive connector;
Arrow C Data passes batches to Velox. Set `DUGRES_ARROW_ROOT` and
`DUGRES_ARROW_SOURCE_ROOT` to the real, matching Arrow installation and source.
The optional `dwio` profile additionally enables Velox's native Hive/Parquet
connector and requires the FBThrift dependency stack and static Arrow libraries.

```sh
export DUGRES_VELOX_CHECKOUT=/path/to/acquired/velox
export DUGRES_VELOX_WORK_DIR=/path/to/build-scratch
export DUGRES_ARROW_ROOT=/path/to/arrow-install
export DUGRES_ARROW_SOURCE_ROOT=/path/to/matching/arrow-source
tools/dependencies/build_velox.sh build
```

`prepare` only creates the verified patched source tree. `configure` generates
the actual build. `build` builds target `velox`; use `DUGRES_VELOX_TARGET` to build
a DUGRES worker or test target after integration. `DUGRES_BUILD_JOBS` defaults to
one. The monolithic upstream target can otherwise compile multiple large
aggregation files together and exceed an 8 GiB build environment. Compiler temporary files
stay inside the selected build scratch directory. No package manager or system
configuration is changed by this script.

The initial cache in `velox.cmake` retains execution and disables upstream tests,
test utilities, DuckDB, GPU and cloud SDKs, Spark, Iceberg, geospatial functions,
remote RPC, and ICU. Required OS headers and tools must already be installed or
available through `CMAKE_PREFIX_PATH` and `PATH`. The compatibility lock records
upstream archive SHA-256 values; CMake verifies each downloaded dependency.
Reference source acquisition pins are independent of these build compatibility
pins. This manifest does not claim completion of license or runtime audits.

The patches are bound to the exact Velox commit. ICU is required unconditionally
by upstream configuration only to enable RE2's optional ICU mode. The patch
turns that discovery and mode off; RE2 uses its actual built-in Unicode tables.
Velox string functions use its bundled utf8proc. SQL collation behavior remains
subject to DUGRES's explicit PostgreSQL fallback. The other patches refresh the
upstream bundled Folly package-target patch and make remote RPC operators
optional, avoiding an unconditional FBThrift dependency in a local execution
build. External GPL liblzo and GEOS are not acquired or linked by this recipe.

For an unprivileged Debian 13 native development machine without the managed
package helper, `bootstrap_velox_native.py --env-file /path/to/native-env.sh`
restores the exact SHA-256 verified `.deb` contents to a user-owned prefix.
Source the generated environment after selecting the native CMake/protobuf
toolchain. It includes `M4` and `BISON_PKGDATADIR`, so flex and bison do not depend
on a system installation. These Debian prerequisites are development artifacts,
not Ubuntu release binaries. Folly's final target options explicitly retain
`-O1 -g0` because upstream appends its own optimization and debug flags.

On a temporary filesystem, run `checkpoint_velox_build.py` periodically when at
least the output archive size plus 256 MiB of durable free space is available.
It saves source and build metadata and only object/library outputs already
recorded in a captured Ninja log. Restore the archive to the identical work
directory, restore the native package prefix and Arrow source separately, then
resume the same build command. In-progress object outputs are omitted.

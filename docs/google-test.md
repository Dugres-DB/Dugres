# Source-built GoogleTest execution checks

Product test builds require the actual GoogleTest checkout pinned in
`tools/dependencies/sources.lock.json`. Set `DUGRES_GOOGLETEST_SOURCE_ROOT` if it
is not located at `/workspace/dependencies/googletest`. CMake verifies the local
Git root, exact commit, public upstream URL, clean and non-sparse checkout, and
every tracked file's bytes and executable mode before adding the framework.
It does not download or accept a system GoogleTest package as a substitute.

The framework is built from that source as static `gtest` and `gtest_main`
libraries. GoogleMock, framework samples, framework self-tests, installation,
and optional Abseil integration are disabled. These settings do not enable
Velox's separate upstream test suite or its DuckDB dependency.

`velox_tests` contains seven real GoogleTest cases covering the existing
substantive execution checks: scans/filter/project/aggregate, exact sums and
legacy protocol, joins, ordering and sets, nested lists, windows, and failure,
cancellation, and quota behavior. The existing assertions remain in place.
One CTest entry, `velox_execution`, runs the cases and writes the GoogleTest XML
report to `reports/components/gtest-velox.xml` under the CMake build directory.

The adjacent `googletest-source.json` records source verification only; its
`source_build_completed` field remains false because configuration alone is not
a framework build or test run. A completed build log and the actual GoogleTest
XML report provide those separate forms of evidence. The initial integration
verified all 261 tracked source files and rejected hidden source modifications
and missing files. The subsequent native build source-compiled both framework libraries and passed all seven cases. The retained XML at `reports/components/gtest-velox.xml` records zero failures; the complete native CTest run passes all eight groups.

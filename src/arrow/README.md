# Apache Arrow C++ integration

`dugres_arrow` converts PlanIR `RowBatch` values to real Apache Arrow
`RecordBatch` arrays and back. It uses Arrow IPC stream readers/writers, the
Parquet C++ reader/writer, and Flight `RecordBatchStream` directly.

Configure an installed Arrow C++ distribution with `CMAKE_PREFIX_PATH`, or
explicitly set `DUGRES_ARROW_ROOT` to an installation or a pyarrow distribution
directory containing its genuine C++ headers and shared libraries. Required
components are Arrow, Parquet, and Flight. This integration does not download
binaries or provide substitute implementations.

For a binary distribution that omits Flight SQL, set
`DUGRES_ARROW_SOURCE_ROOT` to the matching locked Apache Arrow source checkout.
The build compiles the actual upstream Flight SQL component and generates its
protobuf protocol with the configured protobuf compiler. Source and installed
Arrow versions must agree. Set `DUGRES_REQUIRE_FLIGHT_SQL=ON` to require this
component. The Flight SQL tests exercise its C++ client/server protocol against
the selected Arrow Flight binary.

`Field.children` describes LIST elements recursively. A LIST has exactly one
child field. This preserves element type, decimal scale, names, and nullability
even when every list is empty or NULL. Older PlanIR senders may omit children
when typed elements provide an unambiguous homogeneous schema. Otherwise the
conversion returns an error. Nesting is limited to 32 lists.

Supported scalar types are signed INT64, FLOAT64, UTF8, BOOL, and DECIMAL128
with precision at most 38 and scale from 0 through 18. Decimal values pass
through exact unscaled integers; conversion never uses floating point.
Unscaled decimal text must be canonical base 10. NULL values respect each
field's nullability. Row widths, element types, and decimal scales are checked.
Unsupported Arrow types return an explicit error.

Arrow field metadata carries the original recursive PlanIR fields because
Parquet can normalize LIST element names. On import, this metadata must agree
with the actual Arrow types, decimal scales, and nullability before the bridge
uses it. This preserves logical names without trusting metadata over arrays.

`arrow_bridge_tests` exercises conversion and malformed input, real IPC and
Parquet round trips, and a Flight client/server connection over loopback.
The selected Arrow C++ version and dependency origin are printed during
configuration. A pyarrow binary installation must be reported as a binary
dependency, separately from any Arrow components built from source.

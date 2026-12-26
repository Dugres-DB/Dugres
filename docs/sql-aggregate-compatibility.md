<!-- SPDX-License-Identifier: MIT -->
# SQL and aggregate compatibility

DUGRES must accept normal PostgreSQL SQL, including aggregate functions that
are outside its automatic engine translation. A query that is not eligible for
Velox keeps its PostgreSQL execution plan and reads real logical values through
the column TableAM. This compatibility path is different from accelerating an
operator in Velox. The presence of an operator in the engine protocol does not
establish automatic SQL translation for that operator.

The current TableAM still has the physical-operation restrictions recorded in
[the feature map](features.md): unsupported rewrites, storage modes, index-build
modes and replication features are not made supported by SQL aggregate tests.
This guide does not certify every possible query, datatype, extension or
concurrent workload, and does not establish a complete production product.

## Actual catalog-driven acceptance

`test/sql_aggregate_compatibility.py` inventories every aggregate in the running
server's `pg_catalog` namespace, then executes a representative query for each
catalog signature. The PostgreSQL 18.7 inventory contains **161 signatures with
54 distinct names**. Every inventoried signature must produce a case: an unknown
argument type or ordered-aggregate form fails the suite instead of silently
dropping coverage. This gives a concrete upgrade check while leaving the full
PostgreSQL minor-version matrix as a separate requirement.

| Family | Representative builtin coverage |
| --- | --- |
| Ordinary numeric and comparison | COUNT, SUM, AVG, MIN and MAX across their catalog overloads, including numeric, floating point, intervals, dates/times, text, arrays, enum, records, bytea and other comparison types |
| Boolean and bitwise | EVERY, BOOL_AND, BOOL_OR, BIT_AND, BIT_OR and BIT_XOR |
| Statistics and regression | STDDEV/VARIANCE aliases and population/sample variants, CORR, covariance and all REGR functions; the two regression inputs use different stored columns |
| Collection and text | ARRAY_AGG scalar and array inputs, STRING_AGG text and bytea, and ANY_VALUE |
| JSON | JSON/JSONB array/object aggregates, strict and unique-key variants, plus SQL/JSON JSON_ARRAYAGG and JSON_OBJECTAGG syntax |
| XML and ranges | XMLAGG, RANGE_AGG and RANGE_INTERSECT_AGG over ranges and multiranges |
| Ordered-set | MODE, scalar/array PERCENTILE_CONT with double precision/interval order values, and scalar/array PERCENTILE_DISC |
| Hypothetical-set | RANK, DENSE_RANK, PERCENT_RANK and CUME_DIST with integer/text ordering arguments |

The fixture contains actual typed heap and column tables. For every catalog
signature, the suite compares the heap result with colstore under both
`dugres.enabled=off` and `on`. Each signature covers ordinary input, empty input,
NULL nullable inputs and a single row. Object-aggregate keys remain non-NULL in
the valid-input cases. NULL array inputs are filtered for ARRAY_AGG(anyarray),
whose rejection behavior is tested separately. Aggregate ordering is explicit
where result order or floating-point transition order matters.

Polymorphic signatures use declared representatives: integer arrays, a real enum,
integer/text records, text elements, integer ranges/multiranges and multiargument
hypothetical sets. This is coverage of the catalog signatures with those types;
it is not an exhaustive instantiation of every polymorphic or extension type.

The result comparison uses PostgreSQL JSON conversion for each output row,
preserving NULL versus empty values and ordered result arrays. It compares
canonical JSON object values rather than promising byte-for-byte formatting of
JSON object keys. Exact output hashes and the executed SQL templates remain in
the report. EXPLAIN ANALYZE records actual DugresAggregate execution paths,
while plans without that provider remain explicitly PostgreSQL execution.
The suite requires observations of both real engine execution and native
PostgreSQL execution; merely setting the enable GUC is not evidence of offload.

## Complex SQL and extension aggregates

Additional differential cases cover:

* DISTINCT, FILTER, aggregate ORDER BY, mixed types and HAVING.
* GROUPING SETS, ROLLUP, CUBE and grouped ordered-set aggregates.
* Window partitioning, ROWS/RANGE/GROUPS frames, EXCLUDE TIES, ranking, lag and
  NTH_VALUE.
* Inner/left/full joins, mixed heap/column joins, correlated subqueries, LATERAL,
  materialized/not-materialized CTEs, recursive CTEs, EXISTS/ANY and bag set
  operations.
* Actual user-defined aggregates, including an order-dependent transition
  function, DISTINCT, FILTER and a schema-qualified aggregate named AVG whose
  semantics intentionally differ from the builtin. Their SQL/transition functions execute through
  PostgreSQL rather than being mistaken for builtin engine aggregates.
* A complex join-fed aggregate over **65,552 input rows**, demonstrating normal
  SQL execution beyond one engine input batch. Separate streaming acceptance
  must establish engine acceleration for larger physical sources.
* Repeated parameterized execution with forced custom and generic prepared
  plans.

The negative cases require the same SQLSTATE on heap and colstore, with offload
off/on: duplicate unique JSON keys, NULL object keys and NULL array aggregation
inputs. They also verify a following query succeeds in the same backend.

Run the suite only in a caller-owned disposable cluster with the real daemon
available and the extension created:

```sh
DUGRES_REPORT_DIR=/tmp/dugres-sql-compatibility \
  python3 test/sql_aggregate_compatibility.py
```

`sql-aggregate-compatibility-test.json` records the PostgreSQL version, full
catalog inventory, installed extension and harness hashes, each scenario's
equality results, complex query cases, prepared/error checks and actual
engine-executed signatures. It checks that the installed binary is unchanged
before accepting the run. Both universal SQL certification and universal engine
acceleration remain false in that report. The [complete native profile](full-regression.md)
and its source/binary inventory remain separate acceptance records.

## Verified native checkpoint

`reports/sql-aggregate-compatibility-streaming2/sql-aggregate-compatibility-test.json`
passes against extension SHA-256
`3f71ad5a76a02df5894505e512419f92ab5688509fc451fcbc31630e42f01af3`:
all 161 builtin signatures, 54 names, four input scenarios with offload off/on,
21 complex SQL cases, prepared plans, three error cases and nine check groups.
Actual plans identify 14 engine-executed signatures, including integer AVG,
and 147 native PostgreSQL signatures. These numbers describe the tested scalar
catalog cases; they do not establish grouped AVG acceleration or accelerate all
SQL aggregates in the engine.

The retained PostgreSQL log records completion of the fixture's immediate
shutdown, and the Velox log records its reclaim executor stopping.
`lifecycle-review.json` records those log hashes and the fixture's current
absence after environment resume. This is disposable-fixture cleanup evidence,
not a graceful database checkpoint or production crash-durability result.

The preceding `sql-aggregate-compatibility-streaming` report remains failed. Its
new SQL/JSON test omitted parentheses around a concatenated object key before
VALUE; PostgreSQL rejected that syntax on the heap oracle before comparing
colstore. The corrected case passes in the fresh report. The initial baseline
against `ac860900` also remains separately scoped, with its original 19 complex
cases and retained harness snapshot. Neither earlier report is relabelled as
current candidate acceptance.

Builtin aggregate coverage does not establish every custom operator's semantics.
A separate [operator identity regression](custom-operators.md) reproduces and
guards a custom comparison name backed by a different builtin function. That
case must keep native execution while actual builtin comparisons remain
accelerated.

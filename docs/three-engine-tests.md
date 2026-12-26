# Three-engine differential tests

`test/three_engine_differential.py` sends actual framed PlanIR v2 requests to
the DUGRES worker and requires every response to identify the Velox backend.
It executes equivalent SQL against an isolated PostgreSQL instance and a real
DuckDB connection, then compares complete rows.

The 44 deterministic cases cover source scan, filter and projection; grouped,
global, distinct, empty and NULL aggregates; exact sums above int64; all six
hash join forms with residual predicates, duplicate keys and NULL keys;
ordering, TopN and LIMIT; UNION ALL and DISTINCT; independent window functions
with deterministic peer order; typed UNNEST; and 16 seeded grouped datasets.

For SQL without ORDER BY, comparison uses a duplicate-preserving bag. Ordered
queries compare complete row sequences. NULL remains distinct from every value,
Unicode text is compared exactly, and integer/decimal results use exact decimal
values. The average case uses the exactly representable value 2.5. The suite
does not use a floating-point tolerance to conceal differences.

Prepare the explicit test-only binary dependencies on CPython 3.12/Linux x86_64:

```sh
python3 tools/prepare-differential-env.py --prefix /dev/shm/dugres-test-venv
source /workspace/scratch/native-env.sh
/dev/shm/dugres-test-venv/bin/python test/three_engine_differential.py \
  --vexd /path/to/the/actual/vexd
```

The helper verifies the locked wheel SHA-256 values and installs them in an
isolated environment. DuckDB and Python protobuf are test tool binaries; this
does not claim either was source-built as a DUGRES product component. Protobuf
messages are generated from the current actual schema using the selected
`protoc` executable. PostgreSQL uses disposable port 55442 and a private Unix
socket. The worker uses its own private socket. Both processes are stopped and
their temporary data is removed after the test.

`--check-sql` only verifies the PostgreSQL/DuckDB references before a worker is
available. Its result is explicitly `references-passed-velox-unrun` and is
written separately as `reports/components/three-engine-reference-test.json`.
The prepared reference run passed all 44 cases. This is not a three-engine pass.
The full mode writes `three-engine-test.json` and requires actual Velox results.
Use `--case substring` to focus a failing case without silently dropping other
cases from a claimed full run.

These native component comparisons do not establish arbitrary SQL lowering,
transaction visibility inside Velox, TPC-H correctness/performance, complete
operator coverage, or production release acceptance.

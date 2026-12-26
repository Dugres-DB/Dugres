<!-- SPDX-License-Identifier: MIT -->
# Automatic column-table statistics

PostgreSQL's actual autovacuum worker samples logical DUGRES column values
through the TableAM analyze callback. It does not analyze the NULL-only physical
directory as if those were the user's values. This supplies PostgreSQL column
statistics; it does not add a Velox cost model or segment-level pruning.

`test/column_autoanalyze.py` starts its own disposable PostgreSQL cluster with
a one-second autovacuum interval, worker logging and small per-table analyze
thresholds. It never issues manual ANALYZE. A 1,000-row COPY includes unique
integers, a repeated/NULL integer distribution, narrowed DATEs, compact exact
decimals and an entirely NULL text column. Statistics targets are deliberately
larger than this small dataset, allowing exact comparison with its logical rows.

The first automatic worker must increment `autoanalyze_count` and set
`last_autoanalyze` while manual `analyze_count` remains zero. The test compares
`pg_stats` NULL fractions, distinct counts, most-common values/frequencies and
sorted histogram endpoints to the dataset's actual counts and min/max values. Histogram endpoints must
also match independently specified Python input bounds, so a shared decoding
offset in SQL reads and sampled statistics cannot make the test pass.
It also verifies that DATE and decimal blocks use their real compact encodings.
A committed update changes both the repeated-value/NULL distribution and the
DATE/decimal ranges. A second automatic worker must refresh those statistics,
advance its timestamp and appear separately in the server log. Each worker
phase has a bounded 45-second wait.

Run as an unprivileged OS user with an installed DUGRES PostgreSQL prefix:

```sh
python3 test/column_autoanalyze.py \
  --pg-prefix /opt/pg \
  --work-root /tmp/dugres-column-statistics \
  --reports /tmp/dugres-statistics-reports
```

The work directory must not exist beforehand. Native development defaults use
port 55460 and `/dev/shm`; explicit paths support the image test environment.
Six native groups pass on the recorded kernel and source hashes. The retained
JSON includes both phases' actual statistics, worker counts/timestamps and the
server-log hash. The private cluster was stopped and removed.

This acceptance disables automatic Velox query offloading. It proves the
sampled PostgreSQL statistics path on the tested logical types, including
compact DATE and decimal values. It does not certify all data distributions,
planner costing, segment reclamation, background compaction, a completed Docker
image or the entire F28 requirement. No product release number is assigned.

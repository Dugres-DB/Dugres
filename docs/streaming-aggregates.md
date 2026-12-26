<!-- SPDX-License-Identifier: MIT -->
# Global aggregate streaming

The SQL bridge can execute eligible ungrouped integer aggregates over more than
one bounded request. PostgreSQL retains SQL planning, permissions, the query's
MVCC snapshot and TableAM access. Actual Velox executes each partial aggregate;
the bridge combines the partial states before returning the single final row.
The total input no longer has the former 32,768-row fallback limit on this path.

Each request still has at most 32,768 rows and 131,072 values, a bounded encoded
frame and its configured engine memory limit. These are batch boundaries rather
than a promise to retain the entire relation in memory. `dugres.timeout_ms` is
one deadline covering source scanning and every exchange in the global stream;
it does not restart for each batch. Errors and cancellation stop the query, and
no partial aggregate result is returned as a successful final answer.

The implemented functions on this path are COUNT, integer SUM, MIN, MAX and
integer AVG. SUM partials retain exact integer values, including bigint sums
larger than signed int64. AVG uses an exact partial sum and a non-NULL count,
then PostgreSQL's numeric division for the final result. Empty input and NULL-only
input preserve PostgreSQL's COUNT-zero and NULL aggregate identities. AVG of
integers therefore preserves PostgreSQL's arbitrary-precision numeric result
and display scale rather than using a floating-point average.

This is global streaming, not grouped streaming. The existing grouped offload
path remains bounded. DISTINCT, aggregate FILTER, ordered-set aggregates,
statistical aggregates and other unsupported translations use the PostgreSQL
executor. They must remain ordinary SQL users can write; a compatibility result
must not be described as Velox acceleration. [SQL aggregate compatibility](sql-aggregate-compatibility.md)
records that separate contract. Column masks, zone-map pruning,
direct vectors, Arrow transport, connection reuse and a measured columnar cost
model remain independent work.

`EXPLAIN (ANALYZE, VERBOSE)` reports a path beginning with
`engine: PostgreSQL TableAM scan, streaming vexd partial aggregates`, together
with `DUGRES Input Rows` and `DUGRES Input Batches`. An empty global aggregate may
send one empty batch to obtain the correct identity row. Prepared re-execution
starts a fresh stream. This is different from proving every executor rescan or
cursor mode, which requires its own acceptance.

## Native acceptance

Run `test/streaming_aggregates.py` against an OS-owned disposable PostgreSQL
cluster with a real `vexd` socket. It never substitutes fabricated engine rows.
The default COPY fixture contains one million rows; `--large-rows 100000` is a
smaller diagnostic run and is reported with that actual scale.

The suite checks 32,768/32,769-row boundaries, 100,000 rows and the selected full
scale against heap, using exact text equality. It interleaves and repeats AVG
with the other aggregates over smallint, integer and bigint; tests signed bounds,
large sums, empty input, all-NULL batches, a complete NULL prefix and a later
zero-sum non-NULL batch. Actual offloaded CREATE TABLE AS results are additionally
compared through `numeric_send`, with engine-call counters proving that the
materialized AVG values passed through the engine. Sixty-four simultaneous AVG
outputs exercise the source-value cap and hidden count-state projections.

A transparent Unix relay forwards the first response from real Velox unchanged.
It then interrupts or delays a later request. The client must observe the proper
connection/cancellation SQLSTATE and no partial SELECT row, and the same backend
must complete another real engine query. The timeout case delays individual
responses by less than the configured deadline but exceeds that budget in total.
Socket descriptor targets before and after are recorded independently of normal
PostgreSQL relation-file caching. A separate second-batch barrier commits an
UPDATE and INSERT against unscanned rows and checks that the running aggregate
keeps its original snapshot.

Reports retain the loaded kernel hash, harness hash, actual input/batch counts,
real relayed frame dimensions, SQLSTATEs and timing. A failed diagnostic remains
failed, including its traceback. This suite establishes only the executed native
scope; it does not establish a complete Docker image, TPC-H/SSB performance,
grouped streaming or full SQL acceleration.

## Verified native runs

`reports/streaming-target2/streaming-aggregates-test.json` and
`reports/streaming-million/streaming-aggregates-test.json` pass all eleven check
groups against extension SHA-256
`3f71ad5a76a02df5894505e512419f92ab5688509fc451fcbc31630e42f01af3`.
The larger run COPY-loads one million rows and consumes them in 31 bounded
requests. Its 32,768/32,769/100,000-row cases use one, two and four requests;
the 64-AVG value-cap case uses five requests for 8,193 rows. Empty input sends
one identity batch. These dimensions are actual EXPLAIN results.

In the million-row fixture, each second-batch fault observes two real requests
and forwards one successful Velox partial before interruption. Disconnect and
cancellation return the expected SQLSTATE with no aggregate row. The 2,000 ms
whole-query deadline ends in 2.001 seconds after two real responses have been
obtained and only the first forwarded. A concurrent committed UPDATE and INSERT
after the first response do not change the running aggregate's original
100,000-row snapshot. The actual before/after descriptor maps are identical in
all three interruption cases, including their socket targets. A following real
engine query succeeds in each same backend. The targeted harness stops its
private PostgreSQL and Velox processes and removes its owned cluster; its
immediate shutdown cleanup is not a durability campaign.

The preceding `reports/streaming-target1` remains failed. Its real second-batch
disconnect and core aggregate cases passed before a total-descriptor assertion
failed. That older fixture retained only total SQL descriptor counts, so the
additional descriptor cannot now be classified as a socket or an ordinary file.
Its tested source is retained with the matching hash. The current fixture
records actual descriptor targets and checks the bridge socket ownership
directly; it does not retrospectively assign a cause to the older failure or
relabel it as passed.

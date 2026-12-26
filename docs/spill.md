# Query spill configuration

The Velox worker supports aggregation, join, sort, and window spill through its
real operator spill facilities. Spill remains disabled unless both the server
and the SQL session enable it.

Set `DUGRES_SPILL_DIR=/var/lib/dugres/spill` to enable the worker's private spill
directory. `DUGRES_SPILL_LIMIT` defaults to 1 GiB across the worker slots; each
query receives one slot's share. An existing directory must belong to the
database user and have mode 0700. The supervisor never changes its permissions.
The worker opens the directory without following its final symlink and creates
a separate private subdirectory for each query. Files are removed when the
query task is destroyed, including cancellation and failure paths.

Enable spill for a SQL session with `SET dugres.allow_spill = on`. Requests
without that setting cannot use spill. Memory quotas continue to apply to
in-memory vectors and operator allocations. Spill statistics come from Velox's
completed operator statistics.

Velox checks its byte limit after a write, so the limit can be exceeded by a
bounded final write. It is not a filesystem quota. A crash can leave temporary
query directories; cleanup of those abandoned directories is not yet automated.

## Verified native operator pressure

The expanded `test/engine/spill_test.cpp` now requires real memory-pressure
spill for three operator plans. It calls `execute_velox_plan` directly, links
the actual source-built Velox evaluator and uses the source-built Arrow runtime.
It never substitutes the reference evaluator, creates fabricated spill files,
uses an injected-spill percentage or treats enabled flags as acceptance.

| Operator plan | Actual spilled bytes in each of five final repetitions | Exactness oracle |
| --- | ---: | --- |
| Hash aggregation over 20,000 wide distinct keys | 2,683,195 | Sum of group counts equals the input cardinality |
| Inner hash join, 6,000 probe and 14,000 build rows | 5,313,578 | Independent scalar key counts and left/right measure sums, including duplicate, NULL and unmatched keys |
| Full OrderBy over 20,000 rows, then OFFSET/LIMIT | 10,638,391 | Independent stable sort, NULLS FIRST, duplicate-key input order and the exact returned slice |

Every plan also matches its own high-memory no-spill control. The join's final
scalar aggregate has no grouping keys and cannot itself spill; OrderBy is the
sort plan's only spillable operator. Their positive completed operator counters
therefore establish join and sort spill respectively. LIMIT follows full SORT;
it bounds retained protocol output without turning this test into TopN.

For each operator, the same test then forces the configured 64 KiB spill-byte
failure, cancels only after observing a nonempty actual spill file, rejects any
partial successful result and checks that query directories disappear after
success, quota failure and cancellation. Invalid directory permissions and
symlink configuration remain tested. Successful reported memory peaks remain
inside each request's accounting limit; this is not process RSS enforcement.

`reports/spill-join-sort/spill-operator-acceptance.json` records five complete
repetitions, twenty check groups, source and binary hashes, unchanged engine
and Arrow inputs, and an actual `ctest -R '^velox_spill$'` invocation against
the replaced test executable. The installed test executable SHA-256 is
`1c380899fe2a664ec4a20a84a3bcc75f20f243b7bc0c81f5facf082a8cda98ea`.
The old aggregation-only executable remains preserved separately; the daemon,
static evaluator, Velox library and source-built Arrow libraries were not
rebuilt or replaced. The complete combined native profile remains a separate
acceptance run after source integration.

After a volatile-environment restart, the same test source rebuilt to that
identical executable hash. `reports/spill-join-sort-resume` retains five new
complete repetitions and another actual CTest pass, with identical source,
production engine and Arrow input hashes. The earlier reports remain retained.

Pressure sweeps retain expected low-budget failures and zero-spill successes.
All imported VALUES buffers remain resident, so extremely small limits can
fail before reclaimable operator state exists. Nonzero spill is required in
addition to a successful exact result. The older aggregation-only result of
5,366,390 bytes remains historical evidence; adding the no-spill control and
its request configuration changes the final observed pressure path. An early
report's aggregation control label was corrected and retained as superseded;
the current source actually executes that control.

This verifies the listed native plans. Other join types, sort directions,
windows, concurrent pressure, crash-leftover cleanup, complete image deployment
and automatic SQL join/sort translation retain their own open acceptance scope.

<!-- SPDX-License-Identifier: MIT -->
# Reference vector daemon

`vexd` executes the first version of DUGRES's PlanIR protocol. This version
evaluates signed 64-bit integer `SUM`, `COUNT`, `MIN`, and `MAX` over an input
batch. It is a C++20 reference evaluator, not a Velox integration. PostgreSQL
owns SQL planning, row access, snapshots, and transaction processing.

Start it with:

```sh
vexd --socket /var/run/dugres/vexd.sock --memory-limit 268435456 --workers 2
```

The socket directory must already exist and be accessible to the database
user. The socket has mode `0600`. The server refuses to replace a live socket
or an ordinary file; it can recover its own stale socket after a crash.
`SIGINT` and `SIGTERM` interrupt active socket I/O, stop the worker threads,
and remove the socket. The container supervisor handles process restarts.

Each connection carries one request and one response. A frame consists of a
four-byte unsigned length in network byte order followed by the protobuf
payload defined in `proto/plan_ir.proto`. Frames must contain between one byte
and 8 MiB. Protocol version is `1`. Each valid response preserves the request's
query identifier. Errors detected before a complete request is decoded use
query identifier `0`. Incomplete requests time out after five seconds.

The PostgreSQL client removes null input elements before sending a batch.
An empty `COUNT` returns zero; the other empty aggregates return `has_result =
false`. `SUM` uses a 128-bit accumulator and rejects a final result outside the
signed 64-bit range. This differs from PostgreSQL's built-in `sum(bigint)`,
whose result type is `numeric`. Unsupported versions and aggregate identifiers
return an error.

`--memory-limit` is an allocation budget for each query. A request can lower
the budget through `memory_limit_bytes`; it cannot raise the configured budget.
The server also checks a conservative bound on protobuf expansion before
parsing a frame. The budget is not a process RSS limit. Total memory includes
concurrent queries, threads, and library overhead; use container memory limits
when a process-wide bound is required.

`vexd --self-test` checks basic evaluation without starting a server. CTest
also checks random differential aggregates, malformed frames, quotas,
concurrency, orderly shutdown, and crash recovery.

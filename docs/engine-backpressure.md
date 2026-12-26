<!-- SPDX-License-Identifier: MIT -->
# Engine connection backpressure

The PostgreSQL bridge retries a nonblocking Unix socket connect that returns
`EAGAIN` or `EWOULDBLOCK`. Each retry uses a PostgreSQL latch wait with 5–20 ms
jitter, bounded by the existing request deadline. It checks interrupts before
and after waiting. An unconnected Unix socket can appear writable while its
accept queue is full, so socket readiness is not used as the retry delay.
Permanent connection errors continue to report their original error.

`vexd --listen-backlog N` configures the queue from 1 to 4096, default 64. The
operating system can cap the effective backlog. The supervisor accepts the same
range through `DUGRES_LISTEN_BACKLOG`, and root Compose passes that setting to
the database service. This changes connection admission capacity; it does not
add query fairness, persistent connections or intra-query parallelism.

Actual protocol acceptance runs the real daemon with backlog two, verifies 32
requests through eight concurrent clients, and rejects zero, out-of-range and malformed settings.
The supervisor acceptance sets backlog three and inspects its owned daemon's
actual command line. These are executable configuration checks, not a statement
that the complete Docker image has run.

`test/bridge_failures.py` also fills a real Unix accept queue until a separate
nonblocking connect returns `EAGAIN`. It then releases the queue and transparently
relays the backend's request to the actual Velox daemon. The correct result and
verified backend identity must return. A second full queue tests repeated engine
deadlines, low actual backend CPU, stable descriptor counts, statement-timeout
cancellation and reuse of the same backend with the real daemon.

The earlier malformed-response fixture remains deliberate protocol fault
injection. The queue-release fixture does not synthesize an engine response.
Its JSON record includes the loaded kernel hash, queue occupancy, elapsed time
and actual process CPU consumption. Complete runtime-image networking and
multi-query scheduling acceptance remain separate.

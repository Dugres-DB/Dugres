<!-- SPDX-License-Identifier: MIT -->
# Segment writer and decode budgets

Three protected settings bound newly sealed segments and decoded buffers:

| Setting | Default | Range and scope |
| --- | ---: | --- |
| dugres.segment_max_rows | 65536 | 1–65536 rows per newly sealed segment |
| dugres.segment_write_mb | 64 | 1–64 MiB for a new raw body and its stored envelope |
| dugres.segment_decode_mb | 64 | 1–1024 MiB of decoded column buffers, expanded RLE arrays and decoder metadata |

The immutable format's 65,536-row and 64 MiB encoded/raw-body bounds remain.
These settings do not enlarge that format. Lowering the writer row limit does
not prevent reading an older segment with more rows. COPY multi-insert callbacks
split their slots into bounded chunks and copy each native directory TID back
to its original input slot, preserving PostgreSQL index insertion behavior.
Single-row INSERT/UPDATE still seal directly; no pending buffer is introduced.

Writer admission includes the column directory and raw NULL/value/offset
blocks, and separately checks the stored envelope size. A compressed value
cannot evade the raw-body limit. Very wide inputs and a value larger than the
budget fail with a named setting and program-limit error. Already constructed
SQL values, type send callbacks and other PostgreSQL executor allocations are
not made into a process memory quota by this setting. Byte-based adaptive batch
splitting is not implemented: reduce the configured row batch or input size
when the write budget rejects a batch.

The decode budget counts each requested raw column buffer and each expanded
RLE int64 array, plus the decoder's structs, before allocating it. Encoded input,
the temporary authenticated body copy, allocator overhead, materialized logical
rows and custom type callbacks are outside this particular buffer count. The
format still bounds the encoded body; the independent cache budget accounts
for actual retained context allocation, including its allocator overhead. Docker
and PostgreSQL resource configuration remain necessary; this is not an RSS cap.

Changing the decode budget invalidates all retained decoded segments through
the same generation-safe reset as the cache limit. A warm entry cannot bypass
a newly lowered limit. Budget rejection uses `program_limit_exceeded`, so a
healthy segment is not classified as corrupt, quarantined or rewritten. Raise
the protected decode budget to read a valid wide/RLE segment that requires it.
In particular, the new 64 MiB default can reject an older format-valid segment
whose expanded arrays and metadata exceed that budget. Raising the setting
restores access; this is a configuration admission error, not file corruption.
The 1 GiB upper setting allows such an explicit administrative choice without
changing existing file bytes. Ordinary roles cannot raise these budgets.

`test/segment_limits.py` passes seven targeted native groups in
`reports/segment-limits-target4/segment-limits-test.json`, with kernel SHA-256
`0fd503d3d85ac8a79564ed3d254f3ccdd4f1cb218514523f644bab381868750b`:

* 1,000 real COPY rows form 59 segments capped at 17 rows. Typed heap/colstore
  equality, UPDATE/DELETE and indexed fetches verify correct logical values
  and returned TIDs.
* A later duplicate in a multi-segment COPY rolls back visible rows and catalog
  anchors. External abort orphans still require the unfinished collector.
* A one-row limit creates 20 one-row segments while older larger segments stay
  readable.
* Large single values and 512-column writes fail at a 1 MiB write budget; a
  smaller following write succeeds and the backend remains usable.
* Lowering the decode budget rejects a previously cached 2 MiB text segment,
  leaves all healthy external files unchanged, and permits exact reads after
  the budget is raised.
* A valid decoder boundary fixture uses 512 RLE columns and 8,192 encoded rows:
  555,520 raw body bytes require 33,554,432 expanded integer bytes. A 1 MiB
  decode budget rejects it and the normal budget reads the visible values.
  It is explicitly generated from an actual unencrypted header, rather than
  claimed to be an acquired producer batch. COPY's own byte batching would
  otherwise split this wide input before reaching that shape.
* Invalid bounds and real ordinary-role SET attempts are rejected.

The complete six-stage native profile in `reports/full-native-limits-ci/checkpoint.json`
passes against that kernel and invokes the same acceptance. Its report retains
the actual kernel hash and scopes. Pending writes, reclamation, vector feeds,
steady-state storage, complete Docker execution and the full engineering map
remain separate requirements.

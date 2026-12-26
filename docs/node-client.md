<!-- SPDX-License-Identifier: MIT -->
# Node.js client acceptance

DUGRES builds the acquired `node-postgres` source at its immutable source lock.
The builder compiles the actual `pg-protocol` and `pg-cloudflare` TypeScript
projects with the official checksum-locked Node SDK and TypeScript/type packages
selected by the upstream Yarn lock. It installs the checked runtime dependency
closure of `pg`; unrelated documentation and monorepo development packages are
excluded. The optional native libpq binding is a separate client implementation
and is not selected. Compilation of the Cloudflare adapter does not certify a
Cloudflare deployment.

The unmodified acquired protocol converted binary DataRow values to UTF-8,
corrupting arbitrary bytes. A real native probe observed `007f80ff` becoming
`007fefbfbdefbfbd` and the minimum signed int64 bytes becoming
`efbfbd00000000000000`. Its scoped text/parameter successes and binary failure
remain under `reports/components/node-client-unpatched`.

The explicit downstream patch at
`tools/dependencies/patches/node-postgres-binary-results.patch` tracks the current
RowDescription's formats. Binary fields become owned Buffer copies, text fields
remain strings, and NULLs remain NULL. It validates known field counts and
message lengths, preserves formats while a portal is suspended, and clears
stale formats at the next bind/result boundary. When no description is known,
the exported parser retains its original text fallback for compatibility.
Callers that manage binary metadata themselves without Describe are outside
this patch's supported binary path. The tested Node client sends DescribePortal
on each bind, including cached prepared executions.

The acquired source tree remains unchanged. A pristine verified export and a
separate patched build copy establish the upstream and downstream boundaries.
Reports record the source commit, patch SHA-256, original/patched input hashes,
SDK integrity, compiler-only/runtime package roles and runtime bundle hash.
Generated JavaScript/build-info files are removed before compilation. The
unchanged acquired parser and serializer assertions run under Node's standard
`node:test` describe/it interface; this is not a claim that Mocha itself was run.
All 78 acquired assertions pass. Twenty native acceptance groups pass against
the kernel hash recorded in `node-client-test.json`, including actual suspended
binary portal continuation and exact coefficient-storage values.
Node and node-postgres license notices accompany the retained runtime.

The later full native run `full-native-indexed-queue` fails at an actual
60-second Node deadline. Its original logs are retained. A separate instrumented
reproduction in `reports/node-close-debug` observes the CancelRequest connection
closing at 250 ms, followed by `Client.end()` on a disconnected cancellation-only
Client whose normal connection listeners were never initialized. That call
waits for an end event already delivered. The database is idle in ClientRead;
the fixture never reaches its portal query. This is an observed fixture teardown
race, rather than a demonstrated portal execution failure.

The acceptance code now registers the actual cancellation connection's close
listener before sending, waits for cancellation plus that close under a bounded
deadline, and destroys the temporary stream without awaiting a missed Client
event. The acquired client/protocol patch is unchanged. Twenty consecutive
complete client workloads pass in `reports/node-cancel-fixed`, including real
CancelRequests, same-backend reuse and suspended binary portals, followed by
heap/encrypted-column restart checks. A deliberately shortened 120 ms private
fixture deadline separately proves partial phase output is retained and the
server stops. A passing retry alone is not the evidence for this fix: the
reproduction records the failed event ordering and the changed ownership rule.

The much earlier timeout's original log was overwritten before retention;
`node-client-portal-timeout.json` reconstructs that observation. Its exact cause
cannot be established retrospectively. The older 20-query portal diagnostic and
new cancellation reproduction retain their distinct scopes. Neither certifies
all client behavior or eliminates the need for future stress acceptance.

Run as an unprivileged OS user with the DUGRES PostgreSQL installation available:

```sh
python3 tools/build-node-client.py
python3 test/node_client_integration.py
python3 test/node_client_integration.py --client-repetitions 20
```

The private fixture uses verified TLS/SCRAM, a non-superuser application role,
an encrypted segment key and port 55457 by default. It compares actual heap and
column tables through named prepared statements, exact bigint/arbitrary decimal
text, bounded `numeric(18,2)` coefficient storage, DATE/infinities, NULL, bytea
binary parameters and UTF-8. It checks savepoints, full rollback, duplicate-key
errors, an actual CancelRequest and connection reuse, encrypted segment metadata
and PostgreSQL restart. The patched binary path additionally checks exact bytea,
int64, UTF-8 text and NULL results; object/array row modes; cached statement
text/binary transitions; retained buffers after later large results; and batched
portal continuation. Separate focused parser checks fragment mixed-format frames
at every split point and reject malformed field counts/lengths.

Reports under `reports/components/node-client-*` record actual results and the
loaded extension hash. Passwords and private keys are never command arguments;
the server is stopped before its private fixture directory is removed, including
when startup fails. Automatic Velox offloading is disabled. These checks do not
certify all Node/ODBC/Flight drivers, arbitrary binary NUMERIC parsing, a complete
Docker image, transitive licensing or production readiness, and assign no DUGRES
release number.

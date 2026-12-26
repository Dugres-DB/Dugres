# PostgreSQL clients, Flight SQL, and file loading

The PostgreSQL endpoint accepts existing PostgreSQL drivers. Two optional Python
entry points add a Flight SQL statement-query service and atomic CSV/Parquet
loading. They use the authenticated PostgreSQL role's permissions and execute
through PostgreSQL, including DUGRES plans when PostgreSQL selects them.

Install the exact client runtime into an isolated environment from the repository
root:

```sh
python3 -m venv ../dugres-client-venv
../dugres-client-venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-clients.lock
```

This locks PyArrow 19.0.1, pg8000 1.31.2, and their Python dependencies. Upstream
artifact URLs, SHA-256 values, declared licenses, and copied license evidence
are recorded in `tools/dependencies/python-clients.lock.json`. This evidence
does not certify every library embedded in the PyArrow wheel under the strict
whole-runtime license policy. In particular, scramp declares MIT-0, which the
existing strict allowlist does not include. The policy is not broadened by this
optional installation.

## Packaged commands

The Dockerfile defines a separate `client-runtime` stage that installs only the
hash-locked binary wheels into `/opt/dugres/python`. Its build artifacts include
`/opt/dugres/bin/dugres-flight` and `/opt/dugres/bin/dugres-load`, which select that
Python runtime and the installed modules under `/opt/dugres/share/python`.
These packaging changes are provisional until a rebuilt image passes container
integration tests. The source-level client integration tests use a separate
Python environment and PostgreSQL 18.

Use `dugres-load` with the same arguments as `python -m src.load.loader`.
Starting `dugres-flight` explicitly enables the Flight service. Default image
startup continues to run PostgreSQL and its companion engine. The Flight wrapper
maps `DUGRES_FLIGHT_HOST`, `DUGRES_FLIGHT_PORT`, `DUGRES_FLIGHT_TLS_CERT`, and
`DUGRES_FLIGHT_TLS_KEY` to the corresponding CLI options. It also maps
`DUGRES_FLIGHT_SESSION_TTL`, `DUGRES_FLIGHT_MAX_SESSIONS`,
`DUGRES_FLIGHT_BATCH_ROWS`, `DUGRES_FLIGHT_MAX_ROWS`, `DUGRES_FLIGHT_MAX_BYTES`,
`DUGRES_FLIGHT_STATEMENT_TIMEOUT_MS`, and `DUGRES_FLIGHT_TICKET_TTL` to limits.
Explicit CLI options take precedence over these environment settings. The same
loopback/TLS and role-authentication rules apply to the packaged service.

## Flight SQL statement queries

Set `PGHOST`, `PGPORT`, and `PGDATABASE` to the PostgreSQL endpoint. Start the
service from the repository root:

```sh
../dugres-client-venv/bin/python -m src.flight.gateway --host 127.0.0.1 --port 8815
```

The gateway accepts HTTP Basic credentials through Flight's standard Handshake
RPC, authenticates a PostgreSQL connection as that role, and returns an opaque
Bearer token. Passwords are used for connection establishment and are not
stored in sessions. Bearer tokens expire after five minutes by default. Each
session owns a separate PostgreSQL connection. An idle-session reaper closes
expired sessions and rolls back abandoned query tickets.

The service implements the standard protobuf `Any` envelopes for
`arrow.flight.protocol.sql.CommandStatementQuery` on GetFlightInfo/GetSchema
and `TicketStatementQuery` on DoGet. Example using a PyArrow Flight client;
credentials come from the calling process environment:

```python
import os
import pyarrow.flight as flight
from src.flight.wire import query_command

client = flight.FlightClient("grpc://127.0.0.1:8815")
credentials = client.authenticate_basic_token(os.environ["PGUSER"], os.environ["PGPASSWORD"])
options = flight.FlightCallOptions(headers=[credentials])
descriptor = flight.FlightDescriptor.for_command(query_command("SELECT count(*) FROM example"))
info = client.get_flight_info(descriptor, options)
result = client.do_get(info.endpoints[0].ticket, options).read_all()
client.close()
```

A query has one single-use ticket bound to its session. Queries run in a
read-only transaction through a PostgreSQL server cursor. Each FETCH buffers
one Arrow batch. A session permits one pending query or active stream. Defaults
are 32 sessions, 4,096 rows per batch, one million result rows, 256 MiB of Arrow
result buffers, a 30-second PostgreSQL statement timeout, and a 30-second ticket
lifetime including streaming. CLI options set each limit. Quotas abort a stream;
clients must discard partial results after a stream error. The byte quota is a
result-size limit checked per batch, not a hard process memory allocation limit.
A single PostgreSQL value may exceed one batch's intended size.

SQL must contain one query without an unquoted semicolon terminator. Transactions,
updates, prepared statements, metadata catalogs, Substrait plans, DoPut, and
Flight SQL session actions are unsupported. Supported result types are Boolean,
signed integers, floating point, text/varchar/char, binary, date, time without
time zone, and timestamps with or without time zone. PostgreSQL numeric and UUID
values use Arrow UTF-8 strings to preserve exact values without imposing a
fixed decimal precision. Other result type OIDs are rejected. PostgreSQL OIDs
are attached as field metadata.

A plaintext Flight listener is restricted to a loopback address. To bind another
address, supply both `--tls-cert` and `--tls-key`. Remote PostgreSQL connections
require `PGSSLMODE=verify-full` and optionally `PGSSLROOTCERT`; local loopback or
Unix-socket connections default to `PGSSLMODE=disable`. The gateway never bypasses
PostgreSQL role checks or performs queries as a shared database superuser.

## CSV and Parquet loading

Set `PGUSER` and `PGPASSWORD` in the process environment, together with the
PostgreSQL endpoint variables above. Credentials are not accepted as CLI
arguments. Load a file with COPY FROM STDIN:

```sh
../dugres-client-venv/bin/python -m src.load.loader input.csv --table imported
../dugres-client-venv/bin/python -m src.load.loader input.parquet --schema public --table typed_data
```

CSV requires a unique, nonempty UTF-8 header. New CSV tables use text columns;
loading into an existing typed table with `--mode append` lets PostgreSQL
validate and convert input. The default null marker is `\N`, including when
quoted in CSV. An empty field is an empty string. `--null` changes the marker;
`--delimiter` changes the one-character delimiter. Embedded newlines, tabs,
backslashes, quoted identifiers, and Unicode are preserved. Input records with
the wrong column count abort the load.

Parquet loads preserve Boolean, signed/unsigned integer, float32/float64,
decimal, text, binary, date, and microsecond-or-coarser time/timestamp types.
Unsigned 64-bit values use PostgreSQL numeric(20,0). Nanosecond timestamps/times,
nested types, and other unsupported types are rejected before COPY to avoid
silent precision loss. `--batch-rows` bounds the Parquet conversion batch.

The default `--mode fail` creates a table and fails if it already exists.
`--mode append` requires an existing table. `--mode replace` loads a staging
table, drops the old table, and renames the staging table in the same transaction.
Replace removes the old table's indexes, constraints, grants, and table identity;
dependent objects cause PostgreSQL's restrictive DROP to fail and roll back.
Every mode commits once, after the complete input succeeds. A parsing, COPY, or
rename failure rolls back the entire operation. Interrupted or disconnected
loads are rolled back by PostgreSQL. Schema, table, and column identifiers are
quoted and checked against PostgreSQL's 63-byte limit. The schema must exist.
`--access-method colstore` requests the DUGRES table access method for new tables;
the default is heap.

## Validation

Policy, protobuf parsing, SQL statement boundaries, identifier quoting, COPY
escaping, and transaction rollback are tested without optional packages:

```sh
python3 -m unittest discover -s test/clients -p test_policy.py -v
```

For the real integration suite, set the endpoint and credentials for a disposable
PostgreSQL database role allowed to create its own schema, then run:

```sh
DUGRES_CLIENT_INTEGRATION=1 ../dugres-client-venv/bin/python -m unittest discover -s test/clients -v
```

The integration suite creates and removes its own randomly named schema. It
covers typed Parquet/CSV loading, failed replacement, Basic authentication,
missing/expired Bearer tokens, cross-session and reused tickets, Arrow batches,
read-only queries, statement separators, and result quotas.
<!-- Native client acceptance is separate from general protocol conformance. -->

The actual acquired Go pgx and Node client sources have separate acceptance
instructions in [pgx client tests](pgx-client.md) and
[Node client tests](node-client.md). The Node binary-result path requires the
explicit downstream patch recorded by its builder; the unmodified pin corrupts
some binary bytes. These native fixtures disable automatic Velox offloading.
They do not certify the remaining JDBC/.NET/asyncpg/ADBC matrix or every client
feature. The Node acceptance also records an unresolved earlier portal timeout.

# Dugres ODBC driver

This is an original MIT-licensed C++20 implementation of a bounded ODBC 3 driver
using libpq. It executes SQL through the authenticated PostgreSQL connection,
including Dugres plans chosen by PostgreSQL. Its public ABI is handwritten in
`include/dugres/odbc.h`: `SQLLEN` and `SQLULEN` are 64 bits and `SQLWCHAR` is
16-bit UTF-16. ANSI entry points use UTF-8. It is currently tested on Linux x86-64;
Windows calling-convention declarations are present but a Windows build has not
been validated. This is not a claim of complete ODBC conformance or of broad BI
application compatibility.

The shared library has no driver-manager dependency. It links libpq and the
standard C/C++ runtime; libpq's own runtime dependencies must be audited for the
chosen build. A preexisting external unixODBC manager can be used by client
applications or in the optional test below. It is not shipped or required by
this driver, and its license is not part of this driver's MIT grant.

## Build and connection

The root CMake build creates target `dugres_odbc` and `libdugresodbc.so` when
PostgreSQL development files are available. Set `PostgreSQL_ROOT` or
`CMAKE_PREFIX_PATH` for a custom libpq installation. Installation puts the
library in `lib` and the standalone ABI header in `include/dugres`.

A direct `SQLDriverConnect` connection string is:

```text
DRIVER={Dugres};SERVER=127.0.0.1;PORT=5432;DATABASE=example;UID=example;PWD={password};SSLmode=verify-full;SSLrootcert=/path/to/ca.pem;
```

Applications using an external driver manager can use
`DRIVER={/absolute/path/to/libdugresodbc.so}` or register it in their manager's
`odbcinst.ini`. `SQLConnect` resolves DSNs from `/etc/odbc.ini` (or
`$ODBCSYSINI/odbc.ini`), `~/.odbc.ini`, then `$ODBCINI`; later files override
earlier settings. The section name is the DSN. DSN keys use the same attributes
as the connection string. Braces quote connection values; doubled closing braces
represent one closing brace. Completion prompting is unsupported; use
`SQL_DRIVER_NOPROMPT`. Completed connection strings omit passwords.

Explicit libpq strings beginning with `host=`, `dbname=`, or `service=`, and
`postgresql://`/`postgres://` URIs are also accepted by `SQLDriverConnect`.
Transport/TLS defaults follow libpq; choose `SSLmode=verify-full` for authenticated
remote TLS. Passwords can instead be supplied by libpq's standard password-file
mechanism. The driver does not install a system DSN or alter account settings.

## Implemented behavior

- Environment, connection, and statement handle allocation/freeing; stale or
  invalid handles return `SQL_INVALID_HANDLE`. Child handles must be freed first.
- ANSI and UTF-16 connections, prepare/direct execution, metadata, and diagnostics.
- Single-statement `PQexecParams` execution with input parameters. The question
  mark lexer skips SQL strings, quoted identifiers, E strings, dollar quotes,
  line comments, and nested block comments. Native `$n` parameters are rejected
  to prevent collisions. Server-side description supports result metadata before
  execution; parameter type description currently returns `HYC00`.
- Input binding and column binding for character, UTF-16, binary, Boolean,
  integer widths, floating point, date, time, and timestamp structures. Decimal
  values can be bound/retrieved as text to preserve their exact value. Timestamp
  fractions are nanoseconds in the ODBC structure; PostgreSQL stores microseconds.
- Forward fetch, result column count/names/types, affected row count, NULL
  indicators, and incremental `SQLGetData`. Wide buffer lengths are bytes for
  data/attribute calls and UTF-16 code units for APIs such as `SQLDescribeColW`.
- Real `SQLTables`, `SQLColumns`, `SQLPrimaryKeys`, and `SQLGetTypeInfo` result
  sets; metadata filters are parameters. Unknown PostgreSQL result types are
  exposed as text. Time zone types are text. Column nullability in
  `SQLDescribeCol` is unknown rather than guessed.
- Autocommit, commit/rollback, access mode, transaction isolation, login timeout,
  current catalog inspection, supported-function discovery, and SQLSTATE
  diagnostics. `SQLSetConnectAttr(SQL_ATTR_CURRENT_CATALOG)` accepts the current
  database only because PostgreSQL cannot change database on a live connection.

Queries are synchronous, and complete results are buffered by libpq. A global
mutex serializes driver entry points. Returned result sets are read-only and
forward-only. Row/parameter arrays larger than one, explicit descriptors,
asynchronous execution, nonzero query timeout, cancellation, data-at-execution,
output parameters, scroll/update cursors, SQL escape translation, COPY, procedure
metadata, and optional unsupported attributes return errors (`HYC00` for optional
features). PostgreSQL supplies syntax and authorization errors with its SQLSTATE.
The driver does not split or emulate multiple SQL statements. `SQLMoreResults`
returns `SQL_NO_DATA`. Generic unsupported information codes fail instead of
advertising capabilities the driver has not implemented.

## Tests

`ctest -R '^odbc$'` runs direct ABI and lexical/UTF-16 unit checks. To also run the
real database suite, provide `DUGRES_ODBC_TEST_CONNSTR` in the test environment for
a disposable PostgreSQL role that may create temporary tables. Optionally set
`DUGRES_ODBC_TEST_DSN_INI` to a private `odbc.ini` containing `[DugresTest]` to test
`SQLConnect` resolution. Keep credentials outside source control and command-line
arguments.

Configure `-DDUGRES_ODBC_TEST_MANAGER=ON` to build a separate smoke executable
linked only to an already installed external manager. Its test skips unless
`DUGRES_ODBC_MANAGER_CONNSTR` contains a connection string with
`DRIVER={/absolute/path/to/libdugresodbc.so}`. The runtime driver target never
links that manager. These tests cover libpq/ODBC behavior against PostgreSQL;
they do not certify any particular third-party analytics application.

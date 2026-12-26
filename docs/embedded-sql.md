# Embedded SQL in C

`examples/embedded_sql.pgc` is an actual ECPG application. The PostgreSQL ECPG
preprocessor generates its C source, the C compiler links it to the real
`libecpg`, and the program executes SQL against heap and DUGRES column tables.

Build and run the disposable acceptance test after installing the DUGRES
extension in the selected PostgreSQL prefix:

```sh
export DUGRES_PG_PREFIX=/path/to/postgresql
tools/build-ecpg-example.sh
python3 test/ecpg_integration.py --pg-prefix "$DUGRES_PG_PREFIX"
```

`DUGRES_ECPG_BUILD_ROOT` selects the generated C and executable directory.
`DUGRES_COMPONENT_REPORT_ROOT` selects build evidence; pass the same directory
as `--report-dir` to the test if overriding its default. If the executable path
changes, also pass `--example-bin` to the test.

The test creates a private disposable cluster on Unix-socket port 55443. A
non-superuser application role authenticates using SCRAM and a private mode
0600 `PGPASSFILE`. Incorrect credentials must fail before the successful run.
The example uses `PGDATABASE` and `PGUSER`; libpq supplies `PGHOST`, `PGPORT`,
and `PGPASSFILE`. No password is passed as a command argument.

The verified checks cover prepared `$1`/`$2` parameters, exact signed 64-bit
identifier boundaries, integer and NULL indicator binding, ordered cursors,
counts and sums, actual `colstore` access-method selection, savepoint rollback,
and full transaction rollback. Both tables return three rows, one NULL value,
and a sum of two. The application removes its own sample tables on success;
the test stops the server and removes the disposable database and secrets.

For manual execution, use a dedicated sample database with the DUGRES extension
installed and permission to create tables. The example uses the fixed names
`dugres_ecpg_heap` and `dugres_ecpg_column`, so an interrupted or failed run can
leave those sample tables for inspection. It never drops pre-existing tables
before creating them.

Evidence is retained in `reports/components/ecpg-build.json`, `ecpg-test.json`,
and their logs. The helper uses an existing source-built PostgreSQL 18
installation and records hashes of the actual preprocessor, generated C,
source, and executable. It does not rebuild PostgreSQL. The native test disables
automatic Velox offloading to isolate ECPG and the column access method. Full
Docker packaging, cross-platform toolchains, every ECPG language feature, and
complete product readiness remain separate acceptance requirements.

<!-- SPDX-License-Identifier: MIT -->
# Checked development-schema reconciliation

The pending-row implementation adds `dugres_internal.delta_rows`, its pending
index and `dugres_flush(regclass,integer)` to the existing development storage
schema. `CREATE EXTENSION IF NOT EXISTS` does not add these objects to a volume
whose extension already exists. The internal extension identifier remains
unchanged; this work assigns no product release version.

`sql/dugres-development-schema.sql` is installed by PGXS beside the extension
SQL. The supervisor discovers that asset through the selected PostgreSQL
installation's `pg_config --sharedir`. A missing, empty or symlink asset fails
with reinstall guidance before volume initialization changes. There is no
environment variable that selects an arbitrary migration file.

The supervisor runs the checked migration in the application database on every
bootstrap, including volumes with both previous initialization markers. This
happens under its private Unix socket before normal application TCP startup.
The old initialized-volume early return no longer bypasses schema validation.
Existing data, passwords, extension identity and initialization markers are
retained. This is development-schema reconciliation within the selected
PostgreSQL major, not a PostgreSQL-major upgrade mechanism.

## Transaction and validation rules

One transaction and a database-local advisory lock cover the migration. It
requires the existing extension owner to be the current superuser, and checks
the private schema/recovery catalog's ownership, extension membership and safe
ACLs. The recovery catalog's columns and constraints must match the expected
shape. Private table/column grants, rules, triggers and unexpected definitions
are rejected instead of being silently accepted or reset.

Missing pending objects are created with the expected heap schema and attached
using `ALTER EXTENSION ADD`. Existing pending tables/functions must already be
extension members; an unrelated same-name object is never adopted. Columns,
constraints, indexes and the flush function's type, language, library symbol,
strictness, volatility, parallelism, defaults and security properties are
compared with temporary expected objects built by PostgreSQL itself. Conflicting
overloads and unsafe grants are rejected. A missing pending index can be
recreated on an already validated table; a conflicting index is not replaced.

Indexes and constraints retain their ordinary internal dependencies on the
extension-owned table, matching a fresh `CREATE EXTENSION`. The table and flush
function are direct extension members. This avoids duplicate definitions in
logical dumps and keeps the C catalog membership checks effective.

Any failed validation rolls back all objects or membership changes made by that
migration. Existing conflicting objects/data/grants remain available for the
owner to inspect. No `DROP EXTENSION`, extension recreation, data truncation,
credential rotation or privilege adoption is performed.

The supervisor currently initializes the application database `dugres`. For
another database that already contains this extension, run the installed SQL
explicitly as its extension owner before using the new pending-write kernel:

```sh
psql -X -v ON_ERROR_STOP=1 -d DATABASE_NAME \
  -f "$(pg_config --sharedir)/extension/dugres-development-schema.sql"
```

Do not replace the installed SQL with an unchecked file to bypass a mismatch.
Rebuild/install matching extension assets or resolve the reported ownership,
membership, schema or ACL discrepancy with the database owner.

## Actual native acceptance

`test/development_schema_migration.py` copies binaries/share assets into its own
disposable prefix and never modifies the supplied candidate or accepted legacy
library. It first boots the accepted pre-pending kernel with the exact SQL
fixture from checkpoint `2b4e27f`, creates indexed colstore data, and stops it.
It then swaps only its private library and exercises the actual supervisor
bootstrap with both old markers already present.

`reports/development-schema-candidate2/development-schema-test.json` records
12 passing groups against private diagnostic kernel SHA49336b84, with accepted
legacy kernel SHA472fcb66. The report retains exact library, PostgreSQL tool,
fixture, supervisor, migration and harness hashes. Checks cover retained data
and extension OID, default pending writes and an owned 50-row flush, repeated
idempotence, fresh schema validation, table/function/overload conflicts,
ownership and detached membership, unsafe table/schema ACLs, conflicting and
missing indexes, two real existing-volume bootstraps and an actual
`pg_dump`/`pg_restore` round trip. Failed object/ACL cases preserve their input
objects and roll back newly created migration objects.

The first campaign passed ten groups but failed when its intentionally trimmed
diagnostic prefix lacked `pg_dump`/`pg_restore`; it remains failed evidence.
The completed harness accepts an explicit complete tools prefix only when its
PostgreSQL binary hash exactly matches the candidate's PostgreSQL binary.
Three focused unit tests separately verify asset discovery and safe failures.

The diagnostic candidate has a separately tracked large-batch sealer issue.
This campaign's 50-row flush does not establish large-batch, performance, full
native regression or Docker acceptance. The final integrated kernel requires
its own matching migration/full-profile rerun before current acceptance.

The subsequent integrated kernel7e481708 fixes the large-batch issue and passes all twelve migration groups inside `reports/full-native-mvp-pending2/development-schema-test.json`, together with its complete six-stage native profile. The image-compatible branch can test genuine old SQL/data using the current direct producer when no older library exists; the native profile additionally binds the retained472f library and records that distinct binary explicitly. No product release version is assigned.

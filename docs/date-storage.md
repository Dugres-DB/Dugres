# DATE column storage

New base `date` columns store signed PostgreSQL epoch-day values using the
existing checked integer codec. A segment chooses one, two or four bytes per
value from its actual non-NULL minimum and maximum. Repeated values can use
run-length encoding; the existing NULL bitmap and optional Zstd compression
remain in use. DATE blocks avoid the per-row offset array used by generic
binary values. Different widths coexist across a table's immutable segments.

Dates near January 1, 2000 can fit one byte. January 1, 2050 needs two bytes.
The supported finite date limits and both infinity sentinels need four bytes.
Readers validate both the signed 32-bit representation and PostgreSQL's valid
finite date range. NULL placeholders remain canonical zeros and do not affect
the recorded minimum or maximum. Date domains keep their generic binary path
and normal domain constraint checks.

The reader continues to accept existing DATE blocks written through the prior
binary send/receive path. No table rewrite is required. Older development
binaries cannot read newly packed DATE blocks; downgrading those binaries is
unsupported. The existing internal segment format identifier is unchanged;
this change assigns no product release number.

`test/date_storage.py` requires the caller's disposable PostgreSQL cluster and
filesystem access as its operating-system owner. It checks actual column files,
one/two/four-byte transitions, NULLs, runs, finite limits, infinities, COPY,
committed updates/deletes, rollback, index lookup, encrypted storage and restart.
CRC-correct invalid DATE values must fail with data-corruption errors.

The legacy JSON fixture contains actual outputs retained from the previous
writer. The test preserves their column payloads, rebinding only the envelope's
segment identity and database encoding for its disposable tables. Both fixture
types are locale-independent. It then reads those files through the real table
access method. This establishes compatibility for these PostgreSQL 18 amd64
fixtures; it does not claim cross-architecture storage compatibility.

`reports/date-native/date-storage-test.json` records the verified source and
extension hashes. Existing storage, table-access, recovery and concurrency
regressions also passed with the new native extension. Docker execution remains
separate. Decimal narrowing, predicate block skipping and broader SQL-to-Velox
translation remain open engineering-map requirements.

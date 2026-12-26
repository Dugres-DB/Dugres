<!-- SPDX-License-Identifier: MIT -->
# Psycopg client acceptance

`test/psycopg_integration.py` exercises the actual Psycopg 3 client against a
disposable DUGRES server. It uses the pure-Python Psycopg 3.2.10 wheel and
typing_extensions 4.15.0, with exact public wheel URLs, byte sizes and SHA-256
digests in `test/clients/psycopg-wheels.lock.json`. The preparation helper and
fixture share that single lock. Every installed wheel member is checked before
import, and a new private bytecode cache prevents reuse of unrelated bytecode.
The process must map exactly the selected PostgreSQL installation's libpq, not
just another library reporting the same major version. The current acceptance
requires the selected PostgreSQL 18.7 build.

This establishes runtime client compatibility for that wheel/library pair. It
does not claim the wheels were built from source, broad Python driver coverage,
JDBC/.NET acceptance or a tested product image. It assigns no DUGRES release
number.

## Reproduce the native check

Run as an unprivileged user with the existing PostgreSQL and actual Velox
runtime libraries available. Prepare the two small exact hash-locked public
wheels before running the offline regression:

```sh
source /workspace/scratch/velox-source-arrow-runtime-env.sh
export LD_LIBRARY_PATH=/workspace/scratch/dugres-package/artifacts/opt/pg/lib:$LD_LIBRARY_PATH
python3 tools/build-psycopg-test.py \
  --destination /dev/shm/dugres-full-native/clients/psycopg \
  --reports reports/psycopg-input-preparation
python3 tools/build-psycopg-test.py \
  --destination /dev/shm/dugres-full-native/clients/psycopg --check
python3 test/psycopg_integration.py \
  --pg-prefix /workspace/scratch/dugres-package/artifacts/opt/pg \
  --vexd /dev/shm/dugres-velox-build/build/src/vexd/vexd \
  --client-root /dev/shm/dugres-full-native/clients/psycopg \
  --work-root /dev/shm/dugres-psycopg-tests \
  --reports reports/psycopg-client-run
```

The build helper writes `prepared-inputs.json`, binding the lock, preparation
tool, two wheel files and all extracted members. `--check` and the fixture's
default mode verify these existing inputs without downloading or installing
anything. A missing or changed wheel/member/manifest fails. The fixture retains
`--acquire-client` for explicitly requested standalone setup; automated
regressions use the prepared offline inputs instead.

The Docker build stage prepares them under `/build/client-tests/psycopg` before
cleanup. They remain test-only inputs outside `/opt` and the final binary
artifact copy. The preparation report explicitly leaves runtime execution and
source-build acceptance false; a successful download is not a client test.

The harness starts its own loopback TLS/SCRAM PostgreSQL server and actual
Velox daemon, using the caller's selected native libraries. It generates private
test-only certificates, passwords and a segment key, excludes the secret from
retained logs, and removes the owned cluster after confirmed shutdown. No
existing database or GitHub account is accessed. Use a short absolute work root
for Unix socket limits. Port 55467 is the default and must be free.

## Verified scope

`reports/psycopg-target2/psycopg-test.json` passes 13 check groups against
extension SHA-256
`472fcb66e0c685605eec42936721e8ae833c928bd0db64f0cb6b858350450ec1`.
Its actual selected libpq SHA-256 is
`59ef71b374b61b3158f868cf44ece893bd6593e859e8f6be80614fdefb296277`.
The report also binds the PostgreSQL binary, actual daemon, harness and client
wheel inputs. Its owned PostgreSQL server and daemon stopped successfully.
`reports/psycopg-acquire-target/psycopg-test.json` independently passes the same
13 groups after the harness acquires and verifies both wheels into a fresh
temporary client root through `--acquire-client`.

The later refactored fixture passes the same 13 groups in
`reports/psycopg-offline-prepared/psycopg-test.json`, with external input
acquisition blocked and no `--acquire-client`. Its prepared-input manifest
SHA-256 is `5d5288ca1cd12b7342217cc570fddeec73abc3d2229b8a071e2ed2c2be6c895c`.
The preparation report in `reports/psycopg-prepared-inputs` records 96 verified
input files. Its separate five-group negative check rejects a changed wheel,
installed member or manifest and absent offline inputs; verification neither
downloads missing bytes nor creates an empty replacement client root.

The check covers:

* Verified TLS and a SCRAM application role, plus rejected wrong-password,
  unrelated-CA and plaintext connections.
* Both text and binary typed reads on heap and encrypted colstore, with int16
  and int64 bounds, exact constrained/unconstrained numerics, numeric NaN and
  Infinity, floating nonfinite values, NULLs, Unicode, wide TOAST values, bytea,
  DATE, timestamp/timestamptz, UUID, Boolean, arrays and JSONB.
* Actual server prepared parameter queries in text and binary result modes.
* Text and binary COPY input/output with explicitly selected binary field
  types, 256 rows per mode and table, and exact reconstructed values.
* Application rollback, nested savepoint rollback after SQLSTATE 23505, outer
  transaction commit, SQLSTATE 22012/42P01 errors and following-command recovery.
* A named binary server cursor with bounded fetches, backward positioning and
  exact heap/column row equality.
* A real active-query cancellation through `cancel_safe`, server statement
  timeout, SQLSTATE 57014 and successful reuse of the connection afterward.
* One whitelisted integer aggregate with 256 matching rows that actually
  executes through the Velox CustomScan and agrees with native PostgreSQL.
* Final heap/column equality and encrypted segment metadata, followed by actual
  PostgreSQL shutdown/restart and a new TLS/SCRAM client reading all 517 rows.

The driver suite is a standalone native check. Adding it to a full coordinator
or Docker lane requires retaining these exact client inputs and rerunning that
lane against the final kernel/source inventory. The earlier complete native
checkpoint is not retroactively changed by a later driver result. Source changes
require a new matching full run; unsupported driver APIs and other drivers keep
their own acceptance requirements.

The complete integrated profile now stages these inputs offline and passes all thirteen driver groups in `reports/full-native-mvp-pending2/components/psycopg-test.json`, using source-built Arrow for the daemon and the selected native libpq. The same profile passes all six stages against kernel7e481708. The Docker recipe has preparation wiring; actual image execution remains unrun.

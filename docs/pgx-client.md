# Go pgx client acceptance

DUGRES tests the actual acquired pgx Go client against a disposable, source-built PostgreSQL server with the DUGRES column access method. The client is built from the immutable pgx commit in `tools/dependencies/sources.lock.json`, rather than a substitute driver or mock server. This verifies part of F38; it does not complete the full client matrix.

`tools/build-pgx-acceptance.py` verifies the acquired Git tree and exports it into a private build directory. A separate generated Go module uses a local module replacement pointing to that export. It leaves the acquired tree and upstream `go.mod` unchanged. The official Go SDK archive is checked against `tools/build-prometheus.lock.json`; every reused SDK input is compared to that archive. Public Go module checksums and `go mod verify` cover downloaded dependencies. The compiler uses one worker, a bounded Go memory target, `CGO_ENABLED=0`, `-trimpath`, and `-buildvcs=false`.

Run the native checks as an unprivileged OS user with the DUGRES PostgreSQL installation available:

```sh
python3 tools/build-pgx-acceptance.py
python3 test/pgx_integration.py
```

Both scripts accept explicit paths for other build environments. The default build cache lives in `/dev/shm`; the small client is retained under `/workspace/scratch/dugres-pgx-acceptance`. Keep the extension binary stable throughout the integration run. The harness hashes it immediately before server launch and rejects any change during acceptance.

The integration creates its own PostgreSQL cluster on TCP port 55454, a local certificate authority and server certificate, a SCRAM application role without superuser privileges, private password files, and an encrypted segment key. It checks:

- Verified TLS and actual server rejection of a wrong SCRAM password, an untrusted CA, and an incorrect certificate hostname.
- Real heap and `colstore` tables with both signed 64-bit limits, DATE values exercising signed one-, two-, and four-byte storage, positive and negative infinity, and NULL dates.
- Exact decimal values, binary byte strings, UTF-8 text, and integer arrays containing NULL elements, returned in the binary wire format through named extended-protocol prepared statements.
- Binary `COPY` of 257 rows into each access method, commits, nested transaction/savepoint rollback, and full transaction rollback.
- Context cancellation delivered to the real server and reuse of the same connection and backend afterward.
- Encrypted segment metadata and equality of every heap and column row before and after a real PostgreSQL restart.

The generated JSON and text evidence lives in `reports/components/pgx-*`. It records the locked pgx source commit, checked SDK provenance, module checks, client/source hashes, and the actual loaded DUGRES extension hash. Test credentials, private keys, and the cluster are removed after the server stops. A failed server stop retains its private directory for recovery.

Automatic Velox offloading is explicitly disabled for this acceptance. These checks prove this native driver and access-method path, not Velox SQL pushdown, the other F38 drivers, a complete Docker image, a registry publication, license approval, or production readiness. No DUGRES release version is assigned.

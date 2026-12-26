# PgBouncer integration

`tools/build-pooler.sh` verifies the locked PgBouncer, libevent and c-ares Git
checkouts, then builds their actual sources in user-owned scratch space. It
extracts checksum-pinned Debian autoconf build tools without writing to system
directories. OpenSSL uses the existing native system library. The resulting
development installation defaults to `/workspace/scratch/dugres-pooler`.

```sh
source /workspace/scratch/native-env.sh
tools/build-pooler.sh all
```

`build` compiles the components; `test` verifies an existing binary.
`DUGRES_POOLER_PREFIX`, `DUGRES_POOLER_BUILD_ROOT`, and
`DUGRES_CLIENT_PYTHON` select the installation, scratch space and Python
environment. `DUGRES_PG_PREFIX` selects PostgreSQL for the test.
`DUGRES_POOLER_AUTOTOOLS=system` uses and records the image's declared
autotools instead of extracting the standalone development build tools.
The test uses the actual installed pg8000 client.

The test starts disposable PostgreSQL and PgBouncer processes on loopback
ports 55438 and 56438. It creates a non-superuser application role with a fresh
random password, uses real SCRAM verifiers, verifies valid and invalid logins,
and requires TLS with certificate and hostname verification. It exercises
commit, rollback, six concurrent clients sharing two backend connections, and
named protocol prepared statements with transaction pooling. Administration
uses a private Unix socket; TCP access to the administration database is
rejected. Generated credentials and certificates are removed with the test
cluster. Server logs are checked for authentication secrets before evidence
is retained under `reports/components`.

`deploy/pgbouncer.ini.template` provides loopback defaults, transaction pooling,
SCRAM authentication and required client TLS. Render its paths and endpoint,
supply owner-readable SCRAM verifier and private key files, and restrict access
to the socket directory before deployment. It contains no default password.

These checks verify the native development integration. They do not publish a
product release or establish production capacity, failover, or certificate
renewal behavior.

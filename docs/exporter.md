# PostgreSQL metrics exporter

`tools/build-exporter.py` builds the real `postgres_exporter` source acquired
at its immutable pin in `tools/dependencies/sources.lock.json`. It verifies the
source origin, commit, tracked files, and submodules before exporting a build
tree. Reused build directories also verify immutable input contents and types
against a fresh Git object export. Its private Go toolchain is pinned by official archive SHA-256 in
`tools/build-exporter.lock.json`; the selected Go 1.27 line follows upstream's
`.promu.yml`. Go module resolution uses the acquired `go.sum` and the public
checksum database. The build runs `go mod verify` and retains module build
information.

Build concurrency is one, with a 256 MiB Go runtime memory target. The script
stops only its own build process group if the shared environment approaches
its memory or filesystem reserve. Rerunning reuses completed module and build
caches. It installs a static exporter executable in a user-owned prefix.

`python3 test/exporter_integration.py` exercises that executable against a
disposable PostgreSQL 18 server on port 55441. The exporter listens only on
127.0.0.1:19187. A dedicated `pg_monitor` role authenticates with SCRAM using a
private password file. The endpoint uses a generated certificate whose SAN is
verified by the client, plus bcrypt HTTP basic authentication. Missing and
incorrect HTTP credentials must return 401; valid credentials must return 200.

The test commits 111 real marker rows and verifies `pg_up=1`, positive committed
transaction counts, and at least 111 inserted tuples in the actual database
statistics. PostgreSQL's inserted-tuple statistic can include additional
catalog writes; the test therefore also checks the marker table's exact row
count separately. A saved Prometheus exposition and component logs provide
evidence of the scrape. Secrets and disposable servers are removed afterward.

Evidence is under `reports/components/exporter-build.json`,
`exporter-test.json`, `exporter-build-info.txt`, and related logs. This native
component check does not establish a deployed Prometheus server, alert rules,
OpenTelemetry, full DUGRES operator instrumentation, Docker packaging, or the
required full dependency license audit.

The authentication test currently requires Python 3.12 with libcrypt's bcrypt
support. This is a development test prerequisite, not an exporter runtime
dependency.

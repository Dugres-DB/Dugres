# Prometheus integration

`tools/build-prometheus.py` builds the locked upstream Prometheus server,
including its React and Mantine web applications. It exports and verifies the
real acquired Git objects, uses the two upstream frozen pnpm lockfiles, builds
and compresses the actual JavaScript assets, and compiles the server with
`builtinassets`. The Go dependency graph includes upstream service discovery;
it is not replaced with a reduced server or synthetic metrics service.

The build tools are SHA-256 or npm-integrity locked in
`tools/build-prometheus.lock.json`. Go modules remain governed by upstream
`go.sum`, with the public checksum database enabled and `go mod verify` run
after compilation. Module checksums establish integrity; they do not approve
the dependencies' licenses. The component report keeps native compilation,
runtime acceptance, Docker packaging, and license approval separate.

Build and test in an unprivileged development environment:

```sh
python3 tools/build-prometheus.py
/workspace/scratch/dugres-client-venv/bin/python test/prometheus_integration.py
```

The native defaults use `/dev/shm/dugres-prometheus-build` for temporary source,
compiler, npm, pnpm, and Go caches. `--source-root`, `--work-root`, `--prefix`,
`--archive-root`, and `--reports` allow other environments to select explicit
locations. The helper clears inherited registry credentials and scopes XDG,
npm, and Go cache paths to its work directory. Its resource guard stops the
child process group before exhausting the configured filesystem or shared
memory reserve. Completed caches are retained for a later retry. The full
Prometheus build needs substantial temporary space for its upstream Go
dependency graph.

`--phase ui` builds both upstream applications without compiling the server.
`--phase server` reuses their existing generated assets and does not require
Node or pnpm to remain installed. Use that mode only with the corresponding
verified source build workspace or its verified asset checkpoint. It checks
for both applications and records every asset's digest; it cannot infer which
earlier command produced arbitrary files copied into that directory. The
server phase now requires the retained UI attestation and compares every
asset path, size and hash before extracting tools or replacing build reports.
The retained initial UI evidence explicitly records reconstruction from the
actual build logs and verified asset checkpoint; overwritten tool-version
output is not represented as a newly observed version command.

The acceptance test starts disposable real PostgreSQL, `postgres_exporter`,
and Prometheus processes. The exporter connects with a dedicated `pg_monitor`
role using SCRAM and certificate-verified TLS. Prometheus scrapes the exporter
with certificate-verified TLS and a password file for HTTP Basic
authentication. The test rejects missing and incorrect HTTP credentials,
checks actual inserted-row statistics through PromQL, and compares served
JavaScript against both built application manifests. It restarts Prometheus
and queries a sample at its original time before the restart, so newly scraped
samples cannot satisfy the persistence check. Stopping the actual database
must produce `pg_up = 0` and a firing `DugresDatabaseUnavailable` alert;
restarting the database must recover the scrape and resolve the alert.

The disposable test binds ports 55447, 19189, and 19090 to loopback only.
Prometheus's query API uses loopback HTTP in this fixture. This is not a
configuration for exposing that API remotely. Secrets and the temporary
private certificate key are removed after all test processes stop. Durable
logs are checked for credential leakage and redacted before writing.

Native component evidence does not establish a completed DUGRES Docker image,
high availability, a published registry image, or full production readiness.


The build checkpoints Go action metadata and the largest 384 MiB of immutable
compiled cache outputs into the selected archive directory. It restores those
entries after a temporary-workspace loss. This is a partial compiler cache;
missing outputs are compiled normally. Module integrity checks remain enabled.
`tools/dependencies/checkpoint_go_cache.py` also supports explicit capture and
restore. A real compiler fixture verifies cache reuse and rejects a modified
archive before publishing any restored entry.

The packaged `dugres-service prometheus` launcher is exercised by
`test/prometheus_launcher_integration.py`. It generates private scrape and rule
configuration, runs the actual source-built binary with verified exporter TLS,
protects its API with independent TLS/HTTP credentials, and verifies a real
outage alert and resolution. It also rejects incomplete remote listener
security settings. The one-image operations overlay includes this service;
see [deployment configuration](operations-deployment.md).

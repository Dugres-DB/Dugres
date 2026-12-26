# Operations programs in the image

`tools/build-image-operations.sh build` builds the real acquired PgBouncer,
libevent, c-ares, pgBackRest, libxml2, and postgres_exporter sources with the
image's own Ubuntu compiler and libraries. Pooling uses OpenSSL and c-ares;
backup uses PostgreSQL's libpq and compression libraries. The exporter uses
the checksum-locked Go SDK and verifies its acquired Go module checksums.

The build exports immutable Git objects into separate build directories,
including each pinned recursive submodule. Reusing a build directory verifies
every exported input's contents, file type, executable bits and symlink target
against a fresh export. Generated build outputs may remain in that directory;
they do not replace verification of source inputs. Acquisition checkout edits
and incomplete submodules fail before compilation. The source-export unit
tests create actual local Git repositories and exercise these checks.

The image uses its declared system autotools packages. The standalone pooler
build defaults to checksum-pinned development autotools instead; set
`DUGRES_POOLER_AUTOTOOLS=system` to use the current toolchain. System build-tool
versions and hashes are recorded. Ubuntu packages are not yet locked to a
repository snapshot.

The installed programs are `/opt/dugres/bin/pgbouncer`, `pgbackrest`, and
`postgres_exporter`. Component reports record their SHA-256 hashes, and the
operations build report requires those hashes to match the packaged files.
The runtime closure collector inspects all three programs with the other
database executables. Upstream source and Go module/toolchain notices are
collected before temporary operations build trees are removed. This notice
collection does not replace the required complete license audit.

`tools/build-image-operations.sh test` runs real pooling, encrypted backup and
WAL recovery, exporter scraping, and launcher integration tests with the
packaged programs and PostgreSQL installation. It checks test success and
binary hashes, including the installed launcher's hash, before marking its
own evidence verified. Services use separate containers or explicit launcher
invocations; compiling their programs does not start them automatically.

The retained native reports under `reports/components/image-operations-native`
exercise this test orchestration with the existing source-built native
programs. They explicitly identify that scope. They are not evidence that the
complete Ubuntu image has been built. The complete Docker test target,
runtime smoke test, full source/runtime license gates, registry publication,
and pull/start timing remain separate acceptance steps.

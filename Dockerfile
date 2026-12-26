# syntax=docker/dockerfile:1.7
# SPDX-License-Identifier: MIT
ARG BASE_IMAGE=ubuntu:24.04@sha256:261d8cb462e9e7dba34577fd5e443220b1d9cc650157958bbab4523a5c5124e2
FROM ${BASE_IMAGE} AS toolchain
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake ninja-build curl ca-certificates git patch pkg-config python3 python3-venv \
    bison flex m4 perl autoconf automake libtool openssl libssl-dev liblz4-dev libzstd-dev libedit-dev libxml2-dev \
    libboost-atomic-dev libboost-context-dev libboost-date-time-dev libboost-filesystem-dev \
    libboost-program-options-dev libboost-regex-dev libboost-system-dev libboost-thread-dev \
    libdouble-conversion-dev libevent-dev libgflags-dev libxxhash-dev libsnappy-dev libbz2-dev zlib1g-dev \
    libgrpc++-dev protobuf-compiler-grpc libabsl-dev libre2-dev libthrift-dev libxsimd-dev \
    protobuf-compiler libprotobuf-dev protobuf-c-compiler libprotobuf-c-dev \
    && rm -rf /var/lib/apt/lists/*

FROM toolchain AS engine-sources
COPY tools/dependencies /src/dugres/tools/dependencies
RUN --mount=type=secret,id=build_ca \
    if [ -f /run/secrets/build_ca ]; then export GIT_SSL_CAINFO=/run/secrets/build_ca SSL_CERT_FILE=/run/secrets/build_ca; fi \
    && python3 /src/dugres/tools/dependencies/fetch_sources.py \
       --destination /workspace/dependencies --report /workspace/dependencies/build-acquisition.json \
       --submodules --jobs 1 --name arrow --name velox --name googletest \
       --name pgaudit --name pgvector --name hypopg --name pg-cron --name pg-partman --name pgtap \
       --name pgbouncer --name libevent --name c-ares --name pgbackrest --name libxml2 --name postgres-exporter --name prometheus \
       --name pgx --name node-postgres

FROM engine-sources AS arrow
ARG BUILD_JOBS=1
ENV DUGRES_ARROW_CHECKOUT=/workspace/dependencies/arrow \
    DUGRES_ARROW_WORK_DIR=/build/arrow \
    DUGRES_ARROW_PREFIX=/opt/arrow \
    DUGRES_COMPONENT_REPORT_ROOT=/build/reports/components
RUN DUGRES_BUILD_JOBS=${BUILD_JOBS} /src/dugres/tools/dependencies/build_arrow.sh build

FROM toolchain AS postgres
ARG PG_VERSION=18.7
ARG PG_SHA256=441dfae4280cae3e0425e5f876f80559fb0731c140f1aae22b3e5a54d0411bfd
RUN --mount=type=secret,id=build_ca \
    if [ -f /run/secrets/build_ca ]; then export CURL_CA_BUNDLE=/run/secrets/build_ca; fi \
    && cd /tmp \
    && curl --fail --show-error --location --retry 3 \
       "https://ftp.postgresql.org/pub/source/v${PG_VERSION}/postgresql-${PG_VERSION}.tar.bz2" \
       --output postgres.tar.bz2 \
    && printf '%s  postgres.tar.bz2\n' "$PG_SHA256" | sha256sum --check - \
    && tar -xjf postgres.tar.bz2 && cd "postgresql-${PG_VERSION}" \
    && ./configure --prefix=/opt/pg --with-openssl --with-lz4 --with-zstd \
       --with-libxml --with-libedit-preferred --without-icu --without-zlib \
    && make -j4 world-bin && make install-world-bin \
    && install -m644 COPYRIGHT /opt/pg/share/LICENSE.postgresql \
    && cd / && rm -rf "/tmp/postgresql-${PG_VERSION}" /tmp/postgres.tar.bz2

# Optional client services are packaged independently of native compilation.
# Every Python artifact is pinned by a release hash in the client lock file.
FROM toolchain AS client-runtime
RUN --mount=type=secret,id=build_ca \
    --mount=type=bind,source=requirements-clients.lock,target=/tmp/requirements-clients.lock \
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi \
    && python3 -m venv --copies /opt/dugres/python \
    && /opt/dugres/python/bin/python -m pip install --no-cache-dir --no-compile \
       --only-binary=:all: --require-hashes -r /tmp/requirements-clients.lock \
    && /opt/dugres/python/bin/python -m pip check

FROM engine-sources AS build
ARG BUILD_JOBS=1
ENV PATH=/build/toolchains/go/bin:/opt/pg/bin:$PATH \
    LD_LIBRARY_PATH=/opt/pg/lib \
    DUGRES_DEPENDENCIES_ROOT=/workspace/dependencies \
    DUGRES_EXTENSIONS_BUILD_ROOT=/build/components/extensions \
    DUGRES_COMPONENT_REPORT_ROOT=/build/reports/components \
    DUGRES_IMAGE_CLIENT_TEST_ROOT=/build/client-tests
COPY --from=client-runtime /opt/dugres/python /opt/dugres/python
COPY --from=arrow /opt/arrow /opt/arrow
COPY --from=arrow /build/reports/components /build/reports/components
RUN --mount=type=secret,id=build_ca \
    --mount=from=postgres,source=/opt/pg,target=/mnt/pg \
    --mount=type=bind,source=.,target=/input \
    if [ -f /run/secrets/build_ca ]; then export CURL_CA_BUNDLE=/run/secrets/build_ca SSL_CERT_FILE=/run/secrets/build_ca GIT_SSL_CAINFO=/run/secrets/build_ca; fi \
    && cp -a /mnt/pg /opt/pg && mkdir -p /src/dugres \
    && cp -a /input/. /src/dugres/ \
    && DUGRES_VELOX_WORK_DIR=/build/velox-source /src/dugres/tools/dependencies/build_velox.sh prepare \
    && cmake -S /src/dugres -B /build -G Ninja -C /src/dugres/tools/dependencies/velox.cmake \
       -DCMAKE_INSTALL_PREFIX=/opt/dugres -DCMAKE_PREFIX_PATH='/opt/arrow;/opt/pg' \
       -DDUGRES_ARROW_ROOT=/opt/arrow -DDUGRES_ARROW_SOURCE_ROOT=/workspace/dependencies/arrow \
       -DDUGRES_REQUIRE_FLIGHT_SQL=ON -DDUGRES_WITH_ARROW=ON -DDUGRES_WITH_VELOX=ON \
       -DDUGRES_VELOX_SOURCE_ROOT=/build/velox-source/source \
       -DCMAKE_INSTALL_RPATH='$ORIGIN/../lib;/opt/arrow/lib;/opt/pg/lib' \
    && cmake --build /build --parallel ${BUILD_JOBS} && cmake --install /build \
    && PG_CONFIG=/opt/pg/bin/pg_config DUGRES_EXTENSIONS_JOBS=${BUILD_JOBS} /src/dugres/tools/build-extensions.sh build \
    && make -C /src/dugres/src/pvbridge PG_CONFIG=/opt/pg/bin/pg_config -j${BUILD_JOBS} \
    && make -C /src/dugres/src/pvbridge PG_CONFIG=/opt/pg/bin/pg_config install \
    && /src/dugres/tools/build-image-operations.sh build \
    && pg_extension_libdir=$(/opt/pg/bin/pg_config --pkglibdir) \
    && python3 /src/dugres/tools/dependencies/collect_runtime_libraries.py \
       --output /opt/dugres/lib --report /build/reports/components/runtime-libraries.json \
       --notices /opt/dugres/share/third-party/runtime-packages \
       --source-root acquired=/workspace/dependencies --source-root velox-dependencies=/build/_deps \
       --source-root go-toolchain=/build/components/operations/exporter-tools/go \
       --source-root go-modules=/build/components/operations/exporter/modules \
       --source-root prometheus-go-modules=/build/components/operations/prometheus/go-modules \
       --source-root prometheus-ui=/build/components/operations/prometheus/source/web/ui \
       --keep-prefix /opt/arrow --keep-prefix /opt/pg --keep-prefix /opt/dugres \
       /opt/dugres/bin/vexd /opt/dugres/bin/dugres-segment /opt/dugres/lib/libdugresodbc.so \
       /opt/dugres/bin/pgbouncer /opt/dugres/bin/pgbackrest /opt/dugres/bin/postgres_exporter /opt/dugres/bin/prometheus \
       /opt/arrow/lib/libarrow.so /opt/arrow/lib/libparquet.so \
       /opt/arrow/lib/libarrow_flight.so /opt/arrow/lib/libarrow_flight_sql.so \
       /opt/pg/bin/postgres /opt/pg/bin/psql /opt/pg/bin/pg_dump /opt/pg/bin/pg_basebackup \
       "${pg_extension_libdir}/dugres.so" "${pg_extension_libdir}/vector.so" \
       "${pg_extension_libdir}/pgaudit.so" "${pg_extension_libdir}/hypopg.so" \
       "${pg_extension_libdir}/pg_cron.so" "${pg_extension_libdir}/pg_partman_bgw.so" \
    && install -m 755 /src/dugres/tools/entrypoint.sh /opt/dugres/bin/dugres-entrypoint \
    && install -m 755 /src/dugres/tools/supervise.py /opt/dugres/bin/dugres-supervise \
    && install -m 755 /src/dugres/tools/backup_manager.py /opt/dugres/bin/backup_manager.py \
    && install -m 755 /src/dugres/tools/dugres-ctl /opt/dugres/bin/dugres-ctl \
    && install -m 755 /src/dugres/tools/dugres-service.py /opt/dugres/bin/dugres-service \
    && install -m 755 /src/dugres/tools/client-entrypoint.py /opt/dugres/bin/dugres-flight \
    && install -m 755 /src/dugres/tools/client-entrypoint.py /opt/dugres/bin/dugres-load \
    && mkdir -p /opt/dugres/etc /opt/dugres/share/python/src \
    && cp -a /src/dugres/src/flight /src/dugres/src/load /opt/dugres/share/python/src/ \
    && cp /src/dugres/requirements-clients.lock /opt/dugres/share/ \
    && cp /src/dugres/deploy/postgresql.conf.template /opt/dugres/etc/postgresql.conf.template \
    && cp /src/dugres/versions.lock /src/dugres/LICENSE /opt/dugres/share/ \
    && cp /workspace/dependencies/build-acquisition.json /build/reports/components/ \
    && mkdir -p /build/toolchains \
    && mv /build/components/operations/prometheus/tools/go /build/toolchains/go \
    && /build/toolchains/go/bin/go version > /build/reports/components/test-go-toolchain.txt \
    && python3 /src/dugres/tools/build-psycopg-test.py --destination /build/client-tests/psycopg --reports /build/reports/components \
    && rm -rf /build/components/operations \
    && chmod -R a+rX /src/dugres /build /opt/dugres /opt/arrow \
    && python3 /src/dugres/tools/build-test-python.py --prefix /build/test-python --reports /build/reports/components \
    && useradd --create-home --uid 999 postgres \
    && install -d -o postgres -g postgres /var/lib/postgresql/data \
       /var/run/dugres /var/lib/dugres/archive /var/lib/dugres/spill /var/lib/dugres/backuprepo /var/lib/dugres/prometheus /build/reports \
    && chown -R postgres:postgres /build \
    && chmod 700 /var/lib/postgresql/data /var/run/dugres /var/lib/dugres/spill /var/lib/dugres/backuprepo /var/lib/dugres/prometheus

# Test clients and the locked Go SDK survive cleanup outside the final /opt copy.
FROM build AS test
USER postgres
RUN python3 /src/dugres/tools/ci/full-regression.py

FROM toolchain AS scanners
ARG SYFT_VERSION=1.18.1
ARG SYFT_LINUX_AMD64_SHA256=066c251652221e4d44fcc4d115ce3df33a91769da38c830a8533199db2f65aab
ARG SCANCODE_VERSION=32.3.3
RUN --mount=type=secret,id=build_ca \
    --mount=type=bind,source=policy/scancode-constraints.txt,target=/tmp/scancode-constraints.txt \
    if [ -f /run/secrets/build_ca ]; then export CURL_CA_BUNDLE=/run/secrets/build_ca PIP_CERT=/run/secrets/build_ca; fi \
    && apt-get update && apt-get install -y --no-install-recommends python3-dev \
    && rm -rf /var/lib/apt/lists/* \
    && test "$(dpkg --print-architecture)" = amd64 \
    && curl --fail --show-error --location --retry 3 \
       "https://github.com/anchore/syft/releases/download/v${SYFT_VERSION}/syft_${SYFT_VERSION}_linux_amd64.tar.gz" \
       --output /tmp/syft.tar.gz \
    && printf '%s  /tmp/syft.tar.gz\n' "$SYFT_LINUX_AMD64_SHA256" | sha256sum --check - \
    && tar -xzf /tmp/syft.tar.gz -C /usr/local/bin syft && rm /tmp/syft.tar.gz \
    && python3 -m venv /opt/scancode \
    && /opt/scancode/bin/pip install --no-cache-dir --constraint /tmp/scancode-constraints.txt \
       "scancode-toolkit==${SCANCODE_VERSION}" \
    && /opt/scancode/bin/pip check

FROM scratch AS scanner-binaries
COPY --from=scanners /usr/local/bin/syft /syft

FROM ${BASE_IMAGE} AS runtime-base
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    libssl3t64 liblz4-1 libzstd1 libedit2 libxml2 libprotobuf32t64 \
    libprotobuf-c1 libgomp1 libstdc++6 libgcc-s1 python3 tini ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 999 postgres \
    && install -d -o postgres -g postgres /var/lib/postgresql/data \
       /var/run/dugres /var/lib/dugres/archive /var/lib/dugres/spill /var/lib/dugres/backuprepo /var/lib/dugres/prometheus \
    && chmod 700 /var/lib/postgresql/data /var/run/dugres /var/lib/dugres/spill /var/lib/dugres/backuprepo /var/lib/dugres/prometheus

FROM runtime-base AS sbom
RUN --network=none --mount=from=scanners,source=/opt/scancode,target=/opt/scancode \
    --mount=from=scanner-binaries,source=/syft,target=/usr/local/bin/syft \
    --mount=type=bind,source=.,target=/audit/source \
    export SCANCODE_CACHE=/tmp/scancode-cache SCANCODE_LICENSE_INDEX_CACHE=/tmp/scancode-license-index SYFT_CHECK_FOR_APP_UPDATE=false \
    && mkdir -p /audit/reports \
    && syft dir:/audit/source -o cyclonedx-json=/audit/reports/syft-source-sbom.json \
    && python3 /audit/source/tools/ci/project_sbom.py \
       /audit/reports/syft-source-sbom.json /audit/source /audit/reports/source-sbom.json \
       --version development \
    && python3 /audit/source/tools/ci/scan_source.py /opt/scancode/bin/scancode \
       /audit/source /audit/reports/source-sbom.json /audit/reports/source-scan.json --processes 2 \
    && python3 /audit/source/tools/ci/license_gate.py \
       /audit/reports/source-sbom.json /audit/reports/source-scan.json \
       /audit/source/policy/allowed-licenses.txt --scope project \
       --source-manifest /audit/source/policy/source-license.json \
       --reference-manifest /audit/source/policy/source-references.json \
       --report /audit/reports/license-report.txt \
    && rm -rf /tmp/scancode-cache /tmp/scancode-license-index

FROM scratch AS binary-artifacts
COPY --from=build /opt /opt

FROM scratch AS test-artifacts
COPY --from=test /build/reports /reports

FROM scratch AS audit-artifacts
COPY --from=sbom /audit/reports /reports

FROM runtime-base AS runtime
RUN --mount=from=binary-artifacts,source=/opt/pg,target=/mnt/pg \
    --mount=from=binary-artifacts,source=/opt/dugres,target=/mnt/dugres \
    --mount=from=binary-artifacts,source=/opt/arrow,target=/mnt/arrow \
    --mount=from=test-artifacts,source=/reports,target=/mnt/tests \
    --mount=from=audit-artifacts,source=/reports,target=/mnt/audit \
    --mount=type=bind,source=.,target=/mnt/source \
    cp -a /mnt/pg /opt/pg && cp -a /mnt/dugres /opt/dugres && cp -a /mnt/arrow /opt/arrow \
    && mkdir -p /opt/dugres/share/reports \
    && cp -a /mnt/tests /opt/dugres/share/reports/tests \
    && cp -a /mnt/audit /opt/dugres/share/reports/source-audit \
    && cp -a /mnt/source /opt/dugres/share/source \
    && chmod -R a+rX /opt/dugres
ENV PATH=/opt/pg/bin:/opt/dugres/bin:$PATH \
    LD_LIBRARY_PATH=/opt/dugres/lib:/opt/pg/lib \
    PGDATA=/var/lib/postgresql/data \
    DUGRES_SOCKET=/var/run/dugres/vexd.sock \
    DUGRES_MEMORY_LIMIT=268435456
USER postgres
VOLUME ["/var/lib/postgresql/data", "/var/lib/dugres/archive"]
EXPOSE 5432 6432 8815 9187 9090
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/dugres/bin/dugres-entrypoint"]
LABEL org.opencontainers.image.title="DUGRES" \
    org.opencontainers.image.version="development" \
    org.opencontainers.image.description="DUGRES development integration with required Velox and source-built Arrow"

# The strict release target audits every runtime package, including OS libraries.
# Ubuntu's GPL/LGPL packages cause this target to fail under the requested policy.
FROM runtime-base AS release-check
RUN --network=none --mount=from=scanner-binaries,source=/syft,target=/usr/local/bin/syft \
    --mount=from=runtime,target=/audit/runtime \
    --mount=type=bind,source=.,target=/audit/source \
    SYFT_CHECK_FOR_APP_UPDATE=false syft dir:/audit/runtime -o cyclonedx-json=/audit/runtime-sbom.json \
    && python3 /audit/source/tools/ci/license_gate.py /audit/runtime-sbom.json \
       /audit/runtime/opt/dugres/share/reports/source-audit/source-scan.json \
       /audit/source/policy/allowed-licenses.txt --scope runtime \
       --source-manifest /audit/source/policy/source-license.json

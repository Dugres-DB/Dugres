#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Resolve public upstream HEADs once into an immutable source acquisition lock."""

import concurrent.futures
import json
import os
from pathlib import Path
import re
import subprocess
import sys


# Repository heads are used only by this maintenance command. Product fetches
# consume the immutable commits written to sources.lock.json instead.
SOURCES = [
    ("postgresql", "postgres/postgres", "PostgreSQL", "database"),
    ("velox", "facebookincubator/velox", "Apache-2.0", "engine"),
    ("arrow", "apache/arrow", "Apache-2.0", "gateway"),
    ("protobuf", "protocolbuffers/protobuf", "BSD-3-Clause", "engine"),
    ("protobuf-c", "protobuf-c/protobuf-c", "BSD-2-Clause", "bridge"),
    ("grpc", "grpc/grpc", "Apache-2.0", "gateway"),
    ("folly", "facebook/folly", "Apache-2.0", "engine"),
    ("abseil", "abseil/abseil-cpp", "Apache-2.0", "engine"),
    ("fmt", "fmtlib/fmt", "MIT", "engine"),
    ("glog", "google/glog", "BSD-3-Clause", "engine"),
    ("gflags", "gflags/gflags", "BSD-3-Clause", "engine"),
    ("double-conversion", "google/double-conversion", "BSD-3-Clause", "engine"),
    ("re2", "google/re2", "BSD-3-Clause", "engine"),
    ("boost", "boostorg/boost", "BSL-1.0", "engine"),
    ("xsimd", "xtensor-stack/xsimd", "BSD-3-Clause", "engine"),
    ("roaring", "RoaringBitmap/CRoaring", "Apache-2.0", "storage"),
    ("jemalloc", "jemalloc/jemalloc", "BSD-2-Clause", "engine"),
    ("snappy", "google/snappy", "BSD-3-Clause", "storage"),
    ("simdjson", "simdjson/simdjson", "Apache-2.0", "engine"),
    ("openssl", "openssl/openssl", "Apache-2.0", "database"),
    ("libxml2", "GNOME/libxml2", "MIT", "database"),
    ("lz4", "lz4/lz4", "BSD-2-Clause", "storage"),
    ("zstd", "facebook/zstd", "BSD-3-Clause", "storage"),
    ("pgaudit", "pgaudit/pgaudit", "PostgreSQL", "extension"),
    ("pgvector", "pgvector/pgvector", "PostgreSQL", "extension"),
    ("hypopg", "HypoPG/hypopg", "PostgreSQL", "extension"),
    ("pg-cron", "citusdata/pg_cron", "PostgreSQL", "extension"),
    ("pg-partman", "pgpartman/pg_partman", "PostgreSQL", "extension"),
    ("pgtap", "theory/pgtap", "PostgreSQL", "test"),
    ("pgbouncer", "pgbouncer/pgbouncer", "ISC", "operations"),
    ("libevent", "libevent/libevent", "BSD-3-Clause", "operations"),
    ("c-ares", "c-ares/c-ares", "MIT", "operations"),
    ("pgbackrest", "pgbackrest/pgbackrest", "MIT", "operations"),
    ("patroni", "patroni/patroni", "MIT", "operations"),
    ("etcd", "etcd-io/etcd", "Apache-2.0", "operations"),
    ("tini", "krallin/tini", "MIT", "operations"),
    ("prometheus", "prometheus/prometheus", "Apache-2.0", "operations"),
    ("postgres-exporter", "prometheus-community/postgres_exporter", "Apache-2.0", "operations"),
    ("opentelemetry", "open-telemetry/opentelemetry-collector", "Apache-2.0", "operations"),
    ("pgwatch", "cybertec-postgresql/pgwatch", "BSD-3-Clause", "operations"),
    ("pgadmin", "pgadmin-org/pgadmin4", "PostgreSQL", "operations"),
    ("googletest", "google/googletest", "BSD-3-Clause", "test"),
    ("benchmark", "google/benchmark", "Apache-2.0", "test"),
    ("sqllogictest", "risinglightdb/sqllogictest-rs", "Apache-2.0", "test"),
    ("sqlancer", "sqlancer/sqlancer", "MIT", "test"),
    ("afl", "AFLplusplus/AFLplusplus", "Apache-2.0", "test"),
    ("duckdb", "duckdb/duckdb", "MIT", "test"),
    ("llvm", "llvm/llvm-project", "Apache-2.0 WITH LLVM-exception", "build"),
    ("cmake", "Kitware/CMake", "BSD-3-Clause", "build"),
    ("ninja", "ninja-build/ninja", "Apache-2.0", "build"),
    ("vcpkg", "microsoft/vcpkg", "MIT", "build"),
    ("scancode", "aboutcode-org/scancode-toolkit", "Apache-2.0", "build"),
    ("syft", "anchore/syft", "Apache-2.0", "build"),
    ("pgjdbc", "pgjdbc/pgjdbc", "BSD-2-Clause", "driver"),
    ("npgsql", "npgsql/npgsql", "PostgreSQL", "driver"),
    ("pgx", "jackc/pgx", "MIT", "driver"),
    ("asyncpg", "MagicStack/asyncpg", "Apache-2.0", "driver"),
    ("node-postgres", "brianc/node-postgres", "MIT", "driver"),
    ("adbc", "apache/arrow-adbc", "Apache-2.0", "driver"),
    ("pg8000", "https://codeberg.org/tlocke/pg8000.git", "BSD-3-Clause", "gateway"),
]


def anonymous_environment():
    environment = os.environ.copy()
    for key in list(environment):
        # The build's mounted CA supplies TLS trust, not account credentials.
        # Keep that path while excluding inherited Git authentication/config.
        if key in {"GH_TOKEN", "GITHUB_TOKEN"} or (key.startswith("GIT_") and key != "GIT_SSL_CAINFO"):
            environment.pop(key, None)
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                       GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false")
    return environment


def resolve(source):
    name, repository, license_id, scope = source
    url = repository if repository.startswith("https://") else f"https://github.com/{repository}.git"
    result = subprocess.run(["git", "-c", "credential.helper=", "-c", "http.extraHeader=",
                             "ls-remote", url, "HEAD"], env=anonymous_environment(),
                            text=True, capture_output=True, timeout=45, check=False, cwd="/")
    commit = result.stdout.split()[0] if result.stdout.split() else ""
    if result.returncode or not re.fullmatch("[0-9a-f]{40}", commit):
        raise RuntimeError(f"anonymous public ref resolution failed for {name}")
    return {"name": name, "url": url, "commit": commit, "scope": scope,
            "declared_license": license_id, "license_verified": False}


if __name__ == "__main__":
    destination = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("sources.lock.json")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
        entries = list(workers.map(resolve, SOURCES))
    document = {"format_version": 1, "acquisition_only": True,
                "notes": "Immutable acquisition pins; license and ABI review remain required before integration. PostgreSQL production build uses versions.lock tarball checksum.",
                "sources": entries}
    destination.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print(f"Resolved {len(entries)} immutable public source pins")

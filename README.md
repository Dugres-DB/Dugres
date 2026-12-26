Dugres DB

Dugres DB fuses PostgreSQL table-AM columnar segments, delta writes, zone-pruned scans, and pvbridge planner offload with a Velox vectorized daemon (vexd), supporting spilling joins, streaming aggregates, WAL recovery, physical replication, managed backups, and Arrow Flight SQL or ODBC analytics with SBOM and license gates.

Architecture Overview

Dugres DB keeps PostgreSQL as the SQL front-end, catalog, and transactional anchor while routing analytical storage and vector execution through dedicated subsystems:

PostgreSQL Table-AM & Storage (src/colstore/, sql/): Custom access method (am_handler.c), catalog integration (catalog.c), delta write path (delta.c), and columnar segment storage (storage.c) paired with dugres--0.2.0.sql and migration schemas.

Planner Offload Bridge (src/pvbridge/, proto/plan_ir.proto): Extension and planner integration (pvbridge.c, planner.c, dugres.control) that translates eligible plans into IR for execution offload.

Vectorized Execution Daemon (src/vexd/, src/colsegment/): C++ engine (engine.cpp, velox_engine.cpp, relational.cpp) and segment pruning/zone-scan components (segment.cpp) handling streaming aggregates, joins, and disk spilling.

Data Bridges & Client Interfaces (src/arrow/, src/flight/, src/odbc/): Arrow bridge and Flight SQL gateway (gateway.py, wire.py, policy.py), ODBC layer (odbc.cpp), and compatibility tests for pgx, Node.js, psycopg, and ECPG (examples/embedded_sql.pgc).

Operations & Supply-Chain Gates (tools/, policy/, .github/workflows/): Service supervision (dugres-ctl, dugres-service.py, supervise.py), managed backups (backup_manager.py), physical replication, Prometheus/exporter integration, SBOM generation (project_sbom.py), and license policy checks (license_gate.py).

Repository Layout

├── src/
│   ├── arrow/          # Arrow bridge & Flight SQL CMake build
│   ├── colsegment/     # Columnar segment layout & pruning
│   ├── colstore/       # PostgreSQL table-AM, catalog, delta & storage
│   ├── flight/         # Flight SQL gateway, wire protocol & policy
│   ├── load/           # Data loading utilities
│   ├── odbc/           # ODBC driver & manager tests
│   ├── pvbridge/       # PostgreSQL extension & planner offload bridge
│   └── vexd/           # Velox vectorized execution daemon
├── include/dugres/     # Public C/C++ headers
├── proto/              # Plan IR definitions
├── registry/           # Function and type registries (`functions.yaml`, `types.yaml`)
├── sql/                # Extension SQL & development schemas
├── deploy/             # Compose & config templates (`postgresql.conf.template`, `pgbouncer.ini.template`)
├── tools/              # Build scripts, backup manager, supervisors & CI/dependency gates
├── test/               # Differential, engine, segment, client & SQL regression suites
└── docs/               # Architecture, spill, replication, backup, zone-scan & verification docs


Quick Start

Docker / Compose

Use the root docker-compose.yml or Dockerfile for containerized runs, or deploy/operations.compose.yml for operational topologies.

Windows Launchers

start.bat
stop.bat


Building & Dependencies

Top-level build orchestration lives in CMakeLists.txt and tools/build.sh.

Pinned versions and dependency locks are tracked in versions.lock, requirements-clients.lock, and tools/dependencies/.

Verification, Backups & Policy Gates

Differential & Engine Tests: test/ includes three_engine_differential.py, planner_acceptance.py, zone_scan_acceptance.py, delta_store_acceptance.py, storage_recovery.py, and C++ engine/segment tests under test/engine/ and test/segments/.

Replication & Backups: Managed backup and physical replication workflows are documented in docs/managed-backup.md, docs/backup.md, and docs/physical-replication.md, with harnesses in tools/backup_manager.py.

Supply-Chain Checks: License and SBOM gates are enforced via policy/, tools/ci/license_gate.py, and tools/ci/project_sbom.py.

Documentation

Start with docs/architecture.md, docs/component-map.md, docs/features.md, and docs/verification.md for subsystem contracts and test matrices.

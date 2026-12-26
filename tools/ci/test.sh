#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
export PATH="${DUGRES_PG_PREFIX:-/opt/pg}/bin:${DUGRES_INSTALL_PREFIX:-/opt/dugres}/bin:$PATH"
export PYTHONPYCACHEPREFIX="${TMPDIR:-/tmp}/dugres-pycache"
project=${DUGRES_SOURCE_DIR:-/src/dugres}
report=${DUGRES_REPORT_DIR:-/build/reports}
build=${DUGRES_BUILD_DIR:-/build}
mkdir -p "$report"
python3 "$project/tools/ci/check_active_docs.py" | tee "$report/active-docs.txt"
ctest --test-dir "$build" --output-on-failure | tee "$report/ctest.txt"
PYTHONPATH="$project" python3 -m unittest discover -s "$project/test/clients" -v \
  2>&1 | tee "$report/client-tests.txt"
python3 -m unittest discover -s "$project/tools/ci" -p 'test_*.py' -v \
  2>&1 | tee "$report/license-gate-tests.txt"
python3 "$project/tools/ci/pg-internal-inventory.py" --reports "$report/pg-internals" \
  | tee "$report/pg-internal-inventory.txt"
bash -n "$project/tools/entrypoint.sh" "$project/tools/build.sh"
python3 -m py_compile "$project/tools/supervise.py" "$project/tools/dugres-ctl"
# Component checks need their own actual preload settings and cron worker.
# The build stage must retain its source-build manifest at this report path.
PG_CONFIG="${DUGRES_PG_PREFIX:-/opt/pg}/bin/pg_config" \
  DUGRES_COMPONENT_REPORT_ROOT="$report/components" \
  DUGRES_EXTENSIONS_BUILD_ROOT="${DUGRES_EXTENSIONS_BUILD_ROOT:-$build/components/extensions}" \
  "$project/tools/build-extensions.sh" test
work=$(mktemp -d "${TMPDIR:-/tmp}/dugres-tests.XXXXXX")
engine_pid=
cleanup() {
  pg_ctl -D "$work/data" -m immediate -w stop >/dev/null 2>&1 || true
  if [[ -n "$engine_pid" ]]; then kill "$engine_pid" 2>/dev/null || true; wait "$engine_pid" 2>/dev/null || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
vexd --socket "$work/vexd.sock" --memory-limit 268435456 >"$report/vexd.log" 2>&1 &
engine_pid=$!
for ((attempt=0; attempt<100; attempt++)); do
  [[ -S "$work/vexd.sock" ]] && break
  kill -0 "$engine_pid"
  sleep 0.05
done
[[ -S "$work/vexd.sock" ]]
initdb -D "$work/data" --username=postgres --auth-local=trust --auth-host=reject --no-locale >"$report/initdb.txt"
pg_ctl -D "$work/data" -l "$report/postgres.log" -w start \
  -o "-k $work -p 55432 -c listen_addresses='' -c shared_preload_libraries=dugres,pg_stat_statements -c dugres.socket_path=$work/vexd.sock"
export PGHOST="$work" PGPORT=55432 PGUSER=postgres PGDATABASE=postgres
psql -X -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION dugres; CREATE EXTENSION pg_stat_statements;'
for sql_test in "$project"/test/sql/*.sql; do
  if [[ $(basename "$sql_test") == external_components.sql ]]; then continue; fi
  psql -X -v ON_ERROR_STOP=1 -f "$sql_test" >"$report/$(basename "$sql_test").txt"
done
DUGRES_REPORT_DIR="$report" python3 "$project/test/planner_acceptance.py" | tee "$report/planner-acceptance.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/sql_aggregate_compatibility.py" | tee "$report/sql-aggregate-compatibility.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/custom_operator_acceptance.py" | tee "$report/custom-operator-acceptance.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/zone_scan_acceptance.py" | tee "$report/zone-scan-acceptance.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/streaming_aggregates.py" | tee "$report/streaming-aggregates.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/delta_store_acceptance.py" --wal-restart | tee "$report/delta-store-acceptance.txt"
python3 "$project/test/column_concurrency.py" | tee "$report/column-concurrency.txt"
python3 "$project/test/storage_recovery.py" | tee "$report/storage-recovery.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/anchor_lookup.py" | tee "$report/anchor-lookup.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/segment_limits.py" | tee "$report/segment-limits.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/cached_builtin_rows.py" | tee "$report/cached-builtin-rows.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/cache_lru.py" | tee "$report/cache-lru.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/date_storage.py" | tee "$report/date-storage.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/decimal_storage.py" | tee "$report/decimal-storage.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/decimal_conversion.py" | tee "$report/decimal-conversion.txt"
DUGRES_REPORT_DIR="$report" python3 "$project/test/compact_decimal_compatibility.py" | tee "$report/compact-decimal-compatibility.txt"
# This script owns the disposable cluster; force actual WAL redo for HOT roots.
DUGRES_REPORT_DIR="$report" python3 "$project/test/column_hot_updates.py" --wal-restart \
  | tee "$report/column-hot-updates.txt"
python3 "$project/test/column_autoanalyze.py" --pg-prefix "${DUGRES_PG_PREFIX:-/opt/pg}" \
  --work-root "$work/autoanalyze" --reports "$report" | tee "$report/column-autoanalyze.txt"
python3 "$project/tools/ci/differential.py" | tee "$report/differential.txt"
python3 "$project/test/bridge_failures.py" | tee "$report/bridge-failures.txt"
DUGRES_ODBC_TEST_CONNSTR="Host=$work;Port=$PGPORT;Database=postgres;User=postgres" \
  "$build/src/odbc/dugres_odbc_test" | tee "$report/odbc-online.txt"
pg_ctl -D "$work/data" -m fast -w stop
pg_ctl -D "$work/data" -l "$report/postgres.log" -w start \
  -o "-k $work -p 55432 -c listen_addresses='' -c shared_preload_libraries=dugres,pg_stat_statements -c dugres.socket_path=$work/vexd.sock"
psql -X -v ON_ERROR_STOP=1 -Atc "SELECT dugres_sum(ARRAY[1,2,3]::bigint[]) = 6" | grep -qx t
python3 "$project/test/physical_replica.py" --pg-prefix "${DUGRES_PG_PREFIX:-/opt/pg}" \
  --work-root "$work/replica" --reports "$report" | tee "$report/physical-replica.txt"
migration_args=()
if [[ -n "${DUGRES_LEGACY_TEST_KERNEL:-}" ]]; then
  migration_args=(--legacy-kernel "$DUGRES_LEGACY_TEST_KERNEL")
fi
python3 "$project/test/development_schema_migration.py" --pg-prefix "${DUGRES_PG_PREFIX:-/opt/pg}" \
  "${migration_args[@]}" --work-root "$work/migration" --reports "$report" | tee "$report/development-schema.txt"
printf 'PASS: native tests, license policy unit checks, PostgreSQL integration, differential aggregation, online ODBC, restart\n' \
  | tee "$report/test-report.txt"

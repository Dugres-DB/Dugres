#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Source-build and verify the operations programs in the image's own toolchain.
set -euo pipefail
project=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
mode=${1:-build}
case "$mode" in build|test) ;; *) echo 'Usage: tools/build-image-operations.sh [build|test]' >&2; exit 2 ;; esac
work=${DUGRES_IMAGE_OPERATIONS_WORK:-/build/components/operations}
prefix=${DUGRES_IMAGE_PREFIX:-/opt/dugres}
pg=${DUGRES_PG_PREFIX:-/opt/pg}
sources=${DUGRES_DEPENDENCIES_ROOT:-/workspace/dependencies}
reports=${DUGRES_COMPONENT_REPORT_ROOT:-/build/reports/components}
client_tests=${DUGRES_IMAGE_CLIENT_TEST_ROOT:-/build/client-tests}
python=${DUGRES_CLIENT_PYTHON:-$prefix/python/bin/python}
mkdir -p "$work" "$reports"

if [[ $mode == build ]]; then
  DUGRES_POOLER_BUILD_ROOT="$work/pooler" DUGRES_POOLER_PREFIX="$work/install/pooler" \
    DUGRES_POOLER_AUTOTOOLS=system DUGRES_PG_PREFIX="$pg" \
    DUGRES_DEPENDENCIES_ROOT="$sources" DUGRES_COMPONENT_REPORT_ROOT="$reports" \
    "$project/tools/build-pooler.sh" build
  DUGRES_BACKUP_BUILD_ROOT="$work/backup" DUGRES_BACKUP_PREFIX="$work/install/backup" \
    DUGRES_PG_PREFIX="$pg" DUGRES_VELOX_NATIVE_PREFIX=/usr \
    DUGRES_DEPENDENCIES_ROOT="$sources" DUGRES_COMPONENT_REPORT_ROOT="$reports" \
    "$project/tools/build-backup.sh"
  python3 "$project/tools/build-exporter.py" --source-root "$sources" \
    --work-root "$work/exporter" --tool-root "$work/exporter-tools" \
    --prefix "$work/install/exporter" --reports "$reports"
  python3 "$project/tools/build-prometheus.py" --source-root "$sources" \
    --work-root "$work/prometheus" --prefix "$work/install/prometheus" \
    --archive-root "$work/prometheus-archives" --reports "$reports"
  python3 "$project/tools/build-pgx-acceptance.py" --source "$sources/pgx" \
    --work-root "$work/pgx" --go-root "$work/prometheus/tools/go" \
    --go-archive-root "$work/prometheus/downloads" \
    --prefix "$client_tests/pgx" --reports "$reports"
  python3 "$project/tools/build-node-client.py" --source "$sources/node-postgres" \
    --work-root "$work/node" --prefix "$client_tests/node" --reports "$reports"
  mkdir -p "$work/testtmp"
  PATH="$work/prometheus/tools/go/bin:$PATH" TMPDIR="$work/testtmp" \
    python3 "$project/tools/ci/test_go_cache_checkpoint.py" >"$reports/go-cache-checkpoint-test.log" 2>&1
  install -d "$prefix/bin" "$prefix/share/third-party/operations"
  install -m755 "$work/install/pooler/bin/pgbouncer" "$prefix/bin/pgbouncer"
  install -m755 "$work/install/backup/bin/pgbackrest" "$prefix/bin/pgbackrest"
  install -m755 "$work/install/exporter/bin/postgres_exporter" "$prefix/bin/postgres_exporter"
  install -m755 "$work/install/prometheus/bin/prometheus" "$prefix/bin/prometheus"
  install -m644 "$work/exporter-tools/go/LICENSE" "$prefix/share/third-party/operations/Go-LICENSE"
  python3 - "$prefix" "$reports" "$client_tests" <<'PY'
from datetime import datetime, timezone
import hashlib, json, sys
from pathlib import Path
prefix, reports, client_tests = map(Path, sys.argv[1:])
programs = []
for component, name in [('pooler', 'pgbouncer'), ('backup', 'pgbackrest'), ('exporter', 'postgres_exporter'), ('prometheus', 'prometheus')]:
    evidence = json.loads((reports / (component + '-build.json')).read_text())
    executable = prefix / 'bin' / name
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    if digest != evidence['binary_sha256' if component == 'prometheus' else 'sha256']:
        raise SystemExit('Packaged operations binary differs from its source-build evidence: ' + name)
    programs.append({'name': name, 'path': str(executable), 'sha256': digest,
                     'source_build_report': component + '-build.json'})
pgx = client_tests / 'pgx/pgx_acceptance'
pgx_build = json.loads((reports / 'pgx-build.json').read_text())
pgx_hash = hashlib.sha256(pgx.read_bytes()).hexdigest()
if pgx_build.get('status') != 'passed' or not pgx_build.get('source_build_completed') or \
        pgx_build.get('binary_sha256') != pgx_hash:
    raise SystemExit('Retained pgx test client differs from its source-build evidence')
node_bundle = client_tests / 'node/node-client-runtime.tar.gz'
node_build = json.loads((reports / 'node-client-build.json').read_text())
node_hash = hashlib.sha256(node_bundle.read_bytes()).hexdigest()
node_patch = node_build.get('downstream_patch', {}).get('sha256')
if node_build.get('status') != 'passed' or not node_build.get('source_build_completed') or \
        node_build.get('bundle_sha256') != node_hash or not node_patch:
    raise SystemExit('Retained node-postgres test bundle differs from its patched source-build evidence')
(reports / 'operations-build.json').write_text(json.dumps({
    'recorded_at': datetime.now(timezone.utc).isoformat(),
    'scope': 'operations programs and separate client acceptance binaries built by the selected image toolchain; runtime tests are separate',
    'programs': programs,
    'client_tests': [{'name': 'pgx', 'path': str(pgx), 'sha256': pgx_hash,
                      'source_build_report': 'pgx-build.json', 'runtime_test_report': 'pgx-test.json'},
                     {'name': 'node-postgres', 'path': str(node_bundle), 'sha256': node_hash,
                      'downstream_patch_sha256': node_patch,
                      'source_build_report': 'node-client-build.json', 'runtime_test_report': 'node-client-test.json'}],
    'client_tests_verified': False, 'runtime_tests_verified': False, 'license_audit_complete': False}, indent=2) + '\n')
PY
else
  "$python" "$project/test/pooler_integration.py" --pg-prefix "$pg" \
    --pooler-bin "$prefix/bin/pgbouncer" --work-root "$work/tests/pooler" --report-dir "$reports"
  "$python" "$project/test/backup_integration.py" --pg-prefix "$pg" \
    --backup-bin "$prefix/bin/pgbackrest" --work-root "$work/tests/backup" --report-dir "$reports"
  "$python" "$project/test/exporter_integration.py" --pg-prefix "$pg" \
    --exporter-bin "$prefix/bin/postgres_exporter" --work-root "$work/tests/exporter" --reports "$reports"
  "$python" "$project/test/service_launchers_integration.py" --pg-prefix "$pg" \
    --launcher "$prefix/bin/dugres-service" --pooler-bin "$prefix/bin/pgbouncer" \
    --backup-bin "$prefix/bin/pgbackrest" --exporter-bin "$prefix/bin/postgres_exporter" \
    --work-root "$work/tests/service-launchers" --reports "$reports"
  "$python" "$project/test/supervisor_integration.py" --pg-prefix "$pg" \
    --engine-bin "$prefix/bin/vexd" --work-root "$work/tests/supervisor" --reports "$reports"
  "$python" "$project/test/managed_backup_integration.py" --pg-prefix "$pg" \
    --engine-bin "$prefix/bin/vexd" --backup-bin "$prefix/bin/pgbackrest" \
    --work-root "$work/tests/managed-backup" --report-dir "$reports"
  "$python" "$project/test/prometheus_integration.py" --pg-prefix "$pg" \
    --exporter-bin "$prefix/bin/postgres_exporter" --prometheus-bin "$prefix/bin/prometheus" \
    --work-root "$work/tests/prometheus" --reports "$reports"
  "$python" "$project/test/prometheus_launcher_integration.py" --pg-prefix "$pg" \
    --exporter-bin "$prefix/bin/postgres_exporter" --prometheus-bin "$prefix/bin/prometheus" \
    --launcher "$prefix/bin/dugres-service" --work-root "$work/tests/prometheus-launcher" --reports "$reports"
  "$python" "$project/test/pgx_integration.py" --pg-prefix "$pg" \
    --client "$client_tests/pgx/pgx_acceptance" --work-root "$work/tests/pgx" --reports "$reports"
  "$python" "$project/test/node_client_integration.py" --pg-prefix "$pg" \
    --bundle "$client_tests/node/node-client-runtime.tar.gz" --work-root "$work/tests/node" --reports "$reports"
  python3 - "$reports" "$prefix/bin/dugres-service" <<'PY'
import hashlib, json, sys
from pathlib import Path
reports = Path(sys.argv[1])
launcher = Path(sys.argv[2])
path = reports / 'operations-build.json'
evidence = json.loads(path.read_text())
for program in evidence['programs']:
    component = {'pgbouncer': 'pooler', 'pgbackrest': 'backup', 'postgres_exporter': 'exporter', 'prometheus': 'prometheus'}[program['name']]
    tested = json.loads((reports / (component + '-test.json')).read_text())
    tested_hash = tested.get('binary_sha256')
    if component == 'prometheus':
        tested_hash = tested_hash.get('prometheus') if isinstance(tested_hash, dict) else None
    if tested.get('status') != 'passed' or tested_hash != program['sha256']:
        raise SystemExit('Packaged operations test evidence does not match: ' + program['name'])
launchers = json.loads((reports / 'service-launchers-test.json').read_text())
if launchers.get('status') != 'passed' or launchers.get('launcher_sha256') != hashlib.sha256(launcher.read_bytes()).hexdigest():
    raise SystemExit('Packaged service launcher test evidence does not match')
for program in evidence['programs']:
    if program['name'] == 'prometheus':
        tested_launcher = json.loads((reports / 'prometheus-launcher-test.json').read_text())
        if tested_launcher.get('status') != 'passed' or \
                tested_launcher.get('launcher_sha256') != hashlib.sha256(launcher.read_bytes()).hexdigest() or \
                tested_launcher.get('prometheus_sha256') != program['sha256']:
            raise SystemExit('Packaged Prometheus launcher evidence does not match')
        continue
    component = {'pgbouncer': 'pooler', 'pgbackrest': 'backup', 'postgres_exporter': 'exporter'}[program['name']]
    if launchers.get('binary_sha256', {}).get(component) != program['sha256']:
        raise SystemExit('Packaged service launcher binary evidence does not match: ' + program['name'])
if [client['name'] for client in evidence['client_tests']] != ['pgx', 'node-postgres']:
    raise SystemExit('The retained client test inventory is incomplete')
for client in evidence['client_tests']:
    binary = Path(client['path'])
    tested = json.loads((reports / client['runtime_test_report']).read_text())
    built = json.loads((reports / client['source_build_report']).read_text())
    if tested.get('status') != 'passed' or built.get('status') != 'passed' or \
            not tested.get('disposable_server_stopped') or not built.get('source_build_completed') or \
            not built.get('runtime_verified') or not tested.get('checks') or \
            not all(value is True for value in tested['checks'].values()) or \
            hashlib.sha256(binary.read_bytes()).hexdigest() != client['sha256']:
        raise SystemExit('Retained client test evidence does not match: ' + client['name'])
    if client['name'] == 'pgx':
        if built.get('binary_sha256') != client['sha256'] or tested.get('client_binary_sha256') != client['sha256']:
            raise SystemExit('Retained pgx executable evidence does not match')
    elif client['name'] == 'node-postgres':
        if built.get('bundle_sha256') != client['sha256'] or tested.get('bundle_sha256') != client['sha256'] or \
                built.get('downstream_patch', {}).get('sha256') != client['downstream_patch_sha256'] or \
                built.get('binary_result_acceptance_verified') is not True or \
                tested.get('binary_result_acceptance_verified') is not True or \
                tested.get('binary_result_probe', {}).get('status') != 'passed':
            raise SystemExit('Retained node-postgres patched binary-result evidence does not match')
evidence['runtime_tests_verified'] = True
evidence['client_tests_verified'] = True
evidence['launcher_sha256'] = launchers['launcher_sha256']
evidence['launcher_tests_verified'] = True
path.write_text(json.dumps(evidence, indent=2) + '\n')
PY
fi

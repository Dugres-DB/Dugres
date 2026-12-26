#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run the implemented native regression and bind every step to one kernel hash."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def source_hashes(project):
    paths = set()
    for folder in ('src', 'include', 'proto', 'test', 'tools', 'sql', 'registry', 'policy', '.github', 'deploy', 'examples'):
        paths.update(p.relative_to(project) for p in (project / folder).rglob('*')
                     if p.is_file() and p.suffix not in ('.o', '.a', '.so', '.bc', '.pyc', '.d')
                     and not any(part in ('__pycache__', 'generated', 'CMakeFiles') for part in p.relative_to(project).parts))
    paths.update(Path(name) for name in ('CMakeLists.txt', 'Dockerfile', 'versions.lock', 'requirements-clients.lock',
                                        'docker-compose.yml', '.dockerignore', 'start.bat', 'stop.bat'))
    return {str(path): sha(project / path) for path in sorted(paths)
            if not any(part in ('__pycache__', 'generated') for part in path.parts)}


def psycopg_inputs(project, destination):
    """Verify test-only assets offline and bind every wheel/member byte."""
    tool = project / 'tools/build-psycopg-test.py'
    spec = importlib.util.spec_from_file_location('dugres_psycopg_inputs', tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = module.prepare_inputs(destination, project / 'test/clients/psycopg-wheels.lock.json', acquire=False)
    artifacts = {str(destination / name): entry['sha256'] for name, entry in manifest['files'].items()}
    artifacts[str(destination / 'prepared-inputs.json')] = sha(destination / 'prepared-inputs.json')
    return manifest, artifacts


def validate_operations_inputs(components, operations, clients):
    manifest = json.loads((components / 'operations-build.json').read_text())
    entries = manifest.get('programs', []) + manifest.get('client_tests', [])
    expected = {
        'pgbouncer': (operations / 'bin/pgbouncer', 'pooler-build.json', 'sha256', False),
        'pgbackrest': (operations / 'bin/pgbackrest', 'backup-build.json', 'sha256', False),
        'postgres_exporter': (operations / 'bin/postgres_exporter', 'exporter-build.json', 'sha256', False),
        'prometheus': (operations / 'bin/prometheus', 'prometheus-build.json', 'binary_sha256', False),
        'pgx': (clients / 'pgx/pgx_acceptance', 'pgx-build.json', 'binary_sha256', True),
        'node-postgres': (clients / 'node/node-client-runtime.tar.gz', 'node-client-build.json', 'bundle_sha256', True)}
    if len(entries) != len(expected) or {item['name'] for item in entries} != set(expected):
        raise RuntimeError('Operations source-build input inventory is incomplete')
    for entry in entries:
        binary, report_name, field, client = expected[entry['name']]
        built = json.loads((components / report_name).read_text())
        digest = sha(binary)
        if Path(entry['path']).resolve() != binary.resolve() or entry['sha256'] != digest or \
                entry['source_build_report'] != report_name or built.get(field) != digest or \
                (client and (built.get('status') != 'passed' or not built.get('source_build_completed'))):
            raise RuntimeError('Stale operations source-build inputs: ' + entry['name'])


def main():
    project = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path(os.environ.get('DUGRES_PG_PREFIX', '/opt/pg')))
    parser.add_argument('--build', type=Path, default=Path(os.environ.get('DUGRES_BUILD_DIR', '/build')))
    parser.add_argument('--operations-prefix', type=Path, default=Path(os.environ.get('DUGRES_INSTALL_PREFIX', '/opt/dugres')))
    parser.add_argument('--client-test-root', type=Path, default=Path(os.environ.get('DUGRES_IMAGE_CLIENT_TEST_ROOT', '/build/client-tests')))
    parser.add_argument('--psycopg-client-root', type=Path, help='Prepared offline test-only wheels; defaults to CLIENT_TEST_ROOT/psycopg')
    parser.add_argument('--client-python', type=Path, default=Path(os.environ.get('DUGRES_CLIENT_PYTHON', '/opt/dugres/python/bin/python')))
    parser.add_argument('--differential-python', type=Path, default=Path(os.environ.get('DUGRES_TEST_PYTHON', '/build/test-python/bin/python')))
    parser.add_argument('--protoc', type=Path, default=Path(shutil.which('protoc') or '/usr/bin/protoc'))
    parser.add_argument('--evidence', type=Path, default=Path('/build/reports/components'),
                        help='Existing checked source-build evidence, copied into the fresh run')
    parser.add_argument('--work-root', type=Path, default=Path('/tmp/dr'))
    parser.add_argument('--reports', type=Path, default=Path('/build/reports/full-regression'))
    parser.add_argument('--check-current', action='store_true')
    args = parser.parse_args()
    longest_socket = args.work_root / 'operations/tests/prometheus-launcher/integration.12345678/socket/.s.PGSQL.55444'
    if not args.work_root.is_absolute() or len(os.fsencode(longest_socket)) > 107:
        raise ValueError('Use a short absolute --work-root so PostgreSQL Unix socket paths fit 107 bytes')
    library = args.pg_prefix / 'lib/postgresql/dugres.so'
    current_hash = sha(library)
    checkpoint = args.reports / 'checkpoint.json'
    if args.check_current:
        prior = json.loads(checkpoint.read_text())
        if prior.get('status') != 'passed' or prior.get('extension_sha256') != current_hash:
            raise SystemExit('Full regression checkpoint is missing, failed or stale for the current kernel')
        if source_hashes(project) != prior['source_sha256']:
            raise SystemExit('Full regression checkpoint is stale for the current tested source inventory')
        if not prior.get('artifact_sha256') or any(not Path(path).is_file() or sha(path) != value
                                                 for path, value in prior['artifact_sha256'].items()):
            raise SystemExit('Full regression checkpoint is stale for its native binary inputs')
        print('PASS: complete native checkpoint matches the current kernel and tested sources')
        return
    if checkpoint.exists():
        raise RuntimeError('Use a fresh report directory for each full regression; historical evidence is retained')
    psycopg_root = args.psycopg_client_root or args.client_test_root / 'psycopg'
    psycopg_manifest, psycopg_artifacts = psycopg_inputs(project, psycopg_root)
    args.reports.mkdir(parents=True, exist_ok=True)
    (args.work_root / 'tmp').mkdir(parents=True, exist_ok=True)
    components = args.reports / 'components'
    components.mkdir(exist_ok=True)
    if args.evidence:
        for path in args.evidence.glob('*-build.json'):
            shutil.copy2(path, components / path.name)
    (components / 'psycopg-test-inputs.json').write_text(json.dumps(psycopg_manifest, indent=2, sort_keys=True) + '\n')
    required = [library, args.client_python, args.differential_python, args.protoc,
        args.build / 'src/vexd/vexd', args.client_test_root / 'pgx/pgx_acceptance',
        args.client_test_root / 'node/node-client-runtime.tar.gz', args.operations_prefix / 'bin/prometheus']
    if any(not path.is_file() for path in required):
        raise RuntimeError('Full regression requires all real built clients, engine, operations and test dependencies')
    validate_operations_inputs(components, args.operations_prefix, args.client_test_root)
    # The Python wheel has its own Arrow compute ABI. Select it only for its
    # client fixture; the engine stages retain their source-built library path.
    client_arrow = Path(subprocess.check_output([str(args.client_python), '-c',
        'import importlib.util,pathlib;print(pathlib.Path(importlib.util.find_spec("pyarrow").origin).parent)'], text=True).strip())
    environment = os.environ.copy()
    environment.update(DUGRES_PG_PREFIX=str(args.pg_prefix), DUGRES_SOURCE_DIR=str(project),
        DUGRES_BUILD_DIR=str(args.build), DUGRES_REPORT_DIR=str(args.reports),
        DUGRES_COMPONENT_REPORT_ROOT=str(components), DUGRES_IMAGE_PREFIX=str(args.operations_prefix),
        DUGRES_CLIENT_PYTHON=str(args.client_python), DUGRES_IMAGE_CLIENT_TEST_ROOT=str(args.client_test_root),
        DUGRES_IMAGE_OPERATIONS_WORK=str(args.work_root / 'operations'),
        TMPDIR=str(args.work_root / 'tmp'),
        DUGRES_ECPG_BUILD_ROOT=str(args.client_test_root / 'ecpg'), PG_CONFIG=str(args.pg_prefix / 'bin/pg_config'))
    environment['PATH'] = ':'.join(map(str, [args.client_python.parent, args.pg_prefix / 'bin',
                                            args.build / 'src/vexd'])) + ':' + environment.get('PATH', '')
    commands = [
        ('image-reference-contract', [sys.executable, project / 'tools/ci/check_image_tags.py']),
        ('kernel', ['bash', project / 'tools/ci/test.sh']),
        ('three-engine', [args.differential_python, project / 'test/three_engine_differential.py',
            '--vexd', args.build / 'src/vexd/vexd', '--pg-prefix', args.pg_prefix,
            '--protoc', args.protoc, '--work-root', args.work_root / 'differential', '--report-dir', components]),
        ('ecpg-build', ['bash', project / 'tools/build-ecpg-example.sh']),
        ('ecpg-and-flight-clients', [args.client_python, project / 'test/ecpg_integration.py',
            '--pg-prefix', args.pg_prefix, '--example-bin', args.client_test_root / 'ecpg/embedded_sql',
            '--work-root', args.work_root / 'ecpg', '--report-dir', components, '--client-suite']),
        ('operations-and-pgx-node', ['bash', project / 'tools/build-image-operations.sh', 'test'])]
    sources = source_hashes(project)
    artifacts = {str(path): sha(path) for path in [library, args.pg_prefix / 'bin/postgres',
        args.build / 'src/vexd/vexd', args.client_test_root / 'pgx/pgx_acceptance',
        args.client_test_root / 'node/node-client-runtime.tar.gz',
        args.build / 'src/vexd/velox_spill_tests',
        *(args.operations_prefix / 'bin' / name for name in ('pgbouncer', 'pgbackrest', 'postgres_exporter', 'prometheus'))]}
    artifacts.update(psycopg_artifacts)
    if environment.get('DUGRES_LEGACY_TEST_KERNEL'):
        legacy_kernel = Path(environment['DUGRES_LEGACY_TEST_KERNEL'])
        artifacts[str(legacy_kernel)] = sha(legacy_kernel)
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'running',
        'scope': 'All implemented native kernel, three-engine, ECPG/Flight/Psycopg, operation and pgx/Node regression paths; not every roadmap feature or Docker deployment',
        'extension_sha256': current_hash, 'source_sha256': sources, 'artifact_sha256': artifacts, 'steps': [],
        'complete_docker_image_verified': False, 'full_engineering_map_accepted': False}
    try:
        for name, command in commands:
            if sha(library) != current_hash:
                raise RuntimeError('Kernel changed before regression step: ' + name)
            if any(sha(path) != value for path, value in artifacts.items()):
                raise RuntimeError('Native binary input changed before regression step: ' + name)
            started = time.monotonic()
            step = {'name': name, 'status': 'running', 'extension_sha256_before': current_hash}
            report['steps'].append(step)
            log = args.reports / (name + '.log')
            print('Running full regression: ' + name, flush=True)
            step_environment = environment.copy()
            if name == 'ecpg-and-flight-clients':
                step_environment['LD_LIBRARY_PATH'] = str(client_arrow) + ':' + environment.get('LD_LIBRARY_PATH', '')
                step['arrow_runtime_scope'] = 'locked Python client wheel; this fixture disables automatic engine offload'
            with log.open('w') as output:
                result = subprocess.run(list(map(str, command)), env=step_environment, stdout=output, stderr=subprocess.STDOUT)
                if result.returncode == 0 and name == 'ecpg-and-flight-clients':
                    # This fixture exercises real Velox. Restore the source
                    # Arrow scope instead of inheriting the ECPG wheel ABI.
                    psycopg_environment = environment.copy()
                    psycopg_environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
                    psycopg_environment['PYTHONDONTWRITEBYTECODE'] = '1'
                    result = subprocess.run(list(map(str, [sys.executable, project / 'test/psycopg_integration.py',
                        '--pg-prefix', args.pg_prefix, '--vexd', args.build / 'src/vexd/vexd',
                        '--client-root', psycopg_root, '--work-root', args.work_root / 'psycopg', '--reports', components])),
                        env=psycopg_environment, stdout=output, stderr=subprocess.STDOUT)
                    step['psycopg_runtime_scope'] = 'offline verified test-only wheels and selected libpq; source-built Arrow for real engine'
            step.update(exit_code=result.returncode, elapsed_seconds=round(time.monotonic() - started, 3),
                        log_sha256=sha(log), extension_sha256_after=sha(library))
            if result.returncode or step['extension_sha256_after'] != current_hash:
                step['status'] = 'failed'
                raise RuntimeError('Full regression step failed or changed kernel: ' + name)
            if any(sha(path) != value for path, value in artifacts.items()):
                step['status'] = 'failed'
                raise RuntimeError('Native binary input changed during regression step: ' + name)
            step['status'] = 'passed'
        if source_hashes(project) != sources:
            raise RuntimeError('Tested source changed during full regression')
        report['status'] = 'passed'
    except Exception as error:
        report.update(status='failed', error=str(error))
        raise
    finally:
        checkpoint.write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: all six regression stages match kernel SHA256 ' + current_hash)


if __name__ == '__main__':
    main()

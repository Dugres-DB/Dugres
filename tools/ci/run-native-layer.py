#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run one real native CI layer; the complete acceptance stays a separate gate."""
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


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    project = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('layer', choices=['kernel', 'differential'])
    parser.add_argument('--pg-prefix', type=Path, default=Path('/opt/pg'))
    parser.add_argument('--build', type=Path, default=Path('/build'))
    parser.add_argument('--test-python', type=Path, default=Path('/build/test-python/bin/python'))
    parser.add_argument('--protoc', type=Path, default=Path(shutil.which('protoc') or '/usr/bin/protoc'))
    parser.add_argument('--evidence', type=Path, default=Path('/build/reports/components'))
    parser.add_argument('--work-root', type=Path, default=Path('/tmp/dl'))
    parser.add_argument('--reports', type=Path)
    args = parser.parse_args()
    reports = args.reports or Path('/build/reports') / ('layer-' + args.layer)
    reports.mkdir(parents=True, exist_ok=True)
    checkpoint = reports / 'layer-checkpoint.json'
    if checkpoint.exists():
        raise RuntimeError('Use fresh layer reports; previous evidence is retained')
    if not args.work_root.is_absolute() or len(os.fsencode(args.work_root)) > 24:
        raise ValueError('Use a short absolute work root for native Unix socket paths')
    components = reports / 'components'
    components.mkdir(exist_ok=True)
    for path in args.evidence.glob('*-build.json'):
        shutil.copy2(path, components / path.name)
    spec = importlib.util.spec_from_file_location('dugres_full_regression', project / 'tools/ci/full-regression.py')
    full = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(full)
    artifacts = {str(path): sha(path) for path in [args.pg_prefix / 'bin/postgres',
        args.pg_prefix / 'lib/postgresql/dugres.so', args.build / 'src/vexd/vexd']}
    sources = full.source_hashes(project)
    temporary = args.work_root / 'tmp'
    temporary.mkdir(parents=True, exist_ok=True)
    environment = os.environ.copy()
    environment.update(DUGRES_SOURCE_DIR=str(project), DUGRES_PG_PREFIX=str(args.pg_prefix),
        PG_CONFIG=str(args.pg_prefix / 'bin/pg_config'), DUGRES_BUILD_DIR=str(args.build),
        DUGRES_REPORT_DIR=str(reports), DUGRES_COMPONENT_REPORT_ROOT=str(components), TMPDIR=str(temporary))
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + str(args.build / 'src/vexd') + ':' + environment.get('PATH', '')
    command = ['bash', str(project / 'tools/ci/test.sh')] if args.layer == 'kernel' else [
        str(args.test_python), str(project / 'test/three_engine_differential.py'), '--pg-prefix', str(args.pg_prefix),
        '--vexd', str(args.build / 'src/vexd/vexd'), '--protoc', str(args.protoc),
        '--work-root', str(args.work_root / 'three'), '--report-dir', str(components)]
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'running', 'layer': args.layer,
        'scope': 'One actual source-built native CI layer; full native profile, Docker runtime and map acceptance remain separate',
        'artifact_sha256': artifacts, 'source_sha256': sources, 'complete_native_profile_verified': False,
        'complete_docker_image_verified': False, 'full_engineering_map_accepted': False}
    try:
        with (reports / 'run.log').open('w') as output:
            result = subprocess.run(command, env=environment, stdout=output, stderr=subprocess.STDOUT)
        report['exit_code'] = result.returncode
        if result.returncode:
            raise RuntimeError('Native layer failed: ' + args.layer)
        if any(sha(path) != value for path, value in artifacts.items()) or full.source_hashes(project) != sources:
            raise RuntimeError('Native layer inputs changed while running')
        report['status'] = 'passed'
    except Exception as error:
        report.update(status='failed', error=str(error))
        raise
    finally:
        checkpoint.write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: real native ' + args.layer + ' layer with matching binary and source hashes')


if __name__ == '__main__':
    main()

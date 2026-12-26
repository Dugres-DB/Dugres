#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify the C++ bridge against the installed, locked Arrow source build."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


def digest(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arrow-prefix', type=Path, required=True)
    parser.add_argument('--prerequisite-prefix', type=Path,
                        help='User-installed shared protobuf/gRPC and other native prerequisites')
    parser.add_argument('--toolchain-prefix', type=Path,
                        default=Path(os.environ['DUGRES_NATIVE_ROOT']) if os.environ.get('DUGRES_NATIVE_ROOT') else None,
                        help='Optional user-installed CMake/toolchain runtime prefix (defaults to DUGRES_NATIVE_ROOT)')
    parser.add_argument('--build-dir', type=Path, required=True)
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--source-build-report', type=Path,
                        help='Defaults to arrow-source-build.json in the reports directory')
    args = parser.parse_args()
    prefix, work, reports = (path.resolve() for path in
                             (args.arrow_prefix, args.build_dir, args.reports))
    reports.mkdir(parents=True, exist_ok=True)
    report = reports / 'arrow-source-acceptance.json'
    # A rejected input must not leave an earlier successful run looking current.
    report.write_text(json.dumps({'recorded_at': datetime.now(timezone.utc).isoformat(),
                                  'status': 'validating-inputs'}, indent=2) + '\n')
    proof_path = args.source_build_report or reports / 'arrow-source-build.json'
    proof = json.loads(proof_path.read_text())
    pins = json.loads((project / 'tools/dependencies/sources.lock.json').read_text())['sources']
    pin = next(entry for entry in pins if entry['name'] == 'arrow')
    if not proof.get('root_source_verified') or not proof.get('source_build_completed'):
        raise RuntimeError('The Arrow source compilation and installation report is incomplete')
    if proof.get('source') != {key: pin[key] for key in ('name', 'url', 'commit')}:
        raise RuntimeError('The Arrow compilation report does not match the immutable source lock')
    expected = {}
    for name in ('arrow', 'parquet', 'arrow_flight', 'arrow_flight_sql'):
        library = (prefix / 'lib' / ('lib' + name + '.so')).resolve(strict=True)
        if not library.is_relative_to(prefix):
            raise RuntimeError('An installed Arrow library redirects outside its source-built prefix')
        recorded = next((entry for entry in proof['outputs'] if entry['name'] == name), None)
        if recorded is None or digest(library) != recorded['sha256']:
            raise RuntimeError('Installed Arrow library differs from compilation evidence: ' + name)
        expected[name] = library

    environment = os.environ.copy()
    search = [prefix]
    libraries = [prefix / 'lib']
    prerequisite = args.prerequisite_prefix.resolve() if args.prerequisite_prefix else None
    if prerequisite:
        search.append(prerequisite)
        libraries += [prerequisite / directory for directory in ('lib/x86_64-linux-gnu', 'lib', 'lib64')]
        environment['PATH'] = str(prerequisite / 'bin') + ':' + environment.get('PATH', '')
    if args.toolchain_prefix:
        toolchain = args.toolchain_prefix.resolve()
        libraries += [toolchain / directory for directory in ('lib/x86_64-linux-gnu', 'lib', 'lib64')]
    # Scope the shared-library selection to these native C++ commands. In
    # particular, never inject these libraries into a separate pyarrow process.
    environment['LD_LIBRARY_PATH'] = ':'.join(str(path) for path in libraries if path.is_dir())
    environment.pop('LD_PRELOAD', None)
    environment.pop('CMAKE_PREFIX_PATH', None)
    evidence = {
        'recorded_at': datetime.now(timezone.utc).isoformat(),
        'status': 'running',
        'scope': 'isolated native C++ Arrow bridge acceptance; no complete Docker or Velox worker rebuild claim',
        'source': proof['source'],
        'source_build_report_sha256': digest(proof_path),
        'velox_enabled': False,
        'reference_evaluator_built_or_run': False,
        'upstream_test_dataset_submodules_required': False,
        'license_audit_complete': False,
    }
    def save():
        report.write_text(json.dumps(evidence, indent=2) + '\n')

    def run(arguments, phase, timeout):
        log = reports / ('arrow-source-acceptance-' + phase + '.log')
        with log.open('w') as output:
            subprocess.run([str(value) for value in arguments], cwd=project, env=environment,
                           stdout=output, stderr=subprocess.STDOUT, check=True, timeout=timeout)
        return log.read_text()

    save()
    try:
        run(['cmake', '-S', project, '-B', work, '-G', 'Ninja',
             '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_CXX_FLAGS_RELEASE=-O1 -DNDEBUG -g0',
             '-DDUGRES_WITH_VELOX=OFF', '-DDUGRES_WITH_ARROW=ON', '-DBUILD_TESTING=ON',
             '-DDUGRES_ARROW_ROOT=' + str(prefix), '-DDUGRES_REQUIRE_FLIGHT_SQL=ON',
             '-DCMAKE_PREFIX_PATH=' + ';'.join(str(path) for path in search)], 'configure', 120)
        run(['cmake', '--build', work, '--target', 'arrow_bridge_tests', '--parallel', '1'], 'build', 600)
        executable = work / 'src/arrow/arrow_bridge_tests'
        linked = run(['ldd', executable], 'ldd', 30)
        if 'not found' in linked:
            raise RuntimeError('A native C++ runtime dependency cannot be resolved')
        loaded = {}
        for line in linked.splitlines():
            match = re.match(r'\s*(\S+)\s+=>\s+(/\S+)\s+\(', line)
            if match:
                loaded[match.group(1)] = Path(match.group(2)).resolve(strict=True)
        for name, library in expected.items():
            matches = [path for soname, path in loaded.items()
                       if soname.startswith('lib' + name + '.so.')]
            if matches != [library]:
                raise RuntimeError('The C++ test did not load the verified source-built library: ' + name)
        protobuf = [path for name, path in loaded.items() if name.startswith('libprotobuf.so.')]
        if len(protobuf) != 1 or (prerequisite and not protobuf[0].is_relative_to(prerequisite)):
            raise RuntimeError('The C++ test must use one shared native protobuf ABI')
        grpc = [path for name, path in loaded.items() if name.startswith(('libgrpc.so.', 'libgrpc++.so.'))]
        if len(grpc) != 2 or (prerequisite and any(not path.is_relative_to(prerequisite) for path in grpc)):
            raise RuntimeError('The C++ test must use the matching shared native gRPC installation')
        output = run(['ctest', '--test-dir', work, '-R', '^arrow_bridge_roundtrip$',
                      '--output-on-failure', '-V'], 'ctest', 120)
        for message in ('100% tests passed, 0 tests failed out of 1',
                        'Arrow Flight SQL C++ Execute/DoGet protocol test passed',
                        'Arrow C++ conversion, IPC, Parquet and localhost Flight tests passed'):
            if message not in output:
                raise RuntimeError('The expected native Arrow acceptance test did not execute')
        evidence.update(status='passed', executable_sha256=digest(executable),
                        checks={'typed_nested_conversion_and_validation': True,
                                'ipc_exact_roundtrip_and_malformed_input': True,
                                'parquet_exact_and_typed_empty_roundtrip': True,
                                'localhost_grpc_flight_roundtrip': True,
                                'upstream_flight_sql_execute_and_doget': True,
                                'all_four_source_built_libraries_loaded': True,
                                'one_shared_native_protobuf_and_grpc_abi': True},
                        loaded_libraries=[{'soname': name, 'path': str(path), 'sha256': digest(path)}
                                          for name, path in sorted(loaded.items())],
                        limitations=['The Flight servers serve an in-memory typed protocol fixture, not PostgreSQL queries.',
                                     'This test does not rebuild or relink the verified Velox daemon.',
                                     'Authentication, TLS, driver conformance and complete Docker packaging have separate gates.'])
        save()
        print('Passed source-built Arrow IPC, Parquet, Flight and Flight SQL C++ acceptance')
    except Exception as error:
        evidence.update(status='failed', error=str(error))
        save()
        raise


if __name__ == '__main__':
    main()

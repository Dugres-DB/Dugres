#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build the acquired node-postgres protocol and a checked native client bundle."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def lock_entries(text):
    """Read the scalar/dependency subset used by selected Yarn v1 entries."""
    result, current, section = {}, None, None
    for line in text.splitlines():
        if not line or line.startswith('#'):
            continue
        if not line.startswith(' '):
            if not line.endswith(':'):
                raise ValueError('Unexpected Yarn lock header')
            selectors = re.findall(r'"([^"]+)"|([^, ]+)', line[:-1])
            current, section = {'dependencies': {}, 'optionalDependencies': {}}, None
            for quoted, bare in selectors:
                result[quoted or bare] = current
        elif line.startswith('  ') and not line.startswith('    '):
            key, _, value = line.strip().partition(' ')
            if key.endswith(':'):
                section = key[:-1]
                if section not in ('dependencies', 'optionalDependencies'):
                    raise ValueError('Unknown Yarn lock section')
            else:
                current[key] = json.loads(value) if value.startswith('"') else value
                section = None
        elif line.startswith('    '):
            match = re.fullmatch(r'    ("[^"]+"|\S+) ("[^"]+"|\S+)', line)
            if not match:
                raise ValueError('Unexpected Yarn dependency syntax')
            key, value = match.groups()
            key = json.loads(key) if key.startswith('"') else key
            value = json.loads(value) if value.startswith('"') else value
            current[section][key] = value
    return result


def download(url, path, integrity):
    algorithm, expected = integrity.split('-', 1)
    if algorithm not in ('sha1', 'sha256', 'sha512') or not url.startswith('https://'):
        raise ValueError('Unsupported checked download')
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url.split('#')[0], timeout=90) as source, path.with_suffix('.part').open('wb') as output:
            shutil.copyfileobj(source, output)
        path.with_suffix('.part').replace(path)
    actual = base64.b64encode(hashlib.new(algorithm, path.read_bytes()).digest()).decode()
    if actual != expected:
        raise ValueError('Downloaded archive does not match its immutable integrity')


def unpack(archive, target):
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as stream:
        roots = {Path(entry.name).parts[0] for entry in stream.getmembers() if entry.name}
        if len(roots) != 1:
            raise ValueError('Archive must contain one package root')
        root = next(iter(roots))
        temporary = target.parent / ('.' + target.name + '-extract')
        temporary.mkdir(exist_ok=False)
        try:
            stream.extractall(temporary, filter='data')
            for path in (temporary / root).iterdir():
                shutil.move(str(path), target / path.name)
        finally:
            shutil.rmtree(temporary)


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path('/workspace/dependencies/node-postgres'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-node-build'))
    parser.add_argument('--prefix', type=Path, default=Path('/workspace/scratch/dugres-node-client'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    args = parser.parse_args()
    for path in (args.work_root, args.prefix, args.reports):
        path.mkdir(parents=True, exist_ok=True)
    existing_bundle = args.prefix / 'node-client-runtime.tar.gz'
    minimum_free = (256 + 8) * 1024 * 1024 + (existing_bundle.stat().st_size if existing_bundle.exists() else 64 * 1024 * 1024)
    if not (args.prefix / json.loads((project / 'tools/build-prometheus.lock.json').read_text())['node']['filename']).exists():
        minimum_free += 32 * 1024 * 1024
    if shutil.disk_usage(args.prefix).free < minimum_free:
        raise RuntimeError('The client bundle requires the filesystem reserve plus archive space')
    sys.path.insert(0, str(project / 'tools/dependencies'))
    from export_build_sources import export_source
    from resolve_sources import anonymous_environment
    immutable = args.work_root / 'immutable-source'
    provenance = export_source('node-postgres', args.source, immutable, project / 'tools/dependencies/sources.lock.json')
    source = args.work_root / 'source'
    if source.exists():
        shutil.rmtree(source)
    shutil.copytree(immutable, source)
    patch = project / 'tools/dependencies/patches/node-postgres-binary-results.patch'
    changed = ['packages/pg-protocol/src/messages.ts', 'packages/pg-protocol/src/parser.ts']
    if re.findall(r'^\+\+\+ b/(.+)$', patch.read_text(), re.MULTILINE) != changed:
        raise ValueError('Downstream patch changes unexpected source paths')
    subprocess.run(['patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', str(patch)], cwd=source,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True, text=True)
    patch_evidence = {'path': str(patch.relative_to(project)), 'sha256': sha256(patch),
        'modified_files': {name: {'upstream_sha256': sha256(immutable / name), 'patched_sha256': sha256(source / name)} for name in changed}}
    lock = lock_entries((source / 'yarn.lock').read_text())
    tool = json.loads((project / 'tools/build-prometheus.lock.json').read_text())['node']
    archive = args.work_root / 'downloads' / tool['filename']
    retained_archive = args.prefix / tool['filename']
    if not archive.exists() and retained_archive.exists():
        archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(retained_archive, archive)
    download(tool['url'], archive, 'sha256-' + base64.b64encode(bytes.fromhex(tool['sha256'])).decode())
    sdk = args.work_root / 'node'
    if sdk.exists():
        shutil.rmtree(sdk)
    unpack(archive, sdk)
    node = sdk / 'bin/node'
    environment = anonymous_environment()
    environment.update(NODE_OPTIONS='', NODE_PATH='', TZ='UTC')
    version = subprocess.check_output([str(node), '--version'], env=environment, text=True).strip()
    if version != 'v' + tool['version']:
        raise ValueError('The checked Node SDK reports an unexpected version')
    modules = source / 'node_modules'
    modules.mkdir(exist_ok=True)
    inventory, installed = [], {}

    def external(name, requirement):
        entry = lock[name + '@' + requirement]
        if name in installed:
            if installed[name] != entry['version']:
                raise ValueError('Scoped dependency closure requires nested versions: ' + name)
            return
        target = modules / name
        artifact = args.work_root / 'downloads' / (name.replace('/', '-') + '-' + entry['version'] + '.tgz')
        download(entry['resolved'], artifact, entry['integrity'])
        if target.exists():
            shutil.rmtree(target)
        unpack(artifact, target)
        package = json.loads((target / 'package.json').read_text())
        if package['name'] != name or package['version'] != entry['version']:
            raise ValueError('Package identity differs from Yarn lock')
        if package.get('dependencies', {}) != entry['dependencies']:
            raise ValueError('Package dependencies differ from Yarn lock: ' + name)
        if entry['optionalDependencies'] or package.get('optionalDependencies'):
            raise ValueError('Selected external optional dependencies require explicit closure review: ' + name)
        installed[name] = entry['version']
        inventory.append({'name': name, 'version': entry['version'], 'integrity': entry['integrity'],
                          'role': 'compile-only' if name in ('typescript', '@types/node', '@types/mocha') else 'runtime',
                          'archive_sha256': sha256(artifact), 'source': 'immutable-upstream-yarn-lock'})
        for child, requested in entry['dependencies'].items():
            external(child, requested)

    internal = ['pg', 'pg-connection-string', 'pg-pool', 'pg-protocol', 'pg-cloudflare']
    for name in internal:
        target = modules / name
        if target.is_symlink():
            target.unlink()
        target.symlink_to(Path('../packages') / name, target_is_directory=True)
    for name in internal:
        package = json.loads((source / 'packages' / name / 'package.json').read_text())
        inventory.append({'name': name, 'version': package['version'], 'source': 'verified-acquired-git', 'role': 'runtime'})
        if any(child not in internal for child in package.get('optionalDependencies', {})):
            raise ValueError('Selected workspace optional dependency requires explicit closure review: ' + name)
        for child, requested in package.get('dependencies', {}).items():
            if child not in internal:
                external(child, requested)
    for name, requested in [('typescript', '^6.0.3'), ('@types/node', '^16'), ('@types/mocha', '^10.0.10')]:
        external(name, requested)
    report = {'status': 'failed', 'recorded_at': datetime.now(timezone.utc).isoformat(),
              'scope': 'actual source-built node-postgres protocol and native Node client bundle; no Docker or conformance claim',
              'source': provenance, 'node_tool': tool, 'observed_node_version': version,
              'builder_sha256': sha256(__file__),
              'downstream_patch': patch_evidence,
              'yarn_lock_sha256': sha256(source / 'yarn.lock'), 'packages': inventory,
              'source_build_completed': False, 'runtime_verified': False}
    try:
        compile_output = []
        for package in ('pg-protocol', 'pg-cloudflare'):
            package_root = source / 'packages' / package
            # These outputs are absent from the immutable upstream tree. A
            # reused incremental build must not authenticate stale/edited JS.
            shutil.rmtree(package_root / 'dist', ignore_errors=True)
            for generated in package_root.glob('*.tsbuildinfo'):
                generated.unlink()
            result = subprocess.run([str(node), str(modules / 'typescript/lib/tsc.js'), '--project',
                str(package_root / 'tsconfig.json')], env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
            compile_output.append(result.stdout)
            if result.returncode:
                raise RuntimeError('Actual TypeScript compilation failed: ' + package + '\n' + result.stdout)
        (args.reports / 'node-client-compile.log').write_text('\n'.join(compile_output))
        # Execute the acquired suites unchanged. Their describe/it-only API is
        # provided by Node's standard test runner, rather than a mock protocol.
        test_root = source / 'packages/pg-protocol/dist'
        test_program = ("Object.assign(globalThis,{describe:require('node:test').describe,it:require('node:test').it});"
            "require(" + json.dumps(str(test_root / 'inbound-parser.test.js')) + ");"
            "require(" + json.dumps(str(test_root / 'outbound-serializer.test.js')) + ");")
        suite = subprocess.run([str(node), '-e', test_program], env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
        (args.reports / 'node-client-upstream-protocol-tests.log').write_text(suite.stdout)
        if suite.returncode:
            raise RuntimeError('The acquired parser/serializer assertions failed under the Node test runner')
        report['upstream_protocol_test_status'] = 'passed'
        report['upstream_protocol_test_runner'] = 'Node standard node:test describe/it; compiled acquired test files unchanged'
        report['upstream_protocol_test_log_sha256'] = sha256(args.reports / 'node-client-upstream-protocol-tests.log')
        report['source'] = export_source('node-postgres', args.source, immutable, project / 'tools/dependencies/sources.lock.json')
        if sha256(patch) != patch_evidence['sha256'] or any(sha256(source / name) != item['patched_sha256'] for name, item in patch_evidence['modified_files'].items()):
            raise ValueError('Downstream patch inputs changed during compilation')
        runtime = args.work_root / 'runtime'
        if runtime.exists():
            shutil.rmtree(runtime)
        (runtime / 'bin').mkdir(parents=True)
        shutil.copy2(node, runtime / 'bin/node')
        shutil.copy2(sdk / 'LICENSE', runtime / 'Node-LICENSE')
        shutil.copy2(immutable / 'LICENSE', runtime / 'node-postgres-LICENSE')
        runtime_modules = runtime / 'node_modules'
        runtime_modules.mkdir()
        for package in inventory:
            name = package['name']
            if name in ('typescript', '@types/node', '@types/mocha'):
                continue
            shutil.copytree((modules / name).resolve(), runtime_modules / name, symlinks=False)
        shutil.copy2(project / 'test/clients/node_acceptance.js', runtime / 'node_acceptance.js')
        hashes = {str(path.relative_to(runtime)): sha256(path) for path in sorted(runtime.rglob('*')) if path.is_file()}
        (runtime / 'SHA256.json').write_text(json.dumps(hashes, indent=2) + '\n')
        bundle = args.prefix / 'node-client-runtime.tar.gz'
        with tarfile.open(bundle.with_suffix('.part'), 'w:gz') as stream:
            stream.add(runtime, arcname='runtime')
        bundle.with_suffix('.part').replace(bundle)
        retained_sdk = args.prefix / tool['filename']
        if not retained_sdk.exists():
            shutil.copy2(archive, retained_sdk)
        if sha256(retained_sdk) != tool['sha256']:
            raise ValueError('Retained official Node SDK archive differs from the lock')
        report.update(status='passed', source_build_completed=True, bundle_sha256=sha256(bundle),
                      bundle_bytes=bundle.stat().st_size, node_binary_sha256=sha256(node),
                      client_source_sha256=sha256(project / 'test/clients/node_acceptance.js'))
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        (args.reports / 'node-client-build.json').write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: actual acquired node-postgres, locked Node/TypeScript and runtime dependency integrity')


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build the DUGRES acceptance client from the acquired, immutable pgx source."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile


def sha256(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path('/workspace/dependencies/pgx'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-pgx-build'))
    parser.add_argument('--go-root', type=Path, default=Path('/dev/shm/dugres-prometheus-build/tools/go'))
    parser.add_argument('--go-archive-root', type=Path, default=Path('/workspace/scratch/dugres-exporter-tools'))
    parser.add_argument('--prefix', type=Path, default=Path('/workspace/scratch/dugres-pgx-acceptance'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    args = parser.parse_args()
    for path in (args.work_root, args.prefix, args.reports):
        path.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(args.prefix).free < 280 * 1024 * 1024:
        raise RuntimeError('The pgx build requires the shared filesystem reserve plus room for its client')
    sys.path.insert(0, str(project / 'tools/dependencies'))
    from export_build_sources import export_source
    from resolve_sources import anonymous_environment
    lock = project / 'tools/dependencies/sources.lock.json'
    export = export_source('pgx', args.source, args.work_root / 'source', lock)
    tool = json.loads((project / 'tools/build-prometheus.lock.json').read_text())['go']
    archive = args.go_archive_root / tool['filename']
    if sha256(archive) != tool['sha256']:
        raise RuntimeError('The official Go SDK archive differs from its locked checksum')
    verified_files = 0
    # A reused SDK must match the checked archive, including its compiler inputs.
    with tarfile.open(archive) as stream:
        if not (args.go_root / 'bin/go').exists():
            args.go_root.parent.mkdir(parents=True, exist_ok=True)
            stream.extractall(args.go_root.parent, filter='data')
        for entry in stream:
            if entry.isfile():
                relative = Path(entry.name).relative_to('go')
                installed = args.go_root / relative
                expected = hashlib.sha256(stream.extractfile(entry).read()).hexdigest()
                if not installed.is_file() or sha256(installed) != expected:
                    raise RuntimeError('The reused Go SDK differs from the official checked archive')
                verified_files += 1
    module = args.work_root / 'client'
    module.mkdir(exist_ok=True)
    client = project / 'test/clients/pgx_acceptance.go'
    shutil.copy2(client, module / 'main.go')
    shutil.copy2(args.work_root / 'source/go.sum', module / 'go.sum')
    # The dependency version is a Go module requirement, not a DUGRES release.
    (module / 'go.mod').write_text('module dugres.local/pgx-acceptance\n\ngo 1.25.0\n\n'
        'require github.com/jackc/pgx/v5 v5.0.0\n\n'
        'replace github.com/jackc/pgx/v5 => ' + str((args.work_root / 'source').resolve()) + '\n')
    environment = anonymous_environment()
    temporary = args.work_root / 'tmp'
    temporary.mkdir(exist_ok=True)
    environment.update(GOROOT=str(args.go_root), GOTOOLCHAIN='local', GOMAXPROCS='1', GOMEMLIMIT='256MiB',
        CGO_ENABLED='0', GOCACHE=str(args.work_root / 'go-cache'), GOPATH=str(args.work_root / 'gopath'),
        GOMODCACHE=str(args.work_root / 'go-modules'), GOPROXY='https://proxy.golang.org', GOSUMDB='sum.golang.org',
        GOPRIVATE='', GONOPROXY='', GONOSUMDB='', GOENV='off', GOFLAGS='', TMPDIR=str(temporary),
        GOTMPDIR=str(temporary))
    go = args.go_root / 'bin/go'
    binary = args.prefix / 'pgx_acceptance'
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
        'scope': 'native pinned-source pgx client build; not a Docker image or license approval',
        'source': export, 'client_source_sha256': sha256(client), 'go_tool': tool,
        'sdk_archive_files_verified': verified_files, 'source_build_completed': False, 'runtime_verified': False}
    commands = [('version', ['version']), ('mod-tidy', ['mod', 'tidy']),
        ('mod-verify', ['mod', 'verify']),
        ('build', ['build', '-p=1', '-trimpath', '-buildvcs=false', '-o', str(binary), '.'])]
    try:
        for name, arguments in commands:
            result = subprocess.run([str(go), *arguments], cwd=module, env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600)
            (args.reports / ('pgx-' + name + '.log')).write_text(result.stdout)
            if result.returncode:
                raise RuntimeError('Real pgx build step failed: ' + name)
            if name == 'version':
                report['observed_go_version'] = result.stdout.strip()
                if tool['version'] not in result.stdout:
                    raise RuntimeError('The installed Go tool does not match the locked SDK version')
            if name == 'mod-verify' and result.stdout.strip() != 'all modules verified':
                raise RuntimeError('Go module verification did not confirm every downloaded module')
        # Verify the immutable tree again after the Go tools have run.
        report['source'] = export_source('pgx', args.source, args.work_root / 'source', lock)
        report.update(status='passed', source_build_completed=True, binary_sha256=sha256(binary),
            binary_bytes=binary.stat().st_size, go_mod_sha256=sha256(module / 'go.mod'),
            go_sum_sha256=sha256(module / 'go.sum'))
        modules = subprocess.check_output([str(go), 'list', '-m', '-json', 'all'], cwd=module,
            env=environment, text=True, timeout=60)
        decoder, inventory = json.JSONDecoder(), []
        while modules.strip():
            entry, end = decoder.raw_decode(modules.lstrip())
            inventory.append(entry)
            modules = modules.lstrip()[end:]
        (args.reports / 'pgx-go-modules.json').write_text(json.dumps(inventory, indent=2) + '\n')
        for name in ('go.mod', 'go.sum'):
            shutil.copy2(module / name, args.prefix / name)
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        (args.reports / 'pgx-build.json').write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: immutable pgx source, checked Go SDK, verified modules, and native client build')


if __name__ == '__main__':
    main()

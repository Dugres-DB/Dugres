#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build pinned Prometheus, including both upstream web applications."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.request

RESERVE = 256 * 1024 * 1024


def digest(path, algorithm='sha256'):
    result = hashlib.new(algorithm)
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def asset_inventory(ui):
    assets = []
    for application in ('react-app', 'mantine-ui'):
        directory = ui / 'static' / application
        if not (directory / 'index.html').is_file() or not list(directory.rglob('*.js')):
            raise RuntimeError('Actual upstream UI assets are not built: ' + application)
        for path in sorted(directory.rglob('*')):
            if path.is_symlink():
                raise RuntimeError('Built UI assets must not contain symbolic links')
            if path.is_file():
                assets.append({'path': path.relative_to(ui).as_posix(), 'bytes': path.stat().st_size,
                               'sha256': digest(path)})
    return assets


def checked_archive(entry, downloads, alternative=None):
    archive = alternative if alternative is not None and alternative.is_file() else downloads / entry['filename']
    if not archive.exists():
        partial = archive.with_suffix(archive.suffix + '.partial')
        with urllib.request.urlopen(entry['url']) as source, partial.open('wb') as output:
            shutil.copyfileobj(source, output)
        partial.replace(archive)
    if 'sha256' in entry:
        valid = digest(archive) == entry['sha256']
    else:
        algorithm, encoded = entry['integrity'].split('-', 1)
        valid = bytes.fromhex(digest(archive, algorithm)) == base64.b64decode(encoded)
    if not valid:
        raise RuntimeError('Build-tool checksum mismatch: ' + entry['filename'])
    return archive


def run(arguments, *, cwd, environment, log, work):
    with log.open('w') as output:
        process = subprocess.Popen([str(x) for x in arguments], cwd=cwd, env=environment,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while process.poll() is None:
                memory = Path('/sys/fs/cgroup/memory.current')
                if memory.exists() and int(memory.read_text()) > 7300 * 1024 * 1024:
                    raise RuntimeError('Prometheus build stopped at the shared memory reserve; completed cache is retained')
                if shutil.disk_usage(work).free < RESERVE:
                    raise RuntimeError('Prometheus build stopped at the filesystem reserve; completed cache is retained')
                time.sleep(1)
            if process.returncode:
                raise RuntimeError('Real Prometheus build step failed; inspect ' + str(log))
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, default=Path('/dev/shm/dugres-prometheus-build/acquired'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-prometheus-build'))
    parser.add_argument('--prefix', type=Path, default=Path('/dev/shm/dugres-prometheus-runtime'))
    parser.add_argument('--archive-root', type=Path, default=Path('/workspace/scratch/dugres-prometheus'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--phase', choices=('ui', 'server', 'all'), default='all')
    args = parser.parse_args()
    for path in (args.work_root, args.prefix, args.archive_root, args.reports):
        path.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(project / 'tools/dependencies'))
    from export_build_sources import export_source
    from resolve_sources import anonymous_environment
    lock_path = project / 'tools/dependencies/sources.lock.json'
    source_pin = next(x for x in json.loads(lock_path.read_text())['sources'] if x['name'] == 'prometheus')
    source = args.work_root / 'source'
    export = export_source('prometheus', args.source_root / 'prometheus', source, lock_path)
    ui = source / 'web/ui'
    attestation_path = args.reports / 'prometheus-ui-assets.json'
    if args.phase == 'server':
        if not attestation_path.is_file():
            raise RuntimeError('Server phase requires the retained successful UI build attestation')
        previous = json.loads(attestation_path.read_text())
        if previous.get('source_commit') != source_pin['commit'] or previous.get('status') != 'passed' or \
                previous.get('assets') != asset_inventory(ui):
            raise RuntimeError('Built UI assets differ from the verified UI build attestation')
    tools = json.loads((project / 'tools/build-prometheus.lock.json').read_text())
    tool_root, downloads = args.work_root / 'tools', args.work_root / 'downloads'
    tool_root.mkdir(exist_ok=True)
    downloads.mkdir(exist_ok=True)
    go_root = tool_root / 'go'
    if not (go_root / 'bin/go').exists():
        official = Path('/workspace/scratch/dugres-exporter-tools') / tools['go']['filename']
        archive = checked_archive(tools['go'], downloads, official)
        with tarfile.open(archive) as stream:
            stream.extractall(tool_root, filter='data')
    node_root = tool_root / tools['node']['filename'].removesuffix('.tar.xz')
    build_ui = args.phase in ('ui', 'all')
    if build_ui and not (node_root / 'bin/node').exists():
        archive = checked_archive(tools['node'], downloads)
        with tarfile.open(archive) as stream:
            stream.extractall(tool_root, filter='data')
    pnpm_root = tool_root / 'pnpm'
    if build_ui and not (pnpm_root / 'package/bin/pnpm.cjs').exists():
        archive = checked_archive(tools['pnpm'], downloads)
        pnpm_root.mkdir(exist_ok=True)
        with tarfile.open(archive) as stream:
            stream.extractall(pnpm_root, filter='data')
    shim = tool_root / 'bin'
    shim.mkdir(exist_ok=True)
    launcher = shim / 'pnpm'
    launcher.write_text('#!/bin/sh\nexec ' + shlex.quote(str(node_root / 'bin/node')) + ' ' +
                        shlex.quote(str(pnpm_root / 'package/bin/pnpm.cjs')) + ' "$@"\n')
    launcher.chmod(0o755)
    empty = tool_root / 'empty.npmrc'
    empty.write_text('')
    temporary = args.work_root / 'tmp'
    temporary.mkdir(exist_ok=True)
    environment = anonymous_environment()
    for key in list(environment):
        if key.startswith(('NPM_', 'PNPM_', 'COREPACK_', 'npm_config_')) or key in ('NODE_AUTH_TOKEN', 'NODE_OPTIONS'):
            environment.pop(key, None)
    environment.update(PATH=str(shim) + ':' + str(node_root / 'bin') + ':' + environment.get('PATH', ''),
                       GOROOT=str(go_root), GOTOOLCHAIN='local', GOMAXPROCS='1', GOMEMLIMIT='256MiB',
                       CGO_ENABLED='0', GOCACHE=str(args.work_root / 'go-cache'),
                       GOPATH=str(args.work_root / 'gopath'), GOMODCACHE=str(args.work_root / 'go-modules'),
                       GOPROXY='https://proxy.golang.org', GOSUMDB='sum.golang.org', GOPRIVATE='',
                       GONOPROXY='', GONOSUMDB='', GOENV='off', GOFLAGS='',
                       TMPDIR=str(temporary), GOTMPDIR=str(temporary),
                       NODE_OPTIONS='--max-old-space-size=1536',
                       XDG_CACHE_HOME=str(args.work_root / 'cache'),
                       XDG_DATA_HOME=str(args.work_root / 'data'),
                       XDG_STATE_HOME=str(args.work_root / 'state'),
                       PNPM_HOME=str(args.work_root / 'pnpm-home'),
                       npm_config_userconfig=str(empty), npm_config_globalconfig=str(empty),
                       npm_config_cache=str(args.work_root / 'npm-cache'), npm_config_registry='https://registry.npmjs.org')
    go, node = go_root / 'bin/go', node_root / 'bin/node'
    cache_checkpoint = args.archive_root / 'go-cache-checkpoint.tar.gz'
    if cache_checkpoint.is_file() and not any((args.work_root / 'go-cache').glob('*/*-a')):
        from checkpoint_go_cache import restore
        restore(args.work_root / 'go-cache', cache_checkpoint)
    programs = [('go', go, 'version')]
    if build_ui:
        programs += [('node', node, '--version'), ('pnpm', launcher, '--version')]
    versions = {name: subprocess.check_output([str(path), flag], env=environment, text=True).strip()
                for name, path, flag in programs}
    report_path = args.reports / 'prometheus-build.json'
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(),
              'scope': 'native source build; not a Docker image or license approval',
              'source': {k: source_pin[k] for k in ('name', 'url', 'commit')},
              'source_export': export, 'tools': tools, 'versions': versions,
              'source_build_completed': False, 'ui_build_completed': False,
              'runtime_verified': False, 'license_audit_complete': False}
    report_path.write_text(json.dumps(report, indent=2) + '\n')
    if build_ui:
        install = [launcher, 'install', '--frozen-lockfile', '--store-dir', args.work_root / 'pnpm-store',
                   '--child-concurrency=1', '--network-concurrency=4']
        run(install, cwd=ui, environment=environment, log=args.reports / 'prometheus-ui-install.log', work=args.work_root)
        run(install, cwd=ui / 'react-app', environment=environment,
            log=args.reports / 'prometheus-ui-legacy-install.log', work=args.work_root)
        run([launcher, 'run', 'build'], cwd=ui, environment=environment,
            log=args.reports / 'prometheus-ui-build.log', work=args.work_root)
        run(['bash', source / 'scripts/compress_assets.sh'], cwd=source, environment=environment,
            log=args.reports / 'prometheus-ui-compress.log', work=args.work_root)
    assets = asset_inventory(ui)
    if args.phase in ('ui', 'all'):
        attestation_path.write_text(json.dumps({'status': 'passed', 'source_commit': source_pin['commit'],
            'recorded_at': datetime.now(timezone.utc).isoformat(), 'assets': assets,
            'observed_tool_versions': versions, 'build_tools': tools,
            'reconstructed_from_retained_build_evidence': False}, indent=2) + '\n')
    report['ui_build_completed'] = True
    report['ui_assets'] = assets
    report['ui_attestation_sha256'] = digest(attestation_path)
    report_path.write_text(json.dumps(report, indent=2) + '\n')
    if args.phase == 'ui':
        print('Built both actual upstream Prometheus web applications')
        return
    executable = args.prefix / 'bin/prometheus'
    executable.parent.mkdir(exist_ok=True)
    flags = ('-s -w -X github.com/prometheus/common/version.Version=source '
             '-X github.com/prometheus/common/version.Revision=' + source_pin['commit'] +
             ' -X github.com/prometheus/common/version.Branch=pinned-source '
             '-X github.com/prometheus/common/version.BuildUser=Dugres-DB')
    checkpoint_command = [sys.executable, project / 'tools/dependencies/checkpoint_go_cache.py',
                          'capture', '--cache', args.work_root / 'go-cache', '--output', cache_checkpoint]
    with (args.reports / 'prometheus-cache-checkpoint.log').open('w') as checkpoint_log:
        watcher = subprocess.Popen([str(value) for value in checkpoint_command] + ['--watch-pid', str(os.getpid())],
                                   stdout=checkpoint_log, stderr=subprocess.STDOUT)
        try:
            run([go, 'build', '-mod=readonly', '-trimpath', '-buildvcs=false', '-p=1',
                 '-tags=netgo,builtinassets', '-ldflags', flags, '-o', executable, './cmd/prometheus'],
                cwd=source, environment=environment, log=args.reports / 'prometheus-compile.log', work=args.work_root)
            run([go, 'mod', 'verify'], cwd=source, environment=environment,
                log=args.reports / 'prometheus-modules.log', work=args.work_root)
        finally:
            if watcher.poll() is None:
                watcher.terminate()
            watcher.wait(timeout=30)
            # Capture completed entries after both successful and interrupted
            # builds. A cache failure must not replace the compiler's error.
            subprocess.run([str(value) for value in checkpoint_command], stdout=checkpoint_log,
                           stderr=subprocess.STDOUT, timeout=180, check=False)
    build_info = subprocess.check_output([str(go), 'version', '-m', str(executable)], env=environment, text=True)
    (args.reports / 'prometheus-build-info.txt').write_text(build_info)
    output = args.archive_root / 'prometheus-native-runtime.tar.gz'
    partial = output.with_suffix('.gz.partial')
    if shutil.disk_usage(args.archive_root).free < RESERVE + 32 * 1024 * 1024:
        raise RuntimeError('Insufficient persistent reserve for the native runtime archive')
    with tarfile.open(partial, 'w:gz', compresslevel=3) as archive:
        archive.add(executable, arcname='bin/prometheus')
        for name in ('LICENSE', 'NOTICE'):
            archive.add(source / name, arcname='share/prometheus/' + name)
    if shutil.disk_usage(args.archive_root).free < RESERVE:
        partial.unlink(missing_ok=True)
        raise RuntimeError('Preserving persistent filesystem reserve')
    partial.replace(output)
    report.update(source_build_completed=True, binary=str(executable), binary_sha256=digest(executable),
                  binary_bytes=executable.stat().st_size, builtin_ui_assets=True,
                  upstream_go_sum_verified=True, runtime_archive=str(output), runtime_archive_sha256=digest(output))
    report_path.write_text(json.dumps(report, indent=2) + '\n')
    print('Built actual Prometheus server with both upstream web applications')


if __name__ == '__main__':
    main()

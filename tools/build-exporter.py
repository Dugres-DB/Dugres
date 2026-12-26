#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build the pinned real postgres_exporter with a verified private Go toolchain."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.request


RESERVE = 256 * 1024 * 1024


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, default=Path('/workspace/dependencies'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-exporter-build'))
    parser.add_argument('--tool-root', type=Path, default=Path('/workspace/scratch/dugres-exporter-tools'))
    parser.add_argument('--prefix', type=Path, default=Path('/workspace/scratch/dugres-exporter'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    args = parser.parse_args()
    for path in (args.work_root, args.tool_root, args.prefix, args.reports):
        path.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(project / 'tools/dependencies'))
    from resolve_sources import anonymous_environment
    from export_build_sources import export_source
    source = args.source_root / 'postgres-exporter'
    locked = next(item for item in json.loads((project / 'tools/dependencies/sources.lock.json').read_text())['sources']
                  if item['name'] == 'postgres-exporter')
    environment = anonymous_environment()
    stage = args.work_root / 'source'
    source_export = export_source('postgres-exporter', source, stage,
                                  project / 'tools/dependencies/sources.lock.json')
    tool = json.loads((project / 'tools/build-exporter.lock.json').read_text())['go']
    toolchain = args.tool_root / 'go'
    if not (toolchain / 'bin/go').is_file():
        archive = args.tool_root / tool['filename']
        if not archive.exists():
            if shutil.disk_usage(args.tool_root).free < RESERVE + 350 * 1024 * 1024:
                raise RuntimeError('Insufficient durable disk reserve for the private Go toolchain')
            with urllib.request.urlopen(tool['url']) as response, archive.open('wb') as output:
                shutil.copyfileobj(response, output)
        if digest(archive) != tool['sha256']:
            raise RuntimeError('Official Go toolchain checksum mismatch')
        with tarfile.open(archive, 'r:gz') as stream:
            stream.extractall(args.tool_root, filter='data')
        archive.unlink()
    go = toolchain / 'bin/go'
    environment.update(GOROOT=str(toolchain), GOTOOLCHAIN='local', GOMAXPROCS='1', GOMEMLIMIT='256MiB',
                       CGO_ENABLED='0', GOCACHE=str(args.work_root / 'cache'),
                       GOPATH=str(args.work_root / 'gopath'), GOMODCACHE=str(args.work_root / 'modules'),
                       GOPROXY='https://proxy.golang.org', GOSUMDB='sum.golang.org',
                       GOPRIVATE='', GONOPROXY='', GONOSUMDB='', GOFLAGS='', GOENV='off')
    (args.work_root / 'tmp').mkdir(exist_ok=True)
    environment.update(TMPDIR=str(args.work_root / 'tmp'), GOTMPDIR=str(args.work_root / 'tmp'))
    version = subprocess.check_output([str(go), 'version'], env=environment, text=True).strip()
    if tool['version'] not in version:
        raise RuntimeError('Private Go toolchain version mismatch')
    output = args.work_root / 'postgres_exporter'
    flags = ('-s -w -X github.com/prometheus/common/version.Version=source '
             '-X github.com/prometheus/common/version.Revision=' + locked['commit'] +
             ' -X github.com/prometheus/common/version.BuildUser=Dugres-DB')
    log_path = args.reports / 'exporter-build.log'
    with log_path.open('w') as log:
        process = subprocess.Popen([str(go), 'build', '-mod=readonly', '-trimpath', '-buildvcs=false', '-p=1',
                                    '-ldflags', flags, '-o', str(output), './cmd/postgres_exporter'],
                                   cwd=stage, env=environment, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            while process.poll() is None:
                memory = Path('/sys/fs/cgroup/memory.current')
                if memory.exists() and int(memory.read_text()) > 7300 * 1024 * 1024:
                    raise RuntimeError('Exporter build paused at shared environment memory reserve; rerun to reuse completed cache')
                if any(shutil.disk_usage(path).free < RESERVE for path in (args.work_root, args.tool_root)):
                    raise RuntimeError('Exporter build stopped at filesystem reserve; completed cache is retained')
                time.sleep(1)
            if process.returncode:
                raise RuntimeError('Real exporter compilation failed; inspect exporter-build.log')
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    subprocess.run([str(go), 'mod', 'verify'], cwd=stage, env=environment, check=True,
                   stdout=(args.reports / 'exporter-modules.log').open('w'), stderr=subprocess.STDOUT)
    installed = args.prefix / 'bin/postgres_exporter'
    installed.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(args.prefix).free < RESERVE + output.stat().st_size:
        raise RuntimeError('Exporter installation stopped at durable filesystem reserve')
    shutil.copyfile(output, installed)
    installed.chmod(0o755)
    build_info = subprocess.check_output([str(go), 'version', '-m', str(installed)], env=environment, text=True)
    (args.reports / 'exporter-build-info.txt').write_text(build_info)
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(),
              'scope': 'native component source build; no Docker or release artifact',
              'source': {key: locked[key] for key in ('name', 'url', 'commit')},
              'source_export': source_export,
              'toolchain': tool, 'go_version': version,
              'binary': str(installed), 'sha256': digest(installed),
              'upstream_go_sum_verified': True, 'license_audit_complete': False,
              'integration_verified': False}
    (args.reports / 'exporter-build.json').write_text(json.dumps(report, indent=2) + '\n')
    print('Built actual postgres_exporter from pinned source: ' + str(installed))


if __name__ == '__main__':
    main()

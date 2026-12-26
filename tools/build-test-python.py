#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Install checksum-locked test-only DuckDB/protobuf wheels outside the runtime."""
import argparse
import hashlib
import json
import platform
from pathlib import Path
import subprocess
import sys
import urllib.request
import venv


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    parser.add_argument('--reports', type=Path, required=True)
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12) or platform.machine() != 'x86_64':
        raise RuntimeError('The checked differential wheel set requires CPython 3.12/Linux x86_64')
    lock = json.loads((project / 'test/differential-dependencies.lock.json').read_text())
    downloads = args.prefix.parent / 'test-wheel-downloads'
    downloads.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    wheels = []
    for package in lock['packages']:
        path = downloads / package['filename']
        if not path.exists():
            with urllib.request.urlopen(package['url'], timeout=60) as response:
                raw = response.read()
            if hashlib.sha256(raw).hexdigest() != package['sha256']:
                raise RuntimeError('Differential test dependency checksum mismatch')
            path.write_bytes(raw)
        if hashlib.sha256(path.read_bytes()).hexdigest() != package['sha256']:
            raise RuntimeError('Cached differential test wheel checksum mismatch')
        wheels.append(path)
    venv.EnvBuilder(with_pip=True).create(args.prefix)
    subprocess.run([str(args.prefix / 'bin/python'), '-m', 'pip', '--isolated', 'install',
                    '--no-index', '--no-deps', *map(str, wheels)], check=True)
    observed = subprocess.check_output([str(args.prefix / 'bin/python'), '-c',
        'import json,importlib.metadata as m;print(json.dumps({n:m.version(n) for n in ["duckdb","protobuf"]}))'], text=True)
    versions = json.loads(observed)
    if versions != {p['name']: p['version'] for p in lock['packages']}:
        raise RuntimeError('Installed test dependency versions differ from the checked wheel set')
    (args.reports / 'test-python-build.json').write_text(json.dumps({
        'status': 'passed', 'scope': 'test-only binary dependencies; no source-build or runtime packaging claim',
        'packages': lock['packages'], 'observed_versions': versions}, indent=2) + '\n')


if __name__ == '__main__':
    main()

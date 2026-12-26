#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prepare hash-verified test tools without modifying the system Python."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request
import venv


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, default=Path('/workspace/scratch/dugres-test-venv'))
    parser.add_argument('--downloads', type=Path, default=Path('/dev/shm/dugres-differential-wheels'))
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError('The locked wheels require CPython 3.12')
    project = Path(__file__).resolve().parents[1]
    lock = json.loads((project / 'test/differential-dependencies.lock.json').read_text())
    args.prefix.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(args.prefix.parent).free < 400 * 1024 * 1024:
        raise RuntimeError('Preserving 256 MiB of persistent free space requires 400 MiB before test-tool installation')
    args.downloads.mkdir(parents=True, exist_ok=True)
    wheels = []
    for item in lock['packages']:
        wheel = args.downloads / item['filename']
        if not wheel.exists():
            with urllib.request.urlopen(item['url']) as response, wheel.open('wb') as output:
                shutil.copyfileobj(response, output)
        if hashlib.sha256(wheel.read_bytes()).hexdigest() != item['sha256']:
            raise RuntimeError('Test dependency checksum mismatch: ' + item['name'])
        wheels.append(wheel)
    if not (args.prefix / 'bin/python').exists():
        venv.EnvBuilder(with_pip=True).create(args.prefix)
    python = args.prefix / 'bin/python'
    subprocess.run([str(python), '-m', 'pip', 'install', '--no-index', '--no-deps', '--no-compile',
                    *map(str, wheels)], check=True)
    subprocess.run([str(python), '-m', 'pip', 'check'], check=True)
    (args.prefix / 'dugres-test-provenance.json').write_text(json.dumps(lock, indent=2) + '\n')
    print(python)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Restore user-owned native development prerequisites from verified .deb files."""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import shutil
import shlex
import subprocess
import urllib.request

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--prefix', type=Path, default=Path('/dev/shm/dugres-velox-native'))
parser.add_argument('--downloads', type=Path, default=Path('/dev/shm/dugres-native-bootstrap'))
parser.add_argument('--env-file', type=Path, help='Write shell exports for this restored native prefix')
args = parser.parse_args()
lock = json.loads(Path(__file__).with_name('velox-native-packages.lock.json').read_text())
args.downloads.mkdir(parents=True, exist_ok=True)
args.prefix.mkdir(parents=True, exist_ok=True)

def fetch(entry):
    target = args.downloads / Path(entry['Filename']).name
    if not target.exists():
        partial = target.with_suffix(target.suffix + '.partial')
        with urllib.request.urlopen('https://deb.debian.org/debian/' + entry['Filename']) as source, partial.open('wb') as output:
            shutil.copyfileobj(source, output)
        partial.replace(target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    if digest != entry['SHA256']:
        raise RuntimeError(f"Package checksum mismatch: {entry['Package']}")
    return target

with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    paths = list(pool.map(fetch, lock['packages']))
for entry, path in zip(lock['packages'], paths):
    subprocess.run(['dpkg-deb', '-x', str(path), str(args.prefix)], check=True)
    print(f"Extracted {entry['Package']} {entry['Version']}", flush=True)
print(f"Native prefix: {args.prefix / 'usr'}")
print(f"Set M4={args.prefix / 'usr/bin/m4'} and BISON_PKGDATADIR={args.prefix / 'usr/share/bison'}")

if args.env_file:
    native = shlex.quote(str(args.prefix.resolve() / 'usr'))
    args.env_file.write_text(f'DUGRES_VELOX_NATIVE_PREFIX={native}\n'
        'export DUGRES_VELOX_NATIVE_PREFIX\n'
        'export PATH="$DUGRES_VELOX_NATIVE_PREFIX/bin:$PATH"\n'
        'export LD_LIBRARY_PATH="$DUGRES_VELOX_NATIVE_PREFIX/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\n'
        'export CMAKE_PREFIX_PATH="$DUGRES_VELOX_NATIVE_PREFIX${CMAKE_PREFIX_PATH:+;$CMAKE_PREFIX_PATH}"\n'
        'export BISON_PKGDATADIR="$DUGRES_VELOX_NATIVE_PREFIX/share/bison"\n'
        'export M4="$DUGRES_VELOX_NATIVE_PREFIX/bin/m4"\n')
    print(f'Environment exports: {args.env_file}')

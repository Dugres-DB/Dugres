#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Extract hash-locked native Arrow build prerequisites into a user prefix."""
import argparse
import concurrent.futures
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import urllib.request


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, default=Path('/dev/shm/dugres-arrow-native'))
    parser.add_argument('--downloads', type=Path, default=Path('/dev/shm/dugres-arrow-downloads'))
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    lock = json.loads(Path(__file__).with_name('arrow-native-packages.lock.json').read_text())
    args.prefix.mkdir(parents=True, exist_ok=True)
    args.downloads.mkdir(parents=True, exist_ok=True)
    prefix = args.prefix.resolve()
    if prefix in {Path('/'), Path('/usr'), Path('/usr/local')} or prefix.stat().st_uid != os.geteuid():
        raise RuntimeError('Use a user-owned development prefix, not a system directory')

    def fetch(entry):
        target = args.downloads / Path(entry['Filename']).name
        if not target.is_file():
            if shutil.disk_usage(args.downloads).free < int(entry['Size']) + 256 * 1024 * 1024:
                raise RuntimeError('Preserving 256 MiB free space for prerequisite downloads')
            partial = target.with_suffix(target.suffix + '.partial')
            with urllib.request.urlopen(lock['base_url'] + entry['Filename']) as source, partial.open('wb') as output:
                shutil.copyfileobj(source, output)
            partial.replace(target)
        if digest(target) != entry['SHA256']:
            raise RuntimeError('Prerequisite package checksum differs: ' + entry['Package'])
        return target

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        archives = list(pool.map(fetch, lock['packages']))
    for entry, archive in zip(lock['packages'], archives):
        if shutil.disk_usage(prefix).free < 256 * 1024 * 1024:
            raise RuntimeError('Preserving 256 MiB free space for prerequisite extraction')
        subprocess.run(['dpkg-deb', '-x', str(archive), str(prefix)], check=True)
        print('Extracted ' + entry['Package'] + ' ' + entry['Version'], flush=True)

    native = prefix / 'usr'
    # Debian pkg-config files use /usr, whereas extracted development files
    # belong to this prefix. Rewrite only these copies, leaving host packages
    # and their OpenSSL/zlib metadata unchanged.
    relocated = []
    def relocate(text):
        return re.sub(r'(?<![A-Za-z0-9_$])/usr(?=/|[\s"\)])', str(native), text)
    for directory in (native / 'lib/x86_64-linux-gnu/pkgconfig', native / 'share/pkgconfig'):
        if directory.exists():
            for path in directory.glob('*.pc'):
                original = path.read_text()
                updated = relocate(original)
                if updated != original:
                    path.write_text(updated)
                    relocated.append(str(path.relative_to(prefix)))
    cmake_relocated = []
    for directory in (native / 'lib/x86_64-linux-gnu/cmake', native / 'lib/cmake', native / 'share/cmake'):
        if directory.exists():
            for path in directory.rglob('*.cmake'):
                original = path.read_text()
                updated = relocate(original)
                if updated != original:
                    path.write_text(updated)
                    cmake_relocated.append(str(path.relative_to(prefix)))
    evidence = {'recorded_at': datetime.now(timezone.utc).isoformat(),
                'scope': 'native development binary prerequisites; not a source build or release certification',
                'prefix': str(native), 'packages': lock['packages'],
                'package_index': lock['index_evidence'], 'relocated_pkgconfig_files': relocated,
                'additional_package_indexes': lock.get('additional_index_evidence', []),
                'relocated_cmake_files': cmake_relocated,
                'all_package_hashes_verified': True, 'license_audit_complete': False}
    (prefix / '.dugres-prerequisites.json').write_text(json.dumps(evidence, indent=2) + '\n')
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(evidence, indent=2) + '\n')
    if args.env_file:
        args.env_file.parent.mkdir(parents=True, exist_ok=True)
        args.env_file.write_text('export DUGRES_ARROW_NATIVE_PREFIX=' + shlex.quote(str(native)) + '\n'
            'export PATH="$DUGRES_ARROW_NATIVE_PREFIX/bin:$PATH"\n'
            'export LD_LIBRARY_PATH="$DUGRES_ARROW_NATIVE_PREFIX/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\n'
            'export LIBRARY_PATH="$DUGRES_ARROW_NATIVE_PREFIX/lib/x86_64-linux-gnu${LIBRARY_PATH:+:$LIBRARY_PATH}"\n'
            'export PKG_CONFIG_PATH="$DUGRES_ARROW_NATIVE_PREFIX/lib/x86_64-linux-gnu/pkgconfig:$DUGRES_ARROW_NATIVE_PREFIX/share/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"\n'
            'export CMAKE_PREFIX_PATH="$DUGRES_ARROW_NATIVE_PREFIX${CMAKE_PREFIX_PATH:+;$CMAKE_PREFIX_PATH}"\n')
    print('Verified native Arrow prerequisite prefix: ' + str(native))


if __name__ == '__main__':
    main()

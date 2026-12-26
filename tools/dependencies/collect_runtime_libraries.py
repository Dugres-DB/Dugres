#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Inventory supplied ELF roots and retain their actual non-core dependencies."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def inspect_elf_linkage(binary):
    """Identify a real loadable ELF before deciding whether ldd is applicable."""
    with binary.open('rb') as stream:
        if stream.read(4) != b'\x7fELF':
            raise ValueError(f'Runtime root is not an ELF binary: {binary}')
    environment = os.environ.copy()
    environment.update(LC_ALL='C', LANG='C')
    result = subprocess.run(['readelf', '--wide', '--file-header', '--program-headers', '--', str(binary)],
                            text=True, capture_output=True, env=environment)
    if result.returncode:
        raise ValueError(f'Cannot inspect ELF program headers: {binary}')
    kind = re.search(r'^\s*Type:\s+(EXEC|DYN)\b', result.stdout, re.MULTILINE)
    segments = set(re.findall(r'^\s+(LOAD|INTERP|DYNAMIC)\s', result.stdout, re.MULTILINE))
    if not kind or 'LOAD' not in segments:
        raise ValueError(f'Runtime root is not a loadable executable or shared object: {binary}')
    if not segments.intersection({'INTERP', 'DYNAMIC'}):
        entry = re.search(r'^\s*Entry point address:\s*(0x[0-9a-fA-F]+)', result.stdout, re.MULTILINE)
        if not entry or int(entry.group(1), 16) == 0:
            raise ValueError(f'Static runtime executable has no entry point: {binary}')
        return 'static'
    return 'dynamic'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--notices', type=Path, required=True)
    parser.add_argument('--keep-prefix', type=Path, action='append', default=[])
    parser.add_argument('--source-root', action='append', default=[], help='Retain LICENSE/COPYING/NOTICE files under label=path')
    parser.add_argument('binaries', type=Path, nargs='+')
    args = parser.parse_args()
    # Supplied by the runtime Ubuntu libc6, libstdc++6, and libgcc-s1 packages.
    # In particular, never shadow the runtime dynamic loader with copied libc.
    core = {'libc.so.6', 'libm.so.6', 'libdl.so.2', 'libpthread.so.0', 'librt.so.1',
            'libresolv.so.2', 'libutil.so.1', 'libanl.so.1', 'libBrokenLocale.so.1',
            'libstdc++.so.6', 'libgcc_s.so.1'}
    prefixes = [path.resolve() for path in args.keep_prefix]
    records = {}
    inspected = []
    args.output.mkdir(parents=True, exist_ok=True)
    args.notices.mkdir(parents=True, exist_ok=True)
    for binary in args.binaries:
        try:
            linkage = inspect_elf_linkage(binary)
        except (OSError, ValueError) as error:
            raise SystemExit(str(error)) from error
        if linkage == 'static':
            inspected.append({'path': str(binary), 'sha256': digest(binary),
                              'linkage': 'static', 'provided_by': 'self-contained executable',
                              'elf_inspection': 'loadable ELF with no INTERP or DYNAMIC program header',
                              'dependencies': []})
            continue
        result = subprocess.run(['ldd', str(binary)], text=True, capture_output=True)
        if result.returncode or 'not found' in result.stdout or 'not found' in result.stderr:
            raise SystemExit(f'Cannot resolve actual runtime dependencies: {binary}')
        dependencies = []
        for line in result.stdout.splitlines():
            found = re.match(r'\s*(\S+) => (/\S+) \(', line)
            if not found:
                continue
            name, filename = found.groups()
            source = Path(filename).resolve()
            if name in core or name.startswith('ld-linux'):
                dependencies.append({'name': name, 'source': str(source),
                                     'provided_by': 'runtime OS packages'})
                continue
            if any(source.is_relative_to(prefix) for prefix in prefixes):
                dependencies.append({'name': name, 'source': str(source),
                                     'provided_by': 'retained installation prefix'})
                continue
            checksum = digest(source)
            destination = args.output / name
            if destination.exists() and digest(destination) != checksum:
                raise SystemExit(f'Runtime library filename collision: {name}')
            if not destination.exists():
                shutil.copy2(source, destination)
            owners = subprocess.run(['dpkg-query', '-S', str(source)], text=True, capture_output=True)
            if owners.returncode and str(source).startswith('/usr/lib/'):
                owners = subprocess.run(['dpkg-query', '-S', str(source)[4:]], text=True, capture_output=True)
            copied_notices = []
            for line in owners.stdout.splitlines():
                if ': ' not in line:
                    continue
                package = line.split(': ', 1)[0].split(':', 1)[0]
                notice = Path('/usr/share/doc') / package / 'copyright'
                if notice.is_file():
                    target = args.notices / (package + '.copyright')
                    shutil.copy2(notice, target)
                    copied_notices.append(str(target))
            if not copied_notices:
                raise SystemExit(f'Runtime library has no retained package copyright: {name}')
            records[name] = {'source': str(source), 'destination': str(destination), 'sha256': checksum,
                             'package_notices': copied_notices}
            dependencies.append({'name': name, 'source': str(source),
                                 'provided_by': 'collected library', 'sha256': checksum})
        inspected.append({'path': str(binary), 'sha256': digest(binary), 'linkage': 'dynamic',
                          'dependencies': dependencies})
    source_notices = []
    for argument in args.source_root:
        label, separator, filename = argument.partition('=')
        if not separator or not re.fullmatch(r'[a-zA-Z0-9_-]+', label):
            raise SystemExit('Source notice root must be label=path')
        root = Path(filename).resolve(strict=True)
        for directory, names, files in os.walk(root, followlinks=False):
            names[:] = [name for name in names if name != '.git']
            for name in files:
                if not re.match(r'^(?:license|licence|copying|copyright|notice)(?:[._-]|$)', name, re.IGNORECASE):
                    continue
                source = Path(directory) / name
                if not source.resolve().is_relative_to(root):
                    raise SystemExit('Source notice symlink leaves its verified source root')
                target = args.notices / 'sources' / label / source.relative_to(root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                source_notices.append({'path': str(target), 'sha256': digest(target)})
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps({'inspected_binaries': inspected,
                                     'libraries': list(records.values()),
                                     'source_notices': source_notices,
                                     'license_audit_complete': False,
                                     'notes': 'Dependencies are resolved from the supplied ELF roots in the current build environment. This inventory is not a license approval or cross-image ABI guarantee.'}, indent=2) + '\n')


if __name__ == '__main__':
    main()

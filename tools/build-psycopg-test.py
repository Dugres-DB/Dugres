#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prepare exact test-only Psycopg wheels outside the product runtime.

Acquisition happens in the image build or an explicit preparation command.
The regression fixture calls the same verifier without network access.
"""
import argparse
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import urllib.parse
import urllib.request
import zipfile


FORMAT = 'DUGRES test-only Psycopg inputs'
MANIFEST = 'prepared-inputs.json'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_lock(path):
    lock = json.loads(Path(path).read_text())
    packages = lock.get('packages', [])
    if lock.get('format') != FORMAT or not packages or len(packages) > 8:
        raise RuntimeError('Invalid test-only Psycopg input lock')
    names, files = set(), set()
    total = 0
    for package in packages:
        name, filename = package.get('name'), package.get('filename')
        url = urllib.parse.urlsplit(package.get('url', ''))
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name) or name in names or \
                not isinstance(package.get('version'), str) or not package['version'] or \
                not isinstance(filename, str) or PurePosixPath(filename).name != filename or \
                not filename.endswith('-py3-none-any.whl') or filename in files or \
                url.scheme != 'https' or url.hostname != 'files.pythonhosted.org' or \
                url.username is not None or url.password is not None or url.port is not None or \
                url.fragment or url.query or not url.path.endswith('/' + filename) or \
                not re.fullmatch(r'[0-9a-f]{64}', package.get('sha256', '')) or \
                type(package.get('bytes')) is not int or not 0 < package['bytes'] <= 1048576:
            raise RuntimeError('Invalid exact test-only wheel specification')
        names.add(name)
        files.add(filename)
        total += package['bytes']
    if total > 2097152:
        raise RuntimeError('The small test-only wheel acquisition exceeds its total byte bound')
    return lock


def wheel_files(path, package):
    result = {}
    metadata = []
    with zipfile.ZipFile(path) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 16777216:
            raise RuntimeError('Expanded test wheel exceeds its bounded input size')
        for entry in archive.infolist():
            name = PurePosixPath(entry.filename)
            if name.is_absolute() or '..' in name.parts or '\\' in entry.filename or \
                    stat.S_ISLNK(entry.external_attr >> 16) or entry.filename in result:
                raise RuntimeError('Unsafe or duplicate path in test wheel')
            if entry.is_dir():
                continue
            if not name.parts or name.parts[0].endswith('.data'):
                raise RuntimeError('Test wheel requires unsupported installation relocation')
            contents = archive.read(entry)
            result[entry.filename] = contents
            if entry.filename.endswith('.dist-info/METADATA'):
                metadata.append(BytesParser().parsebytes(contents))
    normalized = lambda text: re.sub(r'[-_.]+', '-', text).lower()
    if len(metadata) != 1 or normalized(metadata[0].get('Name', '')) != normalized(package['name']) or \
            metadata[0].get('Version') != package['version']:
        raise RuntimeError('Wheel package metadata differs from the exact lock')
    return result


def prepare_inputs(destination, lock_path, *, acquire=False):
    destination, lock_path = Path(destination).absolute(), Path(lock_path).absolute()
    lock = load_lock(lock_path)
    if acquire:
        destination.mkdir(parents=True, exist_ok=True)
        (destination / 'site-packages').mkdir(exist_ok=True)
    site = destination / 'site-packages'
    if not destination.is_dir() or destination.is_symlink() or not site.is_dir() or site.is_symlink():
        raise RuntimeError('Missing private test inputs; run tools/build-psycopg-test.py first')
    files = {}
    extracted = set()
    for package in lock['packages']:
        wheel = destination / package['filename']
        if not wheel.exists() and acquire:
            with urllib.request.urlopen(package['url'], timeout=30) as response:
                if response.geturl() != package['url']:
                    raise RuntimeError('Test wheel acquisition redirected from the locked URL')
                contents = response.read(package['bytes'] + 1)
            if len(contents) != package['bytes'] or hashlib.sha256(contents).hexdigest() != package['sha256']:
                raise RuntimeError('Published test wheel differs from its exact checksum/byte lock')
            wheel.write_bytes(contents)
        if not wheel.is_file() or wheel.is_symlink() or wheel.stat().st_size != package['bytes'] or sha256(wheel) != package['sha256']:
            raise RuntimeError('Missing or changed exact test wheel: ' + package['name'])
        files[wheel.name] = {'sha256': package['sha256'], 'bytes': package['bytes'], 'role': 'locked_wheel'}
        for name, contents in wheel_files(wheel, package).items():
            path = site.joinpath(*PurePosixPath(name).parts)
            if name in extracted:
                raise RuntimeError('Overlapping files between locked test wheels')
            extracted.add(name)
            if not path.exists() and acquire:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
            if not path.is_file() or path.is_symlink() or path.read_bytes() != contents:
                raise RuntimeError('Installed test input differs from its locked wheel: ' + name)
            files['site-packages/' + name] = {'sha256': hashlib.sha256(contents).hexdigest(),
                'bytes': len(contents), 'role': 'verified_wheel_member'}
    present = {str(path.relative_to(site)) for path in site.rglob('*') if path.is_file()}
    if present != extracted or any(path.is_symlink() for path in site.rglob('*')):
        raise RuntimeError('Unlisted or unsafe installed files in the isolated test client')
    manifest = {'status': 'passed', 'format': FORMAT,
        'scope': 'Prepared checksum-locked test-only pure-Python wheels; no client runtime, source-build or product packaging acceptance',
        'client_source_built': False, 'runtime_packaged': False, 'runtime_verified': False,
        'lock_sha256': sha256(lock_path), 'preparation_tool_sha256': sha256(__file__),
        'packages': lock['packages'], 'files': files}
    manifest_path = destination / MANIFEST
    if acquire:
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')
    elif not manifest_path.is_file() or manifest_path.is_symlink() or json.loads(manifest_path.read_text()) != manifest:
        raise RuntimeError('Missing or stale test-input preparation manifest')
    return manifest


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--destination', type=Path, required=True)
    parser.add_argument('--lock', type=Path, default=project / 'test/clients/psycopg-wheels.lock.json')
    parser.add_argument('--reports', type=Path)
    parser.add_argument('--check', action='store_true', help='Verify prepared inputs offline without acquisition or mutation')
    args = parser.parse_args()
    manifest = prepare_inputs(args.destination, args.lock, acquire=not args.check)
    if args.reports:
        args.reports.mkdir(parents=True, exist_ok=True)
        (args.reports / 'psycopg-test-inputs.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')
    print(json.dumps({'status': 'passed', 'packages': len(manifest['packages']),
        'input_files': len(manifest['files']), 'manifest_sha256': sha256(args.destination / MANIFEST),
        'offline_verification': args.check, 'runtime_packaged': False}, sort_keys=True))


if __name__ == '__main__':
    main()

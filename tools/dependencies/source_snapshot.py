#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verified source snapshots derived from previously acquired real Git trees.

Snapshots contain all source bytes and their Git blob/mode manifest, without
Git's duplicate object database. They are source artifacts, never Git checkouts.
"""
import argparse
import configparser
import copy
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import tarfile
from datetime import datetime, timezone

MANIFEST_NAME = '.dugres-source-manifest.json'


def file_sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def safe_path(name):
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(part in ('', '.', '..') for part in name.split('/')):
        raise ValueError('unsafe source archive path')
    return path


def git_mode(member):
    if member.issym():
        return '120000'
    if member.isfile():
        return '100755' if member.mode & 0o111 else '100644'
    raise ValueError('source payload must be a regular file or symlink')


class HashingReader:
    def __init__(self, stream, size, capture=False):
        self.stream = stream
        self.blob = hashlib.sha1(f'blob {size}\0'.encode())
        self.sha256 = hashlib.sha256()
        self.captured = [] if capture else None
        self.size = 0

    def read(self, size=-1):
        block = self.stream.read(size)
        self.blob.update(block)
        self.sha256.update(block)
        self.size += len(block)
        if self.captured is not None:
            self.captured.append(block)
        return block


def payload_record(member, stream=None):
    record = {'path': str(safe_path(member.name)), 'git_mode': git_mode(member),
              'archive_mode': member.mode, 'type': 'symlink' if member.issym() else 'file'}
    if member.issym():
        body = member.linkname.encode('utf-8', 'surrogateescape')
        record.update(size=len(body), blob_sha1=hashlib.sha1(f'blob {len(body)}\0'.encode() + body).hexdigest(),
                      sha256=hashlib.sha256(body).hexdigest(), target=member.linkname)
        return record, None
    reader = HashingReader(stream, member.size, capture=member.name.endswith('/.gitmodules'))
    record['size'] = member.size
    return record, reader


def read_submodule_urls(body):
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(body.decode('utf-8', 'surrogateescape'))
    result = {}
    for section in parser.sections():
        if section.startswith('submodule ') and parser.has_option(section, 'path') and parser.has_option(section, 'url'):
            result[parser.get(section, 'path')] = parser.get(section, 'url')
    return result


def source_record(prior, original_sha, repositories, files, missing):
    submodules = []
    for prefix, repository in repositories.items():
        for item in repository['index_entries']:
            if item['mode'] != '160000':
                continue
            path = '/'.join(part for part in (prefix, item['path']) if part)
            child = repositories.get(path)
            submodules.append({'path': path, 'expected_commit': item['blob_sha1'],
                               'actual_head': child.get('head') if child else None,
                               'initialized': child is not None,
                               'matches_pin': bool(child and child.get('index_sha256') and child.get('head') == item['blob_sha1']),
                               'url': repository.get('submodule_urls', {}).get(item['path'])})
    manifest = {'format_version': 1, 'artifact_type': 'verified-source-snapshot',
                'name': prior['name'], 'url': prior['url'],
                'locked_commit': prior['locked_commit'],
                'acquired_git_head': prior.get('acquired_git_head', prior.get('actual_head')),
                'source_git_archive_sha256': original_sha,
                'verified_checkout_before_archiving': bool(prior.get('verified_checkout_before_archiving')),
                'is_git_checkout': False, 'full_repository_checkout': not prior.get('sparse_checkout', False),
                'component_scope': prior.get('component_scope'),
                'created_at': datetime.now(timezone.utc).isoformat(),
                'repositories': [{k: v for k, v in repository.items() if k != 'index_entries'}
                                 for repository in repositories.values()],
                'gitlinks': submodules, 'files': sorted(files, key=lambda item: item['path']),
                'missing_index_files': missing,
                'notes': 'Source files are verified against an actual acquired Git index. Text checkout line endings may be restored to exact indexed bytes when the blob hash proves equivalence. Git object databases are omitted; this artifact is not a Git checkout.'}
    manifest['source_files_complete'] = not missing
    manifest['submodules_completed'] = all(item['matches_pin'] for item in submodules)
    manifest['completed'] = manifest['source_files_complete'] and manifest['submodules_completed']
    return manifest


def convert_git_archive(original, prior, output):
    from git_snapshot_metadata import collect_git_metadata
    original, output = Path(original), Path(output)
    original_sha = file_sha256(original)
    if original_sha != prior['archive_sha256']:
        raise ValueError('original Git source archive checksum mismatch')
    if prior.get('actual_head', prior.get('acquired_git_head')) != prior['locked_commit']:
        raise ValueError('original acquired Git HEAD does not match immutable pin')
    repositories = collect_git_metadata(original, prior['name'])
    if repositories.get('', {}).get('origin') != prior['url']:
        raise ValueError('archived Git origin does not match locked upstream URL')
    if repositories.get('', {}).get('head') != prior['locked_commit']:
        raise ValueError('archived Git HEAD does not match immutable pin')
    if not repositories.get('', {}).get('index_sha256'):
        raise ValueError('original source archive has no populated root Git index')
    expected = {}
    for prefix, repository in repositories.items():
        repository['path'] = prefix
        for item in repository['index_entries']:
            if item['mode'] != '160000':
                path = '/'.join(part for part in (prior['name'], prefix, item['path']) if part)
                expected[path] = item
    files, seen = [], set()
    with tarfile.open(str(original), 'r|gz') as source, tarfile.open(str(output), 'w|gz', compresslevel=3) as archive:
        for member in source:
            path = safe_path(member.name)
            if path.parts[0] != prior['name']:
                raise ValueError('source archive has an unexpected component root')
            if '.git' in path.parts:
                continue
            if member.name in seen:
                raise ValueError('duplicate source archive path')
            seen.add(member.name)
            if member.isdir():
                archive.addfile(copy.copy(member))
                continue
            if member.islnk() or not (member.isfile() or member.issym()):
                raise ValueError('unsupported source archive payload type')
            item = expected.get(member.name)
            stream = source.extractfile(member) if member.isfile() else None
            canonicalized = False
            # Git checkout attributes can deliberately produce CRLF while the
            # committed blob is LF. Store the exact indexed bytes, only when
            # their hash proves this reversible text transformation.
            if item and member.isfile() and member.size <= 4 * 1024 * 1024:
                body = stream.read()
                if len(body) != member.size:
                    raise ValueError('truncated source file')
                actual_blob = hashlib.sha1(f'blob {len(body)}\0'.encode() + body).hexdigest()
                if actual_blob != item['blob_sha1'] and b'\r\n' in body and b'\0' not in body:
                    candidate = body.replace(b'\r\n', b'\n')
                    candidate_blob = hashlib.sha1(f'blob {len(candidate)}\0'.encode() + candidate).hexdigest()
                    if candidate_blob == item['blob_sha1']:
                        body = candidate
                        member = copy.copy(member)
                        member.size = len(body)
                        canonicalized = True
                stream = io.BytesIO(body)
            record, reader = payload_record(member, stream)
            if canonicalized:
                record['checkout_transform'] = 'indexed-LF-from-CRLF-checkout'
            archive.addfile(copy.copy(member), reader)
            if reader is not None:
                if reader.size != member.size:
                    raise ValueError('truncated source file')
                record.update(blob_sha1=reader.blob.hexdigest(), sha256=reader.sha256.hexdigest())
                if reader.captured is not None:
                    relative = str(path.parent.relative_to(prior['name']))
                    prefix = '' if relative == '.' else relative
                    if prefix in repositories:
                        repositories[prefix]['submodule_urls'] = read_submodule_urls(b''.join(reader.captured))
            item = expected.get(record['path'])
            record['tracked_in_acquired_index'] = item is not None
            if item:
                record['index_blob_sha1'] = item['blob_sha1']
                if record['git_mode'] != item['mode'] or record['blob_sha1'] != item['blob_sha1']:
                    raise ValueError('source bytes or mode differ from the acquired Git index: ' + record['path'])
            files.append(record)
        present = {item['path'] for item in files}
        missing = []
        scope = prior.get('component_scope') if prior.get('sparse_checkout') else None
        for path in expected.keys() - present:
            relative = PurePosixPath(path).relative_to(prior['name'])
            if scope and len(relative.parts) > 1 and relative.parts[0] not in scope:
                continue
            # A partially acquired optional submodule may contain an incomplete index.
            # Retain the omission explicitly instead of claiming all source files exist.
            missing.append(path)
        manifest = source_record(prior, original_sha, repositories, files, sorted(missing))
        body = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
        info = tarfile.TarInfo(prior['name'] + '/' + MANIFEST_NAME)
        info.size, info.mode = len(body), 0o644
        archive.addfile(info, io.BytesIO(body))
    verified = verify_snapshot(output)
    verified['archive_sha256'] = file_sha256(output)
    verified['archive_path'] = str(output)
    summary = {key: value for key, value in verified.items() if key not in ('files', 'repositories')}
    summary['file_count'] = len(verified['files'])
    output.with_name(output.name + '.json').write_text(json.dumps(summary, indent=2) + '\n')
    return verified


def verify_snapshot(path, expected_sha=None):
    path = Path(path)
    if expected_sha and file_sha256(path) != expected_sha:
        raise ValueError('snapshot archive checksum mismatch')
    records, manifest, seen = {}, None, set()
    with tarfile.open(str(path), 'r|gz') as archive:
        for member in archive:
            logical = safe_path(member.name)
            if '.git' in logical.parts:
                raise ValueError('snapshot must not contain Git metadata')
            if member.name in seen:
                raise ValueError('duplicate snapshot archive path')
            seen.add(member.name)
            if member.isdir():
                continue
            if logical.name == MANIFEST_NAME:
                if manifest is not None:
                    raise ValueError('duplicate source manifest')
                if member.size > 256 * 1024 * 1024:
                    raise ValueError('source manifest exceeds limit')
                manifest = json.load(archive.extractfile(member))
                continue
            if member.islnk() or not (member.isfile() or member.issym()):
                raise ValueError('unsupported snapshot payload')
            record, reader = payload_record(member, archive.extractfile(member) if member.isfile() else None)
            if reader:
                while reader.read(1024 * 1024):
                    pass
                if reader.size != member.size:
                    raise ValueError('truncated snapshot file')
                record.update(blob_sha1=reader.blob.hexdigest(), sha256=reader.sha256.hexdigest())
            records[record['path']] = record
    if not manifest or manifest.get('artifact_type') != 'verified-source-snapshot' or manifest.get('is_git_checkout') is not False:
        raise ValueError('missing or invalid source snapshot manifest')
    root_name = manifest.get('name', '')
    if not re.fullmatch(r'[a-z0-9-]+', root_name) or not re.fullmatch(r'[0-9a-f]{40}', manifest.get('locked_commit', '')):
        raise ValueError('invalid source snapshot component or commit')
    if any(safe_path(name).parts[0] != root_name for name in seen):
        raise ValueError('snapshot payload is outside its component root')
    if root_name + '/' + MANIFEST_NAME not in seen:
        raise ValueError('snapshot manifest is outside its component root')
    if manifest.get('acquired_git_head') != manifest.get('locked_commit'):
        raise ValueError('source snapshot is not bound to the acquired Git commit')
    wanted = {item['path']: item for item in manifest['files']}
    if len(wanted) != len(manifest['files']) or wanted.keys() != records.keys():
        raise ValueError('snapshot source file inventory mismatch')
    for name, record in records.items():
        for key in ('type', 'git_mode', 'archive_mode', 'size', 'blob_sha1', 'sha256'):
            if wanted[name].get(key) != record.get(key):
                raise ValueError('snapshot source file manifest mismatch: ' + name)
        if wanted[name].get('index_blob_sha1') and wanted[name]['index_blob_sha1'] != record['blob_sha1']:
            raise ValueError('snapshot source file does not match acquired Git index')
    return manifest


def restore_snapshot(archive_path, destination, expected_sha=None):
    manifest = verify_snapshot(archive_path, expected_sha)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    root = destination / manifest['name']
    if root.is_symlink() or (root.exists() and (not root.is_dir() or any(root.iterdir()))):
        raise ValueError('snapshot restoration requires an absent or empty component directory')
    with tarfile.open(archive_path, 'r:gz') as archive:
        archive.extractall(destination, filter='data')
    root = destination / manifest['name']
    verify_restored_snapshot(root, manifest)
    return manifest


def verify_restored_snapshot(root, manifest=None):
    root = Path(root)
    if (root / '.git').exists():
        raise ValueError('snapshot restoration must not masquerade as a Git checkout')
    if manifest is None:
        manifest = json.loads((root / MANIFEST_NAME).read_text())
    if manifest.get('artifact_type') != 'verified-source-snapshot' or manifest.get('is_git_checkout') is not False:
        raise ValueError('invalid restored source snapshot manifest')
    if root.name != manifest.get('name') or any(root.rglob('.git')):
        raise ValueError('restored source snapshot root or Git-metadata inventory mismatch')
    for item in manifest['files']:
        relative = safe_path(item['path']).relative_to(manifest['name'])
        path = root / str(relative)
        if item['type'] == 'symlink':
            import os
            if not path.is_symlink() or os.readlink(path) != item['target']:
                raise ValueError('restored source symlink mismatch')
        else:
            if not path.is_file() or path.is_symlink() or file_sha256(path) != item['sha256']:
                raise ValueError('restored source file mismatch: ' + str(relative))
            if ('100755' if path.stat().st_mode & 0o111 else '100644') != item['git_mode']:
                raise ValueError('restored source mode mismatch')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--prior', type=Path)
    parser.add_argument('--output', type=Path)
    options = parser.parse_args()
    if options.output:
        value = convert_git_archive(options.archive, json.loads(options.prior.read_text()), options.output)
    else:
        value = verify_snapshot(options.archive)
    print(json.dumps({'name': value['name'], 'files': len(value['files']), 'completed': value['completed'],
                      'submodules': len(value['gitlinks'])}))

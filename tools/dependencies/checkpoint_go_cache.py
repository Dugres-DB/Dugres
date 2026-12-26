#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Preserve Go action metadata and the largest immutable compiled outputs."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import time


ENTRY = re.compile(r'^[0-9a-f]{2}/[0-9a-f]{64}-[ad]$')
RESERVE = 256 * 1024 * 1024


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


class ReservedOutput:
    def __init__(self, stream, directory):
        self.stream, self.directory = stream, directory

    def write(self, data):
        if shutil.disk_usage(self.directory).free - len(data) < RESERVE:
            raise RuntimeError('Preserving the 256 MiB durable filesystem reserve')
        return self.stream.write(data)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def capture(cache, output, limit):
    cache = cache.resolve()
    entries = [(p, p.stat()) for p in cache.glob('*/*')
               if ENTRY.fullmatch(p.relative_to(cache).as_posix()) and p.is_file() and not p.is_symlink()]
    selected = [(p, s) for p, s in entries if p.name.endswith('-a')]
    remaining = limit
    for path, metadata in sorted(entries, key=lambda pair: pair[1].st_size, reverse=True):
        if path.name.endswith('-d') and metadata.st_size <= remaining:
            selected.append((path, metadata))
            remaining -= metadata.st_size
    if not any(p.name.endswith('-d') for p, _ in selected):
        raise RuntimeError('No completed Go compiler cache outputs are available')
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + '.partial')
    records = []
    try:
        with partial.open('wb') as stream:
            with tarfile.open(fileobj=ReservedOutput(stream, output.parent), mode='w:gz', compresslevel=1) as archive:
                for path, before in selected:
                    relative = path.relative_to(cache).as_posix()
                    checksum = digest(path)
                    info = archive.gettarinfo(str(path), arcname=relative)
                    with path.open('rb') as source:
                        archive.addfile(info, source)
                    after = path.stat()
                    if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                        raise RuntimeError('Go cache entry changed during capture; retaining the previous checkpoint')
                    records.append({'path': relative, 'bytes': before.st_size, 'sha256': checksum})
                body = json.dumps({'entries': records}, separators=(',', ':')).encode()
                info = tarfile.TarInfo('checkpoint.json')
                info.size = len(body)
                info.mode = 0o600
                archive.addfile(info, io.BytesIO(body))
            stream.flush()
            os.fsync(stream.fileno())
        checksum = digest(partial)
        partial.replace(output)
        proof = {'archive': str(output), 'sha256': checksum, 'bytes': output.stat().st_size,
                 'cache': str(cache), 'entries': len(records),
                 'compiled_bytes': limit - remaining,
                 'scope': 'All captured action metadata and selected largest compiled outputs; missing outputs are recompiled',
                 'created_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
        sidecar = output.with_suffix(output.suffix + '.json')
        temporary = sidecar.with_name(sidecar.name + '.partial')
        with temporary.open('w') as stream:
            stream.write(json.dumps(proof, indent=2) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(sidecar)
        directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return proof
    finally:
        partial.unlink(missing_ok=True)


def restore(cache, output):
    proof = json.loads(output.with_suffix(output.suffix + '.json').read_text())
    if digest(output) != proof['sha256']:
        raise RuntimeError('Go cache checkpoint archive checksum mismatch')
    cache.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output) as archive:
        inventory = json.load(archive.extractfile('checkpoint.json'))['entries']
        expected = {entry['path']: entry for entry in inventory}
        if len(expected) != len(inventory):
            raise RuntimeError('Duplicate Go cache checkpoint entry')
        members = {member.name: member for member in archive.getmembers()}
        if set(members) != set(expected) | {'checkpoint.json'}:
            raise RuntimeError('Go cache checkpoint inventory mismatch')
        # Validate every stored byte before publishing any restored cache file.
        for name, entry in expected.items():
            member = members[name]
            if not ENTRY.fullmatch(name) or not member.isfile() or member.size != entry['bytes']:
                raise RuntimeError('Invalid Go cache checkpoint entry')
            with archive.extractfile(member) as source:
                if hashlib.file_digest(source, 'sha256').hexdigest() != entry['sha256']:
                    raise RuntimeError('Go cache checkpoint output checksum mismatch')
        for name in expected:
            destination = cache / name
            destination.parent.mkdir(exist_ok=True)
            if destination.parent.is_symlink() or destination.is_symlink():
                raise RuntimeError('Go cache restoration refuses symbolic links')
            if shutil.disk_usage(cache).free - expected[name]['bytes'] < RESERVE:
                raise RuntimeError('Preserving the 256 MiB restoration filesystem reserve')
            temporary = None
            try:
                with archive.extractfile(members[name]) as source, tempfile.NamedTemporaryFile(
                        dir=destination.parent, prefix='.go-cache-restore-', delete=False) as target:
                    temporary = Path(target.name)
                    shutil.copyfileobj(source, target)
                temporary.replace(destination)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('capture', 'restore'))
    parser.add_argument('--cache', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--compiled-limit', type=int, default=384 * 1024 * 1024)
    parser.add_argument('--watch-pid', type=int)
    parser.add_argument('--interval', type=int, default=120)
    args = parser.parse_args()
    if args.compiled_limit <= 0 or args.interval < 10:
        parser.error('The compiled limit must be positive and the watch interval at least ten seconds')
    if args.command == 'restore':
        print(json.dumps(restore(args.cache, args.output), indent=2))
        return
    while True:
        try:
            print(json.dumps(capture(args.cache, args.output, args.compiled_limit)), flush=True)
        except (OSError, RuntimeError) as error:
            if args.watch_pid is None:
                raise
            print('Go checkpoint deferred: ' + str(error), flush=True)
        if args.watch_pid is None:
            return
        for _ in range(max(1, args.interval // 10)):
            try:
                os.kill(args.watch_pid, 0)
            except ProcessLookupError:
                return
            time.sleep(10)


if __name__ == '__main__':
    main()

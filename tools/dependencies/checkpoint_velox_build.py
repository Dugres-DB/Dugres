#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Checkpoint completed Ninja outputs and sources without stopping compilation."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--work-dir', type=Path, default=Path('/dev/shm/dugres-velox-build'))
parser.add_argument('--output', type=Path, default=Path('/workspace/scratch/velox-build-checkpoint.tar.gz'))
parser.add_argument('--watch-pid', type=int, help='Repeat while this build process exists')
parser.add_argument('--interval', type=int, default=300, help='Seconds between durable snapshots')
args = parser.parse_args()


def signature(metadata):
    return metadata.st_ino, metadata.st_size, metadata.st_mtime_ns


def stable_read(path, optional=False):
    """Capture a journal without racing an append or atomic replacement."""
    for _ in range(5):
        try:
            with path.open('rb') as source:
                before = os.fstat(source.fileno())
                data = source.read()
                after = os.fstat(source.fileno())
            published = path.stat()
            if signature(before) == signature(after) == signature(published) and len(data) == before.st_size:
                return data, before
        except FileNotFoundError:
            if optional and not path.exists():
                return None, None
        time.sleep(0.02)
    raise RuntimeError(f'Build journal changed during capture: {path.name}')


def file_digest(path):
    result = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def exact_mtime(info, nanoseconds):
    """Preserve Ninja's nanosecond output times for GNU tar restoration."""
    seconds, fraction = divmod(abs(nanoseconds), 1_000_000_000)
    sign = '-' if nanoseconds < 0 else ''
    info.pax_headers['mtime'] = f'{sign}{seconds}.{fraction:09d}'
    return info


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class ReservedOutput:
    """Check the durable reserve on compressed writes, including large files."""
    def __init__(self, stream, directory, reserve):
        self.stream, self.directory, self.reserve = stream, directory, reserve

    def write(self, data):
        if shutil.disk_usage(self.directory).free - len(data) < self.reserve:
            raise RuntimeError('Preserving 256MiB durable filesystem reserve')
        return self.stream.write(data)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def checkpoint():
    work = args.work_dir.resolve()
    if not (work / 'build/build.ninja').is_file():
        raise RuntimeError(f'No configured Ninja build at {work}')
    log_path = work / 'build/.ninja_log'
    log, log_metadata = stable_read(log_path, optional=True)
    log = log or b''
    # Capture log first and dependency database second. A stable immutable copy
    # preserves Ninja's ingested header dependencies after it removes .d files.
    deps, deps_metadata = stable_read(work / 'build/.ninja_deps', optional=True)
    journals = {'build/.ninja_log': (log, log_metadata),
                'build/.ninja_deps': (deps, deps_metadata)}
    completed = {}
    for line in log.decode(errors='replace').splitlines():
        fields = line.split('\t')
        if len(fields) == 5 and not line.startswith('#'):
            completed[fields[3]] = int(fields[2])
    # Executables have no suffix and versioned shared objects may end in .1.
    # Consult the generated link edges so an in-progress link is never saved
    # as though it were a completed reusable build output.
    linked_outputs = set()
    for line in (work / 'build/build.ninja').read_text().splitlines():
        match = re.match(r'^build (.+?): (?:C|CXX)_(?:EXECUTABLE|STATIC_LIBRARY|SHARED_LIBRARY|MODULE_LIBRARY)_LINKER', line)
        if match:
            linked_outputs.update(match.group(1).split())
    partial = args.output.with_name(args.output.name + '.partial')
    reserve = 256 * 1024 * 1024
    if shutil.disk_usage(args.output.parent).free < reserve + 32 * 1024 * 1024:
        raise RuntimeError('Insufficient durable free space to start a checkpoint')
    count = 0
    try:
        with partial.open('wb') as checkpoint_output:
            with tarfile.open(fileobj=ReservedOutput(checkpoint_output, args.output.parent, reserve), mode='w:gz', compresslevel=1) as archive:
                for directory, dirs, files in os.walk(work):
                    base = Path(directory)
                    dirs[:] = sorted(d for d in dirs if d not in {'tmp', 'flex-check'})
                    for name in sorted(files):
                        path = base / name
                        relative = path.relative_to(work)
                        if relative.as_posix() in journals:
                            data, metadata = journals[relative.as_posix()]
                            if data is None:
                                continue
                            info = tarfile.TarInfo(relative.as_posix())
                            info.size = len(data)
                            info.mode = 0o600
                            info.mtime = metadata.st_mtime if metadata else int(time.time())
                            if metadata:
                                exact_mtime(info, metadata.st_mtime_ns)
                            archive.addfile(info, io.BytesIO(data))
                            continue
                        artifact = False
                        before = None
                        if relative.parts[0] == 'build':
                            output = relative.relative_to('build').as_posix()
                            artifact = path.suffix in {'.o', '.a', '.so'} or output in linked_outputs
                            if artifact:
                                before = path.stat()
                                if output not in completed or before.st_mtime_ns != completed[output]:
                                    continue
                        if shutil.disk_usage(args.output.parent).free < reserve:
                            raise RuntimeError('Preserving 256MiB durable filesystem reserve; checkpoint left partial')
                        metadata = path.lstat()
                        archive.add(path, arcname=relative.as_posix(), recursive=False,
                                    filter=lambda info: exact_mtime(info, metadata.st_mtime_ns))
                        if artifact:
                            after = path.stat()
                            if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                                raise RuntimeError('Build output changed during checkpoint; retaining the previous complete checkpoint')
                        count += 1
            checkpoint_output.flush()
            os.fsync(checkpoint_output.fileno())
        digest = file_digest(partial)
        partial.replace(args.output)
        sync_directory(args.output.parent)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    evidence = {'archive': str(args.output), 'sha256': digest,
                'bytes': args.output.stat().st_size, 'files': count,
                'completed_ninja_outputs': len(completed),
                'restore_directory': str(work), 'created_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'restore_command': ['tar', '-xzf', str(args.output), '-C', str(work)],
                'notes': 'Only completed object/link outputs whose mtimes match the captured Ninja log are retained. Build journals are captured as stable byte copies. Native package prefix and Arrow checkout are restored independently.'}
    sidecar = args.output.with_suffix(args.output.suffix + '.json')
    temporary = sidecar.with_name(sidecar.name + '.partial')
    try:
        with temporary.open('w') as output:
            output.write(json.dumps(evidence, indent=2) + '\n')
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(sidecar)
        sync_directory(sidecar.parent)
    finally:
        temporary.unlink(missing_ok=True)
    print(json.dumps(evidence, indent=2), flush=True)

while True:
    try:
        previous = args.output.stat().st_size if args.output.exists() else 32 * 1024 * 1024
        needed = 256 * 1024 * 1024 + max(32 * 1024 * 1024, previous * 11 // 10)
        if not args.watch_pid or shutil.disk_usage(args.output.parent).free >= needed:
            checkpoint()
        else:
            print(f'Waiting for {needed // (1024 * 1024)} MiB durable free space', flush=True)
    except Exception as error:
        if not args.watch_pid:
            raise
        partial = args.output.with_name(args.output.name + '.partial')
        partial.unlink(missing_ok=True)
        print(f'Checkpoint deferred: {error}', flush=True)
    if not args.watch_pid:
        break
    for _ in range(max(1, args.interval // 10)):
        try:
            os.kill(args.watch_pid, 0)
        except ProcessLookupError:
            raise SystemExit(0)
        time.sleep(10)

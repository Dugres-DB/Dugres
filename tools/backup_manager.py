#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Configure encrypted pgBackRest archiving and serialize scheduled backups."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time


STOP = False


def request_stop(_signal, _frame):
    global STOP
    STOP = True


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def path_value(value, name):
    value = str(value)
    path = Path(value)
    # pgBackRest INI, PostgreSQL settings and a shell archive command share these
    # paths. Deliberately reject ambiguous quoting rather than reinterpret it.
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+', value) or '..' in path.parts or str(path) != value:
        raise ValueError(name + ' must be a normalized absolute path using letters, digits, /, _, . or -')
    return path


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise ValueError('backup directories must be owned by the database user with mode 0700')
    finally:
        os.close(descriptor)


def read_regular(path, *, private=False, limit=4096):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > limit or metadata.st_mode & 0o022:
            raise ValueError('backup secrets and configuration must be regular files without group or other write permission')
        if private and (metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o600):
            raise ValueError('backup runtime configuration must be owned by the database user with mode 0600')
        with os.fdopen(descriptor, 'r', encoding='utf-8') as stream:
            descriptor = -1
            value = stream.read(limit + 1)
        if len(value) > limit or '\0' in value:
            raise ValueError('backup secret or configuration is too large or contains NUL')
        return value
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def atomic_text(path, contents):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.backup-', delete=False) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            output.write(contents)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def child_environment(environment):
    result = dict(environment)
    for name in list(result):
        if name.startswith('PGBACKREST_') or name in ('PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS'):
            result.pop(name, None)
    return result


def interval(environment, name, default, minimum=60):
    value = environment.get(name, str(default))
    if not value.isascii() or not value.isdecimal() or not minimum <= int(value) <= 31536000:
        raise ValueError(name + ' must be an integer between ' + str(minimum) + ' and 31536000 seconds')
    return int(value)


class BackupManager:
    def __init__(self, data, socket_dir, port, admin, environment):
        self.environment = child_environment(environment)
        self.binary = path_value(environment.get('DUGRES_BACKUP_BIN', '/opt/dugres/bin/pgbackrest'), 'DUGRES_BACKUP_BIN')
        if self.binary.name != 'pgbackrest':
            raise ValueError('DUGRES_BACKUP_BIN must name the real pgbackrest executable')
        self.state = path_value(environment.get('DUGRES_BACKUP_STATE_DIR', str(socket_dir / 'backup-manager')), 'DUGRES_BACKUP_STATE_DIR')
        self.repository = path_value(environment.get('DUGRES_BACKUP_REPO_DIR', '/var/lib/dugres/backuprepo'), 'DUGRES_BACKUP_REPO_DIR')
        if self.repository == data or data in self.repository.parents or self.repository in data.parents:
            raise ValueError('the backup repository must be separate from PGDATA')
        if self.state == data or data in self.state.parents or self.repository == self.state or self.state in self.repository.parents or self.repository in self.state.parents:
            raise ValueError('backup runtime state must be separate from PGDATA and the repository')
        for path in (self.state, self.repository, self.state / 'lock', self.state / 'spool'):
            private_directory(path)
        secret_file = environment.get('DUGRES_BACKUP_PASSWORD_FILE', '')
        if not secret_file:
            raise ValueError('DUGRES_BACKUP_PASSWORD_FILE must identify a mounted repository password secret')
        secret = read_regular(path_value(secret_file, 'DUGRES_BACKUP_PASSWORD_FILE')).rstrip('\r\n')
        if len(secret) < 16 or any(c in secret for c in ('\r', '\n', '\0')):
            raise ValueError('the backup password must contain one line of at least 16 characters')
        # The fixed domain is part of the recovery contract. This is encoding
        # for an INI-safe strong secret, not a password-hardening KDF.
        cipher = hashlib.sha256(b'DUGRES pgBackRest repository key\0' + secret.encode('utf-8')).hexdigest()
        self.config = self.state / 'pgbackrest.conf'
        atomic_text(self.config, f'''[global]
repo1-path={self.repository}
repo1-retention-full=2
repo1-cipher-type=aes-256-cbc
repo1-cipher-pass={cipher}
log-level-console=warn
log-level-file=off
lock-path={self.state}/lock
spool-path={self.state}/spool
archive-timeout=60
process-max=1
compress-type=zst

[dugres]
pg1-path={data}
pg1-socket-path={socket_dir}
pg1-port={port}
pg1-user={admin}
''')
        self.backup_interval = interval(environment, 'DUGRES_BACKUP_INTERVAL', 86400)
        self.full_interval = interval(environment, 'DUGRES_BACKUP_FULL_INTERVAL', 604800)
        self.retry_interval = interval(environment, 'DUGRES_BACKUP_RETRY_INTERVAL', 60)
        self.timeout = interval(environment, 'DUGRES_BACKUP_TIMEOUT', 7200)
        self.status = self.state / 'status.json'

    def postgres_settings(self):
        # The wrapper cleans inherited pgBackRest overrides before exec. Its
        # literal pgbackrest argument is also recognized by upstream check.
        command = shlex.join([sys.executable, str(Path(__file__).resolve()), 'pgbackrest',
                              '--config', str(self.config), '--binary', str(self.binary), 'archive-push']) + ' "%p"'
        return ['-c', 'archive_mode=on', '-c', 'wal_level=replica', '-c', 'archive_timeout=60',
                '-c', 'archive_command=' + command]

    def execute(self, *arguments, cancellable=False):
        command = [str(self.binary), '--config=' + str(self.config), '--stanza=dugres', *arguments]
        # Output can contain operational paths and database errors. Keep it out
        # of credentials/log artifacts; expose only the exit status to callers.
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(command, env=self.environment, stdout=output, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            started = time.monotonic()
            try:
                while process.poll() is None:
                    if cancellable and STOP:
                        raise InterruptedError('backup scheduling stopped')
                    if time.monotonic() - started > self.timeout:
                        raise RuntimeError('pgBackRest operation timed out')
                    time.sleep(0.1)
                if process.returncode:
                    raise RuntimeError('pgBackRest operation failed with status ' + str(process.returncode))
                output.seek(0)
                return output.read().decode('utf-8')
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()

    def initialize(self):
        self.execute('stanza-create')

    def information(self, *, cancellable=False):
        return json.loads(self.execute('--output=json', 'info', cancellable=cancellable))

    def backup_once(self, *, cancellable=False):
        # One operating-system lock covers inspection, backup and status. A
        # second scheduler fails instead of running a concurrent backup.
        descriptor = os.open(self.state / 'scheduler.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            previous = self.information(cancellable=cancellable)[0].get('backup') or []
            full = [entry for entry in previous if entry.get('type') == 'full']
            last_full = max((entry['timestamp']['stop'] for entry in full), default=0)
            kind = 'full' if time.time() - last_full >= self.full_interval else 'diff'
            self.execute('--type=' + kind, '--start-fast', '--no-resume', 'backup', cancellable=cancellable)
            completed = self.information(cancellable=cancellable)[0]['backup'][-1]
            result = {'status': 'passed', 'recorded_at': timestamp(), 'type': kind,
                      'backup_label': completed['label'], 'backup_stop': completed['timestamp']['stop']}
            atomic_text(self.status, json.dumps(result, indent=2) + '\n')
            return result
        finally:
            os.close(descriptor)

    def run_forever(self):
        # A process/container restart is not a backup interval. Consult the
        # actual repository so a recent successful backup survives scheduler
        # restarts without immediately creating another differential.
        delay = 0
        try:
            previous = self.information(cancellable=True)[0].get('backup') or []
            if previous:
                last_stop = max(entry['timestamp']['stop'] for entry in previous)
                delay = max(0, min(self.backup_interval, last_stop + self.backup_interval - time.time()))
        except InterruptedError:
            return
        except (OSError, RuntimeError, ValueError, KeyError):
            delay = self.retry_interval
            atomic_text(self.status, json.dumps({'status': 'failed', 'recorded_at': timestamp(),
                                                 'error': 'RepositoryInspectionError'}, indent=2) + '\n')
            print('dugres-backup: repository inspection failed; scheduled retry', file=sys.stderr, flush=True)
        while not STOP:
            deadline = time.monotonic() + delay
            while not STOP and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
            if STOP:
                break
            delay = self.backup_interval
            try:
                self.backup_once(cancellable=True)
                print('dugres-backup: encrypted physical backup completed', flush=True)
            except InterruptedError:
                break
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                delay = self.retry_interval
                atomic_text(self.status, json.dumps({'status': 'failed', 'recorded_at': timestamp(),
                                                     'error': type(error).__name__}, indent=2) + '\n')
                print('dugres-backup: backup failed; scheduled retry', file=sys.stderr, flush=True)


def configure(data, socket_dir, port, admin, environment=None):
    environment = os.environ if environment is None else environment
    enabled = environment.get('DUGRES_BACKUP_ENABLED', '0')
    if enabled not in ('0', '1'):
        raise ValueError('DUGRES_BACKUP_ENABLED must be 0 or 1')
    if enabled == '0':
        return None
    data, socket_dir = path_value(data, 'PGDATA'), path_value(socket_dir, 'socket directory')
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError('backup PostgreSQL port must be between 1 and 65535')
    if not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', admin):
        raise ValueError('backup administration role must be a simple PostgreSQL identifier')
    return BackupManager(data, socket_dir, port, admin, environment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)
    archive = subparsers.add_parser('pgbackrest', help='execute the real pgBackRest with private generated configuration')
    archive.add_argument('--config', type=Path, required=True)
    archive.add_argument('--binary', type=Path, required=True)
    archive.add_argument('arguments', nargs=argparse.REMAINDER)
    subparsers.add_parser('run', help='schedule encrypted physical backups')
    subparsers.add_parser('once', help='perform one scheduled backup decision')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise ValueError('run managed backups as the database user')
    if args.command == 'pgbackrest':
        config = path_value(args.config, 'backup configuration')
        binary = path_value(args.binary, 'backup binary')
        read_regular(config, private=True, limit=262144)
        operation = args.arguments[0] if args.arguments else ''
        count = 2 if operation == 'archive-push' else 3 if operation == 'archive-get' else 0
        if binary.name != 'pgbackrest' or not count or len(args.arguments) != count:
            raise ValueError('the archive wrapper accepts only pgbackrest archive-push or archive-get')
        if any(not value or value.startswith('-') or any(ord(c) < 32 or ord(c) == 127 for c in value)
               for value in args.arguments[1:]):
            raise ValueError('archive file arguments must not contain options or control characters')
        os.execve(binary, [str(binary), '--config=' + str(config), '--stanza=dugres', *args.arguments], child_environment(os.environ))
    manager = configure(Path(os.environ.get('PGDATA', '/var/lib/postgresql/data')),
                        Path(os.environ.get('DUGRES_SOCKET', '/var/run/dugres/vexd.sock')).parent,
                        int(os.environ.get('PGPORT', '5432')), os.environ.get('DUGRES_ADMIN_USER', 'postgres'))
    if manager is None:
        raise ValueError('managed backup commands require DUGRES_BACKUP_ENABLED=1')
    if args.command == 'once':
        print(json.dumps(manager.backup_once()))
    else:
        manager.run_forever()


if __name__ == '__main__':
    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print('dugres-backup: ' + str(error), file=sys.stderr)
        sys.exit(1)

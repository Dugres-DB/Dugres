#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify real pgBackRest restore, WAL replay, and encrypted column archive reads."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--backup-bin', type=Path, default=Path('/workspace/scratch/dugres-backup/bin/pgbackrest'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-backup-build'))
    parser.add_argument('--report-dir', type=Path, default=Path(__file__).resolve().parents[1] / 'reports/components')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError('Run the disposable database test as the task user')
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    original, restored, sock, repo, archive = [work / name for name in ('original', 'restored', 'socket', 'repo', 'columns')]
    for path in (sock, repo, archive):
        path.mkdir(mode=0o700)
    config, key = work / 'pgbackrest.conf', work / 'segment.key'
    cipher = secrets.token_hex(32)
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    environment = os.environ.copy()
    for name in ('PGPASSWORD', 'PGSERVICE', 'PGSERVICEFILE', 'PGPASSFILE'):
        environment.pop(name, None)
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', '')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'native physical backup and archived WAL replay; local column archive and retained key required',
              'checks': {}, 'binary_sha256': hashlib.sha256(args.backup_bin.read_bytes()).hexdigest()}
    running = set()
    command_log = []

    def redact(text):
        return text.replace(cipher, '[redacted]')

    def command(arguments, *, timeout=120):
        result = subprocess.run([str(x) for x in arguments], env=environment, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        command_log.append(redact(result.stdout))
        if result.returncode:
            raise RuntimeError(f'{Path(str(arguments[0])).name} failed ({result.returncode}): {redact(result.stdout[-3000:])}')
        return result.stdout.strip()

    def backup(*arguments):
        return command([args.backup_bin, '--config=' + str(config), '--stanza=dugres', *arguments])

    def start(data, port):
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / (data.name + '.log'), '-w', 'start',
                 '-o', '-k ' + str(sock) + ' -p ' + str(port)])
        running.add(data)

    def stop(data):
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        running.discard(data)

    def sql(port, statement):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-v', 'ON_ERROR_STOP=1',
                        '-h', sock, '-p', str(port), '-U', 'postgres', '-d', 'postgres', '-Atqc', statement])

    def checksum(port):
        return sql(port, """SELECT json_agg(result ORDER BY name)::text FROM (
          SELECT 'column' AS name, count(*) AS rows, sum(id) AS ids,
                 md5(string_agg(id::text || ':' || coalesce(payload, '<NULL>'), ',' ORDER BY id)) AS checksum FROM recovery_column
          UNION ALL
          SELECT 'heap', count(*), sum(id),
                 md5(string_agg(id::text || ':' || coalesce(payload, '<NULL>'), ',' ORDER BY id)) FROM recovery_heap
        ) AS result""")

    try:
        command([args.pg_prefix / 'bin/initdb', '-D', original, '--username=postgres', '--auth-local=trust',
                 '--auth-host=reject', '--no-locale', '--encoding=UTF8'])
        config.write_text(f'''[global]
repo1-path={repo}
repo1-retention-full=2
repo1-cipher-type=aes-256-cbc
repo1-cipher-pass={cipher}
log-level-console=info
log-level-file=off
lock-path={work}/lock
spool-path={work}/spool
archive-timeout=30
process-max=1
compress-type=zst

[dugres]
pg1-path={original}
pg1-socket-path={sock}
pg1-port=55439
pg1-user=postgres
''')
        config.chmod(0o600)
        archive_command = shlex.join([str(args.backup_bin), '--config=' + str(config), '--stanza=dugres', 'archive-push']) + ' %p'
        with (original / 'postgresql.conf').open('a') as output:
            output.write("\nlisten_addresses=''\nshared_preload_libraries='dugres'\ndugres.enabled=off\n"
                         "archive_mode=on\nwal_level=replica\nmax_parallel_workers_per_gather=0\n"
                         f"dugres.archive_dir='{archive}'\ndugres.segment_key_file='{key}'\n"
                         "archive_command='" + archive_command.replace("'", "''") + "'\n")
        start(original, 55439)
        backup('stanza-create')
        sql(55439, """CREATE EXTENSION dugres;
          CREATE TABLE recovery_heap(id bigint PRIMARY KEY, payload text);
          CREATE TABLE recovery_column(LIKE recovery_heap INCLUDING ALL) USING colstore;
          INSERT INTO recovery_heap SELECT i, CASE WHEN i % 7=0 THEN NULL ELSE repeat('payload-'||i,4) END FROM generate_series(1,1000) i;
          INSERT INTO recovery_column SELECT * FROM recovery_heap;""")
        sql(55439, "SELECT dugres_flush('recovery_column',500)")
        baseline = checksum(55439)
        backup('--type=full', '--start-fast', '--no-resume', 'backup')
        information = json.loads(backup('--output=json', 'info'))
        if not information[0]['backup']:
            raise RuntimeError('pgBackRest did not record a real backup')
        report['backup_label'] = information[0]['backup'][-1]['label']
        report['checks']['encrypted_full_backup'] = True
        # These transactions occur after the full backup. Their heap records and
        # DUGRES MVCC anchors must come from actual archived PostgreSQL WAL.
        sql(55439, """INSERT INTO recovery_heap SELECT i, 'after-backup-'||i FROM generate_series(1001,1500) i;
          INSERT INTO recovery_column SELECT * FROM recovery_heap WHERE id > 1000;
          UPDATE recovery_heap SET payload='updated' WHERE id BETWEEN 10 AND 20;
          UPDATE recovery_column SET payload='updated' WHERE id BETWEEN 10 AND 20;
          DELETE FROM recovery_heap WHERE id BETWEEN 30 AND 40;
          DELETE FROM recovery_column WHERE id BETWEEN 30 AND 40;""")
        sql(55439, "SELECT dugres_flush('recovery_column',250)")
        expected = checksum(55439)
        if baseline == expected:
            raise RuntimeError('post-backup transactions did not change the expected result')
        sql(55439, 'SELECT pg_switch_wal()')
        backup('check')
        stop(original)
        backup('--pg1-path=' + str(restored), '--type=default', 'restore')
        # Sealed payloads must hydrate from their retained archive; remaining
        # pending payloads must recover directly from ordinary heap/TOAST WAL.
        segments = restored / 'dugres_segments'
        if segments.exists():
            shutil.rmtree(segments)
        start(restored, 55440)
        deadline = time.monotonic() + 30
        while sql(55440, 'SELECT pg_is_in_recovery()') != 'f':
            if time.monotonic() >= deadline:
                raise RuntimeError('restore did not finish archived WAL recovery')
            time.sleep(0.1)
        actual = checksum(55440)
        if actual != expected:
            raise RuntimeError('restored row counts or ordered NULL-aware checksums differ')
        if sql(55440, 'SELECT pg_is_in_recovery()') != 'f':
            raise RuntimeError('restore did not finish recovery')
        restored_payloads = list(segments.rglob('*.dcol'))
        if not restored_payloads:
            raise RuntimeError('the column archive did not restore any primary payloads')
        if 'from archive' not in (work / 'restored.log').read_text():
            raise RuntimeError('no actual column archive recovery was observed')
        pending = int(sql(55440, "SELECT count(*) FROM dugres_internal.delta_rows WHERE table_oid='recovery_column'::regclass AND payload IS NOT NULL"))
        if pending == 0:
            raise RuntimeError('the restore did not retain the intended WAL pending rows')
        report['restored_pending_rows'] = pending
        report['checks']['mixed_pending_and_sealed_rows_recovered'] = True
        report['checks'].update(archived_wal_after_backup=True, insert_update_delete_replayed=True,
                               exact_heap_and_column_checksums=True, encrypted_segment_archive_reads=True,
                               recovery_completed=True)
        report['rows_per_table'] = 1489
        report['restored_column_files'] = len(restored_payloads)
        report['checksums'] = json.loads(actual)
        report['status'] = 'passed'
        stop(restored)
        metadata = args.report_dir / 'backup-build.json'
        if metadata.exists():
            built = json.loads(metadata.read_text())
            if built['sha256'] == report['binary_sha256']:
                built['backup_restore_verified'] = True
                metadata.write_text(json.dumps(built, indent=2) + '\n')
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        for data in list(running):
            subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                           env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        for name in ('original.log', 'restored.log'):
            path = work / name
            if path.exists():
                (args.report_dir / ('backup-' + name)).write_text(redact(path.read_text(errors='replace')))
        (args.report_dir / 'backup-test.log').write_text('\n'.join(command_log))
        report['disposable_servers_stopped'] = True
        (args.report_dir / 'backup-test.json').write_text(json.dumps(report, indent=2) + '\n')
        shutil.rmtree(work)
    print('PASS: encrypted pgBackRest backup, archived WAL replay, and encrypted column archive restore')


if __name__ == '__main__':
    main()

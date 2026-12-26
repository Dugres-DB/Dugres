#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify managed scheduling, encrypted restore and actual WAL replay."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import fcntl
import getpass
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time


def supervisor_acceptance(args):
    """Exercise opt-in wiring through the actual database supervisor."""
    project = Path(__file__).resolve().parents[1]
    engine = args.engine_bin
    if not engine.is_file():
        raise RuntimeError('the supervisor backup fixture requires the actual Velox daemon')
    engine_sha = hashlib.sha256(engine.read_bytes()).hexdigest()
    if args.engine_proof is not None:
        proof = json.loads(args.engine_proof.read_text())
        if engine_sha != proof['daemon_sha256']:
            raise RuntimeError('the daemon differs from the explicitly supplied native build proof')
    else:
        result = subprocess.run([str(engine), '--self-test'], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=30)
        if result.returncode:
            raise RuntimeError('the supplied actual query engine failed its native self-test')
    work = Path(tempfile.mkdtemp(prefix='supervisor.', dir=args.work_root))
    work.chmod(0o700)
    data, run, repo = [work / name for name in ('data', 'run', 'repository')]
    application_file, password_file, segment_file = [work / name for name in ('application.secret', 'backup.secret', 'segment.key')]
    application_password, backup_password = [secrets.token_hex(32) for _ in range(2)]
    for path, value in ((application_file, application_password), (password_file, backup_password)):
        path.write_text(value + '\n')
        path.chmod(0o444)
    segment = secrets.token_bytes(32)
    segment_file.write_bytes(segment)
    segment_file.chmod(0o444)
    cipher = hashlib.sha256(b'DUGRES pgBackRest repository key\0' + backup_password.encode()).hexdigest()
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(('DUGRES_', 'PG'))}
    environment.update(PATH=str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', ''),
                       LD_LIBRARY_PATH=str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', ''),
                       PGDATA=str(data), PGPORT=str(args.supervisor_port), DUGRES_ADMIN_USER=getpass.getuser(),
                       DUGRES_CONFIG_FILE=str(project / 'deploy/postgresql.conf.template'),
                       DUGRES_ENGINE_BIN=str(engine), DUGRES_SOCKET=str(run / 'vexd.sock'),
                       DUGRES_ARCHIVE_DIR=str(work / 'columns'), DUGRES_SEGMENT_KEY_FILE=str(segment_file),
                       DUGRES_MEMORY_LIMIT=str(128 * 1024 * 1024), DUGRES_PASSWORD_FILE=str(application_file),
                       DUGRES_BACKUP_ENABLED='1', DUGRES_BACKUP_PASSWORD_FILE=str(password_file),
                       DUGRES_BACKUP_BIN=str(args.backup_bin), DUGRES_BACKUP_REPO_DIR=str(repo),
                       DUGRES_BACKUP_INTERVAL='60', DUGRES_BACKUP_FULL_INTERVAL='604800',
                       PGBACKREST_REPO1_PATH='/inherited-setting-must-not-win')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'real native supervisor, actual Velox and automatic encrypted backup; no Docker claim',
              'supervisor_sha256': hashlib.sha256((project / 'tools/supervise.py').read_bytes()).hexdigest(),
              'manager_sha256': hashlib.sha256((project / 'tools/backup_manager.py').read_bytes()).hexdigest(),
              'daemon_sha256': engine_sha, 'engine_proof_supplied': args.engine_proof is not None,
              'checks': {}}
    log = work / 'supervisor.log'
    process, output = None, None

    def redact(value):
        for secret in (application_password, backup_password, segment.hex(), cipher):
            value = value.replace(secret, '[redacted]')
        return value

    def sql(statement):
        result = subprocess.run([str(args.pg_prefix / 'bin/psql'), '-X', '--no-password', '-v', 'ON_ERROR_STOP=1',
                                 '-h', str(run), '-p', str(args.supervisor_port), '-U', getpass.getuser(), '-d', 'dugres', '-Atq'],
                                input=statement, env=environment, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=15)
        if result.returncode:
            raise RuntimeError('managed supervisor fixture SQL failed: ' + redact(result.stdout[-1500:]))
        return result.stdout.strip()

    def wait_for(predicate, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError('managed supervisor exited: ' + redact(log.read_text(errors='replace')[-3500:]))
            try:
                if predicate():
                    return
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
            time.sleep(0.2)
        raise RuntimeError('managed supervisor acceptance wait timed out')

    def start():
        nonlocal process, output
        output = log.open('a')
        process = subprocess.Popen([sys.executable, str(project / 'tools/supervise.py')], env=environment,
                                   stdout=output, stderr=subprocess.STDOUT)
        wait_for(lambda: subprocess.run([sys.executable, str(project / 'tools/dugres-ctl'), 'health'],
                                        env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        timeout=5).returncode == 0)

    def stop():
        nonlocal output
        if process is not None and process.poll() is None:
            process.terminate()
            if process.wait(timeout=45) != 0:
                raise RuntimeError('managed supervisor failed during clean shutdown')
        if output is not None:
            output.close()
            output = None

    status_file = run / 'backup-manager/status.json'
    try:
        start()
        wait_for(lambda: status_file.is_file() and json.loads(status_file.read_text()).get('status') == 'passed')
        status = json.loads(status_file.read_text())
        if status['type'] != 'full':
            raise RuntimeError('the supervisor did not schedule an initial real full backup')
        if sql("SHOW archive_mode") != 'on' or 'pgbackrest' not in sql('SHOW archive_command'):
            raise RuntimeError('the supervisor did not wire actual WAL archiving')
        sql("CREATE TABLE managed_supervisor_rows(id bigint, payload text) USING colstore; INSERT INTO managed_supervisor_rows VALUES (1, 'persistent'); SELECT pg_switch_wal();")
        config = run / 'backup-manager/pgbackrest.conf'
        info_command = [str(args.backup_bin), '--config=' + str(config), '--stanza=dugres', '--output=json', 'info']
        child_environment = {name: value for name, value in environment.items() if not name.startswith('PGBACKREST_')}
        information = json.loads(subprocess.check_output(info_command, env=child_environment, text=True))
        if information[0]['cipher'] != 'aes-256-cbc' or not information[0]['backup']:
            raise RuntimeError('the supervisor backup did not create an actual encrypted repository')
        # Inspect only our own child's direct descendants to verify shutdown.
        children = subprocess.check_output(['ps', '-o', 'pid=', '--ppid', str(process.pid)], text=True).split()
        stop()
        if any(Path('/proc', pid).exists() for pid in children):
            raise RuntimeError('the supervisor left a database, engine or scheduler child behind')
        report['checks'].update(supervisor_bootstrap_stanza=True, actual_velox_health=True,
                                automatic_initial_full_backup=True, automatic_wal_archive=True,
                                encrypted_repository=True, clean_child_shutdown=True)
        time.sleep(1.1)
        start()
        if sql('SELECT count(*)::text FROM managed_supervisor_rows') != '1':
            raise RuntimeError('managed supervisor restart lost committed column data')
        # The repository's recent successful backup must survive a scheduler
        # restart without an immediate redundant differential.
        time.sleep(2)
        if json.loads(status_file.read_text()) != status:
            raise RuntimeError('a restart changed the recent backup status before its interval elapsed')
        descendants = subprocess.check_output(['ps', '-o', 'pid=,args=', '--ppid', str(process.pid)], text=True)
        if not any('backup_manager.py run' in line for line in descendants.splitlines()):
            raise RuntimeError('the restarted supervisor did not keep its waiting scheduler alive')
        information_after = json.loads(subprocess.check_output(info_command, env=child_environment, text=True))
        if len(information_after[0]['backup']) != len(information[0]['backup']):
            raise RuntimeError('the scheduler created an early backup solely because the supervisor restarted')
        report['checks'].update(initialized_restart_preserves_column_data=True, restarted_backup_scheduler=True,
                                repository_interval_survives_restart=True)
        stop()
        text = log.read_text(errors='replace')
        if redact(text) != text:
            raise RuntimeError('managed supervisor logs contained a plaintext credential')
        report['checks']['no_plaintext_credentials_in_logs'] = True
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=45)
            except subprocess.TimeoutExpired:
                subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                               env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
                process.kill()
                process.wait()
        if output is not None:
            output.close()
        if log.exists():
            (args.report_dir / 'managed-backup-supervisor.log').write_text(redact(log.read_text(errors='replace')))
        (args.report_dir / 'managed-backup-supervisor-test.json').write_text(json.dumps(report, indent=2) + '\n')
        # Never remove data while PostgreSQL still owns its live PID file.
        if (data / 'postmaster.pid').exists():
            raise RuntimeError('managed supervisor data retained because PostgreSQL shutdown was not verified')
        shutil.rmtree(work)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--backup-bin', type=Path, default=Path('/workspace/scratch/dugres-backup/bin/pgbackrest'))
    parser.add_argument('--engine-bin', type=Path, default=Path('/dev/shm/dugres-velox-build/build/src/vexd/vexd'))
    parser.add_argument('--engine-proof', type=Path, help='Optional explicit native build report whose daemon SHA must match')
    parser.add_argument('--supervisor-port', type=int, default=55450)
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-managed-backup-tests'))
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
    key = work / 'segment.key'
    password_file = work / 'repository.password'
    password_file.write_text("a private # repository = secret ' \\ " + secrets.token_hex(24) + '\n')
    password_file.chmod(0o444)
    cipher = hashlib.sha256(b'DUGRES pgBackRest repository key\0' + password_file.read_text().rstrip('\r\n').encode()).hexdigest()
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    environment = os.environ.copy()
    for name in ('PGPASSWORD', 'PGSERVICE', 'PGSERVICEFILE', 'PGPASSFILE'):
        environment.pop(name, None)
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', '')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'native managed scheduling, encrypted backup and archived WAL replay; no Docker claim',
              'manager_sha256': hashlib.sha256((Path(__file__).resolve().parents[1] / 'tools/backup_manager.py').read_bytes()).hexdigest(),
              'checks': {}, 'binary_sha256': hashlib.sha256(args.backup_bin.read_bytes()).hexdigest()}
    running = set()
    command_log = []

    def redact(text):
        return text.replace(cipher, '[redacted]').replace(password_file.read_text().rstrip('\r\n'), '[redacted]')

    def command(arguments, *, timeout=120):
        result = subprocess.run([str(x) for x in arguments], env=environment, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        command_log.append(redact(result.stdout))
        if result.returncode:
            raise RuntimeError(f'{Path(str(arguments[0])).name} failed ({result.returncode}): {redact(result.stdout[-3000:])}')
        return result.stdout.strip()

    def backup(*arguments):
        return manager.execute(*arguments).strip()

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
        module_path = Path(__file__).resolve().parents[1] / 'tools/backup_manager.py'
        spec = importlib.util.spec_from_file_location('dugres_backup_manager', module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        environment.update(DUGRES_BACKUP_ENABLED='1', DUGRES_BACKUP_PASSWORD_FILE=str(password_file),
                           DUGRES_BACKUP_BIN=str(args.backup_bin), DUGRES_BACKUP_REPO_DIR=str(repo),
                           DUGRES_BACKUP_STATE_DIR=str(work / 'state'), DUGRES_BACKUP_INTERVAL='60', PGDATA=str(original),
                           DUGRES_SOCKET=str(sock / 'vexd.sock'), PGPORT='55448', DUGRES_ADMIN_USER='postgres',
                           PGBACKREST_REPO1_PATH='/inherited-setting-must-not-win')
        manager = module.configure(original, sock, 55448, 'postgres', environment)
        config = manager.config
        for candidate in (manager.state, manager.repository):
            if candidate.stat().st_mode & 0o777 != 0o700:
                raise RuntimeError('managed backup directory is not private')
        if config.stat().st_mode & 0o777 != 0o600 or password_file.stat().st_mode & 0o777 != 0o444:
            raise RuntimeError('managed backup changed the secret mount or configuration permissions')
        report['checks'].update(private_config_and_repository=True, readonly_mounted_secret_unchanged=True,
                                arbitrary_one_line_secret_encoded=True)
        archive_command = manager.postgres_settings()[-1].removeprefix('archive_command=')
        with (original / 'postgresql.conf').open('a') as output:
            output.write("\nlisten_addresses=''\nshared_preload_libraries='dugres'\ndugres.enabled=off\n"
                         "archive_mode=on\nwal_level=replica\nmax_parallel_workers_per_gather=0\n"
                         f"dugres.archive_dir='{archive}'\ndugres.segment_key_file='{key}'\n"
                         "archive_command='" + archive_command.replace("'", "''") + "'\n")
        start(original, 55448)
        manager.initialize()
        report['checks']['managed_stanza_initialized'] = True
        sql(55448, """CREATE EXTENSION dugres;
          CREATE TABLE recovery_heap(id bigint PRIMARY KEY, payload text);
          CREATE TABLE recovery_column(LIKE recovery_heap INCLUDING ALL) USING colstore;
          INSERT INTO recovery_heap SELECT i, CASE WHEN i % 7=0 THEN NULL ELSE repeat('payload-'||i,4) END FROM generate_series(1,1000) i;
          INSERT INTO recovery_column SELECT * FROM recovery_heap;""")
        sql(55448, "SELECT dugres_flush('recovery_column',500)")
        baseline = checksum(55448)
        decision = manager.backup_once()
        if decision['type'] != 'full':
            raise RuntimeError('the first managed backup was not full')
        if json.loads(manager.status.read_text())['backup_label'] != decision['backup_label']:
            raise RuntimeError('managed backup completion status is missing')
        report['checks']['first_managed_full_backup_and_status'] = True
        descriptor = os.open(manager.state / 'scheduler.lock', os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                manager.backup_once()
            except BlockingIOError:
                pass
            else:
                raise RuntimeError('a second backup did not respect the scheduler lock')
        finally:
            os.close(descriptor)
        report['checks']['concurrent_scheduler_rejected'] = True
        information = json.loads(backup('--output=json', 'info'))
        if not information[0]['backup'] or information[0]['cipher'] != 'aes-256-cbc':
            raise RuntimeError('pgBackRest did not record a real backup')
        report['backup_label'] = information[0]['backup'][-1]['label']
        report['checks']['encrypted_full_backup'] = True
        # These transactions occur after the full backup. Their heap records and
        # DUGRES MVCC anchors must come from actual archived PostgreSQL WAL.
        sql(55448, """INSERT INTO recovery_heap SELECT i, 'after-backup-'||i FROM generate_series(1001,1500) i;
          INSERT INTO recovery_column SELECT * FROM recovery_heap WHERE id > 1000;
          UPDATE recovery_heap SET payload='updated' WHERE id BETWEEN 10 AND 20;
          UPDATE recovery_column SET payload='updated' WHERE id BETWEEN 10 AND 20;
          DELETE FROM recovery_heap WHERE id BETWEEN 30 AND 40;
          DELETE FROM recovery_column WHERE id BETWEEN 30 AND 40;""")
        sql(55448, "SELECT dugres_flush('recovery_column',250)")
        expected = checksum(55448)
        if baseline == expected:
            raise RuntimeError('post-backup transactions did not change the expected result')
        sql(55448, 'SELECT pg_switch_wal()')
        backup('check')
        time.sleep(1.1)
        decision = manager.backup_once()
        if decision['type'] != 'diff':
            raise RuntimeError('managed backup did not select differential after the full')
        sql(55448, "UPDATE recovery_heap SET payload='after-differential' WHERE id=1500; UPDATE recovery_column SET payload='after-differential' WHERE id=1500;")
        expected = checksum(55448)
        sql(55448, 'SELECT pg_switch_wal()')
        backup('check')
        report['checks']['managed_differential_then_post_backup_wal'] = True
        # Exercise the actual scheduler executable, rather than treating a
        # direct backup_once() call as proof of a supervised service.
        previous_label = json.loads(manager.status.read_text())['backup_label']
        time.sleep(1.1)
        scheduler_log = work / 'scheduler.log'
        with scheduler_log.open('w') as output:
            scheduler = subprocess.Popen([sys.executable, module_path, 'run'], env=environment,
                                         stdout=output, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    if scheduler.poll() is not None:
                        raise RuntimeError('the actual managed scheduler exited before backup completion')
                    status = json.loads(manager.status.read_text())
                    if status.get('status') == 'passed' and status.get('backup_label') != previous_label:
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError('the actual managed scheduler did not complete its due backup')
            finally:
                scheduler.terminate()
                try:
                    scheduler.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    scheduler.kill()
                    scheduler.wait()
                    raise RuntimeError('the actual backup scheduler did not stop after SIGTERM')
        if scheduler.returncode != 0:
            raise RuntimeError('the actual backup scheduler did not exit cleanly')
        report['checks'].update(actual_scheduler_exec_and_backup=True, scheduler_sigterm_shutdown=True)
        # Another post-backup commit makes recovery depend on WAL even after
        # the scheduler's differential completed.
        sql(55448, "UPDATE recovery_heap SET payload='after-scheduler' WHERE id=1499; UPDATE recovery_column SET payload='after-scheduler' WHERE id=1499;")
        expected = checksum(55448)
        sql(55448, 'SELECT pg_switch_wal()')
        backup('check')
        stop(original)
        environment.pop('PGBACKREST_REPO1_PATH', None)
        backup('--pg1-path=' + str(restored), '--type=default', 'restore')
        # Sealed payloads must hydrate from their retained archive; remaining
        # pending payloads must recover directly from ordinary heap/TOAST WAL.
        segments = restored / 'dugres_segments'
        if segments.exists():
            shutil.rmtree(segments)
        start(restored, 55449)
        deadline = time.monotonic() + 30
        while sql(55449, 'SELECT pg_is_in_recovery()') != 'f':
            if time.monotonic() >= deadline:
                raise RuntimeError('restore did not finish archived WAL recovery')
            time.sleep(0.1)
        actual = checksum(55449)
        if actual != expected:
            raise RuntimeError('restored row counts or ordered NULL-aware checksums differ')
        if sql(55449, 'SELECT pg_is_in_recovery()') != 'f':
            raise RuntimeError('restore did not finish recovery')
        restored_payloads = list(segments.rglob('*.dcol'))
        if not restored_payloads:
            raise RuntimeError('the column archive did not restore any primary payloads')
        if 'from archive' not in (work / 'restored.log').read_text():
            raise RuntimeError('no actual column archive recovery was observed')
        pending = int(sql(55449, "SELECT count(*) FROM dugres_internal.delta_rows WHERE table_oid='recovery_column'::regclass AND payload IS NOT NULL"))
        if pending == 0:
            raise RuntimeError('the managed restore did not retain the intended WAL pending rows')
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
        servers_stopped = True
        for data in (original, restored):
            if not (data / 'postmaster.pid').exists():
                continue
            subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                           env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if (data / 'postmaster.pid').exists():
                servers_stopped = False
        for name in ('original.log', 'restored.log', 'scheduler.log'):
            path = work / name
            if path.exists():
                (args.report_dir / ('managed-backup-' + name)).write_text(redact(path.read_text(errors='replace')))
        (args.report_dir / 'managed-backup-test.log').write_text('\n'.join(command_log))
        report['disposable_servers_stopped'] = servers_stopped
        if not servers_stopped:
            report.update(status='failed', error='disposable PostgreSQL shutdown was not verified')
        (args.report_dir / 'managed-backup-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if not servers_stopped:
            raise RuntimeError('managed backup data retained because PostgreSQL shutdown was not verified')
        shutil.rmtree(work)
    supervisor_acceptance(args)
    print('PASS: managed backups, real supervisor, archive wrapper, WAL recovery and encrypted column archive')


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify real physical streaming replication and WAL-anchor hydration.

Owns disposable primary/standby clusters and never connects to another service.
Missing standby column files are recovered while pg_is_in_recovery() is true,
with a distinct archive and the primary archive made inaccessible. This is not
an automatic HA/fencing or a container deployment test.
"""
import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time

from benchmark import Connection


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-replica'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--primary-port', type=int, default=55631)
    parser.add_argument('--standby-port', type=int, default=55632)
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise ValueError('Use an unprivileged OS user for the private database fixture')
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    if args.work_root.stat().st_uid != os.geteuid() or args.work_root.is_symlink():
        raise ValueError('The disposable work root must be an OS-owned real directory')
    work = Path(tempfile.mkdtemp(prefix='replica.', dir=args.work_root)).resolve()
    work.chmod(0o700)
    primary, standby = work / 'primary', work / 'standby'
    primary_socket, standby_socket = work / 'p-socket', work / 's-socket'
    primary_archive, standby_archive = work / 'p-archive', work / 's-archive'
    for path in (primary_socket, standby_socket, primary_archive, standby_archive):
        path.mkdir(mode=0o700)
    if max(len(os.fsencode(path / ('.s.PGSQL.' + str(port)))) for path, port in
           ((primary_socket, args.primary_port), (standby_socket, args.standby_port))) > 107:
        shutil.rmtree(work)
        raise ValueError('Use a shorter absolute work root for PostgreSQL Unix socket paths')
    pgbin = args.pg_prefix / 'bin'
    binaries = {'extension': args.pg_prefix / 'lib/postgresql/dugres.so',
        'postgres': pgbin / 'postgres', 'pg_basebackup': pgbin / 'pg_basebackup'}
    native_hashes = {name: digest(path) for name, path in binaries.items()}
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
        'scope': 'Native owned-cluster physical streaming replica, anchor-only file hydration, old snapshots, encryption failure and controlled promotion; no automatic failover, HA fencing, remote network or Docker claim',
        'extension_sha256': native_hashes['extension'], 'binary_sha256': native_hashes,
        'harness_sha256': digest(__file__), 'checks': {}, 'phases': [],
        'disposable_servers_stopped': False, 'disposable_servers_removed': False}
    checks, running, command_log = report['checks'], set(), []
    logs = {primary: args.reports / 'physical-replica-primary.log',
            standby: args.reports / 'physical-replica-standby.log'}
    for log in logs.values():
        log.write_text('')
    key_bytes = secrets.token_bytes(32)
    wrong_bytes = secrets.token_bytes(32)
    primary_key, standby_key, wrong_key = [work / name for name in ('p.key', 's.key', 'wrong.key')]
    for path, contents in ((primary_key, key_bytes), (standby_key, key_bytes), (wrong_key, wrong_bytes)):
        with path.open('xb') as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(contents)
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith('PG'):
            environment.pop(name)
    environment['PATH'] = str(pgbin) + ':' + environment.get('PATH', '')
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    old = None

    def redact(value):
        return value.replace(key_bytes.hex(), '[redacted key]').replace(wrong_bytes.hex(), '[redacted key]')

    def command(arguments, *, input=None, timeout=60, succeeds=True):
        result = subprocess.run(list(map(str, arguments)), input=input, env=environment,
            text=True, capture_output=True, timeout=timeout)
        command_log.append({'program': Path(str(arguments[0])).name,
            'exit_code': result.returncode, 'stdout': redact(result.stdout), 'stderr': redact(result.stderr)})
        if succeeds and result.returncode:
            raise RuntimeError(Path(str(arguments[0])).name + ' failed: ' + redact(result.stderr[-2500:]))
        if not succeeds and not result.returncode:
            raise AssertionError('Expected command failure succeeded')
        return result

    def sql(statement, *, replica=False, succeeds=True):
        sock, port = (standby_socket, args.standby_port) if replica else (primary_socket, args.primary_port)
        prefix = "SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET timezone='UTC'; SET DateStyle='ISO,YMD';\n"
        result = command([pgbin / 'psql', '-X', '--no-password', '-qAt', '-v', 'ON_ERROR_STOP=1',
            '-h', sock, '-p', port, '-U', 'postgres', '-d', 'postgres'], input=prefix + statement, succeeds=succeeds)
        return result.stdout.strip() if succeeds else result

    def start(data, socket, port, archive, key):
        options = (f"-k {socket} -p {port} -c listen_addresses='' -c shared_preload_libraries=dugres "
            f"-c dugres.archive_dir={archive} -c dugres.segment_key_file={key} "
            '-c max_parallel_workers_per_gather=0 -c shared_buffers=32MB -c autovacuum=off')
        command([pgbin / 'pg_ctl', '-D', data, '-l', logs[data], '-w', 'start', '-o', options])
        running.add(data)

    def stop(data):
        command([pgbin / 'pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        running.discard(data)

    def replay(phase):
        target = sql('SELECT pg_current_wal_flush_lsn();')
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = json.loads(sql("SELECT json_build_object('recovery',pg_is_in_recovery(),"
                "'replay_lsn',pg_last_wal_replay_lsn(),'caught_up',pg_last_wal_replay_lsn()>=" + literal(target) + '::pg_lsn);', replica=True))
            assert state['recovery'] is True, state
            if state['caught_up']:
                report['phases'].append({'phase': phase, 'primary_flush_lsn': target, **state})
                return
            time.sleep(0.05)
        raise AssertionError('Standby did not replay target LSN within 30 seconds')

    checksum_sql = """SELECT jsonb_object_agg(name,value) FROM (
      SELECT 'heap' AS name,jsonb_build_object('rows',count(*),'measure_nulls',count(*)-count(measure),
        'measure_sum',sum(measure),'amount_sum',sum(amount),'first_day',min(day),'last_time',max(ts),
        'row_checksum',md5(string_agg(row_to_json(t)::text,'|' ORDER BY id))) AS value FROM de_replica_heap t
      UNION ALL SELECT 'column',jsonb_build_object('rows',count(*),'measure_nulls',count(*)-count(measure),
        'measure_sum',sum(measure),'amount_sum',sum(amount),'first_day',min(day),'last_time',max(ts),
        'row_checksum',md5(string_agg(row_to_json(t)::text,'|' ORDER BY id))) FROM de_replica_column t
    ) q;"""

    def checksum(*, replica=False):
        value = json.loads(sql(checksum_sql, replica=replica))
        assert value['heap'] == value['column'], value
        return value

    def copies():
        return [standby / 'dugres_segments', standby_archive]

    def remove_replica_copies():
        removed = []
        for directory in copies():
            for path in sorted(directory.rglob('*.dcol')):
                assert path.is_file() and not path.is_symlink() and path.is_relative_to(work)
                removed.append({'copy': 'local' if directory == copies()[0] else 'archive',
                    'bytes': path.stat().st_size, 'sha256': digest(path)})
                path.unlink()
            assert not list(directory.rglob('*.dcol'))
        return removed

    def file_digests():
        return {str(path.relative_to(work)): digest(path) for directory in copies()
            for path in sorted(directory.rglob('*')) if path.is_file()}

    def hydrate(phase, expected):
        removed = remove_replica_copies()
        marker = logs[standby].stat().st_size
        # Merely configuring a second path is insufficient evidence against
        # accidental reuse of the shared absolute path in the base backup.
        primary_archive.chmod(0)
        try:
            assert not os.access(primary_archive, os.R_OK | os.X_OK), 'The primary archive must actually be inaccessible'
            actual = checksum(replica=True)
            assert actual == expected, (phase, actual, expected)
            assert sql('SELECT pg_is_in_recovery();', replica=True) == 't'
            assert sql('SHOW dugres.archive_dir;', replica=True) == str(standby_archive)
            assert sql("SELECT count(*) FROM ((TABLE de_replica_heap EXCEPT ALL TABLE de_replica_column) UNION ALL "
                '(TABLE de_replica_column EXCEPT ALL TABLE de_replica_heap)) q;', replica=True) == '0'
            index_plan = json.loads(sql('SET enable_seqscan=off; EXPLAIN (ANALYZE,FORMAT JSON) '
                'SELECT id,amount,length(payload) FROM de_replica_column WHERE id=1;', replica=True))[0]['Plan']
            assert index_plan['Node Type'] == 'Index Scan' and index_plan['Actual Rows'] == 1, index_plan
            assert sql('SET enable_seqscan=off; SELECT id,amount,length(payload) FROM de_replica_column WHERE id=1;', replica=True) == \
                sql('SET enable_seqscan=off; SELECT id,amount,length(payload) FROM de_replica_heap WHERE id=1;', replica=True)
        finally:
            primary_archive.chmod(0o700)
        new_log = logs[standby].read_text()[marker:]
        recovered = new_log.count('from transactional WAL anchor')
        assert recovered > 0 and 'from archive' not in new_log, new_log
        assert list((standby / 'dugres_segments').rglob('*.dcol'))
        assert list(standby_archive.rglob('*.dcol'))
        report['phases'].append({'phase': phase, 'removed_standby_copies': removed,
            'primary_archive_inaccessible_during_queries': True, 'recovery_state': True,
            'transactional_anchor_recoveries': recovered, 'checksum': actual, 'primary_key_plan': index_plan})

    try:
        command([pgbin / 'initdb', '-D', primary, '--username=postgres', '--auth-local=trust',
            '--auth-host=reject', '--no-locale', '--encoding=UTF8'])
        with (primary / 'postgresql.conf').open('a') as output:
            output.write("\nwal_level=replica\nmax_wal_senders=4\nmax_replication_slots=2\n"
                "wal_keep_size='64MB'\nmax_wal_size='128MB'\nmin_wal_size='32MB'\narchive_mode=off\n")
        start(primary, primary_socket, args.primary_port, primary_archive, primary_key)
        sql('CREATE EXTENSION dugres; SET dugres.segment_max_rows=64; '
            'CREATE TABLE de_replica_heap(id bigint PRIMARY KEY,measure bigint,amount numeric(20,4),day date,ts timestamptz,payload text) USING heap; '
            'CREATE TABLE de_replica_column(LIKE de_replica_heap INCLUDING ALL) USING colstore;')
        rows = []
        for i in range(1, 1025):
            measure = '\\N' if i % 7 == 0 else str((-1 if i % 2 else 1) * i * 7)
            amount = '\\N' if i % 11 == 0 else str(i) + '.1250'
            day = '\\N' if i % 13 == 0 else str(date(2000, 1, 1) + timedelta(days=i))
            ts = '\\N' if i % 17 == 0 else '2000-01-01 12:34:56+00'
            payload = '\\N' if i % 19 == 0 else ''.join(hashlib.sha256(f'{i}:{j}'.encode()).hexdigest() for j in range(8))
            rows.append(f'{i}\t{measure}\t{amount}\t{day}\t{ts}\t{payload}')
        fixture = '\n'.join(rows)
        report['copy_fixture_sha256'] = hashlib.sha256(fixture.encode()).hexdigest()
        for table in ('de_replica_heap', 'de_replica_column'):
            sql('SET dugres.segment_max_rows=64; COPY ' + table + ' FROM STDIN;\n' + fixture + '\n\\.\n')
        baseline = checksum()
        assert baseline['heap']['rows'] == 1024
        command([pgbin / 'pg_basebackup', '-h', primary_socket, '-p', args.primary_port, '-U', 'postgres',
            '--no-password', '-D', standby, '--wal-method=stream', '--checkpoint=fast', '--write-recovery-conf',
            '--create-slot', '--slot=dugres_replica_test'])
        assert (standby / 'standby.signal').is_file()
        with (standby / 'postgresql.conf').open('a') as output:
            output.write("\nhot_standby=on\nhot_standby_feedback=on\nmax_standby_streaming_delay='10s'\n")
        start(standby, standby_socket, args.standby_port, standby_archive, standby_key)
        replay('initial_physical_backup_streaming_catchup')
        sender = json.loads(sql("SELECT json_agg(json_build_object('state',state,'sync_state',sync_state)) FROM pg_stat_replication;"))
        assert sender and any(item['state'] == 'streaming' for item in sender), sender
        report['replication_sender'] = sender
        hydrate('basebackup_with_both_standby_file_copies_removed', baseline)
        checks['actual_streaming_standby_hydrates_from_replicated_anchors'] = True

        old = Connection(args.pg_prefix, standby_socket, args.standby_port, 'postgres')
        old.query("SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET timezone='UTC'; SET DateStyle='ISO,YMD'; BEGIN ISOLATION LEVEL REPEATABLE READ;")
        assert json.loads(old.query(checksum_sql)[0][0]) == baseline
        for table in ('de_replica_heap', 'de_replica_column'):
            sql(f"INSERT INTO {table} VALUES(10000,NULL,1234567890123456.1250,'2026-12-01','2026-12-01 01:02:03+00','single-insert'); "
                f"UPDATE {table} SET measure=measure+3,amount=amount+1.25,payload=coalesce(payload,'was-null')||'-updated' WHERE id BETWEEN 10 AND 20; "
                f'DELETE FROM {table} WHERE id BETWEEN 30 AND 40;')
            extra = '\n'.join(f"{i}\t{i}\t{i}.8750\t2026-12-01\t2026-12-01 00:00:00+00\tpost-backup-copy-{i}" for i in range(2001, 2065))
            sql('SET dugres.segment_max_rows=64; COPY ' + table + ' FROM STDIN;\n' + extra + '\n\\.\n')
        latest = checksum()
        assert latest['heap']['rows'] == 1078 and latest != baseline
        replay('post_basebackup_copy_and_single_insert_update_delete')
        hydrate('replayed_changes_with_both_standby_file_copies_removed', latest)
        old.query('SET dugres.segment_cache_mb=63; SET dugres.segment_cache_mb=64;')
        assert json.loads(old.query(checksum_sql)[0][0]) == baseline
        old.query('COMMIT;')
        old.close()
        old = None
        checks['post_basebackup_copy_and_single_dml_match_heap_and_primary'] = True
        checks['standby_old_snapshot_remains_visible_after_replay'] = True
        checks['standby_primary_key_index_fetch_after_wal_anchor_hydration'] = True

        before = file_digests()
        marker = logs[standby].stat().st_size
        failed = sql('\\set VERBOSITY sqlstate\nSET dugres.segment_key_file=' + literal(wrong_key) + '; '
            'SELECT count(payload) FROM de_replica_column;', replica=True, succeeds=False)
        assert 'XX001' in failed.stderr, failed.stderr
        assert 'AES-256-GCM authentication failed' in logs[standby].read_text()[marker:]
        assert before == file_digests(), 'Wrong-key admission changed or quarantined healthy files'
        assert checksum(replica=True) == latest
        checks['standby_wrong_key_fails_without_damaging_files_then_recovers'] = True

        stop(primary)
        checks['primary_stopped_before_controlled_promotion'] = True
        command([pgbin / 'pg_ctl', '-D', standby, '-w', 'promote'])
        assert sql('SELECT pg_is_in_recovery();', replica=True) == 'f'
        assert checksum(replica=True) == latest
        for table in ('de_replica_heap', 'de_replica_column'):
            sql(f"INSERT INTO {table} VALUES(20000,42,42.2500,'2026-12-02','2026-12-02 00:00:00+00','after-promotion'); "
                f"UPDATE {table} SET payload='promoted-update' WHERE id=1; DELETE FROM {table} WHERE id=2;", replica=True)
        promoted = checksum(replica=True)
        assert promoted['heap']['rows'] == 1078 and promoted != latest
        assert sql('SELECT count(*) FROM ((TABLE de_replica_heap EXCEPT ALL TABLE de_replica_column) UNION ALL '
            '(TABLE de_replica_column EXCEPT ALL TABLE de_replica_heap)) q;', replica=True) == '0'
        report['promoted_checksum'] = promoted
        checks['controlled_promotion_and_postpromotion_writes_preserve_typed_rows'] = True
        assert native_hashes == {name: digest(path) for name, path in binaries.items()}, 'Installed native binaries changed during the test'
        checks['native_binary_inputs_unchanged'] = True
        report['status'] = 'passed'
        print('PASS: real streaming replica, isolated WAL-anchor hydration, typed COPY/DML, old snapshots, key failure and controlled promotion')
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        if old is not None:
            old.close()
        primary_archive.chmod(0o700)
        cleanup_errors = []
        for data in (primary, standby):
            if data not in running and not (data / 'postmaster.pid').exists():
                continue
            try:
                stop(data)
            except Exception as error:
                cleanup_errors.append(redact(str(error)))
        report['disposable_servers_stopped'] = not running and not any((data / 'postmaster.pid').exists() for data in (primary, standby))
        if report['disposable_servers_stopped']:
            shutil.rmtree(work)
            report['disposable_servers_removed'] = True
        else:
            cleanup_errors.append('Disposable server did not stop; owned work directory retained')
        if cleanup_errors:
            report.update(status='failed', cleanup_errors=cleanup_errors)
        report['server_log_sha256'] = {data.name: digest(path) for data, path in logs.items()}
        (args.reports / 'physical-replica-commands.json').write_text(json.dumps(command_log, indent=2) + '\n')
        report['command_log_sha256'] = digest(args.reports / 'physical-replica-commands.json')
        (args.reports / 'physical-replica-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if cleanup_errors and 'error' not in report:
            raise RuntimeError('Physical replica fixture cleanup failed')


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run an exact real psycopg client against disposable TLS/SCRAM DUGRES.

The client uses published, hash-locked pure-Python wheels and the selected
PostgreSQL installation's libpq. This is client runtime evidence, not a claim
that these wheels were built from source, or that JDBC/.NET have been tested.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from uuid import UUID


PROJECT = Path(__file__).resolve().parents[1]
LOCK_PATH = PROJECT / 'test/clients/psycopg-wheels.lock.json'
PREPARATION_TOOL = PROJECT / 'tools/build-psycopg-test.py'
_spec = importlib.util.spec_from_file_location('dugres_psycopg_test_inputs', PREPARATION_TOOL)
_inputs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_inputs)
CLIENT_PACKAGES = _inputs.load_lock(LOCK_PATH)['packages']


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def client_inputs(root, acquire):
    _inputs.prepare_inputs(root, LOCK_PATH, acquire=acquire)
    site = root / 'site-packages'
    sys.path.insert(0, str(site))
    import psycopg
    import typing_extensions
    if Path(psycopg.__file__).resolve().parent.parent != site.resolve() or psycopg.__version__ != CLIENT_PACKAGES[0]['version']:
        raise RuntimeError('A different psycopg runtime was imported')
    if importlib.metadata.version('typing_extensions') != CLIENT_PACKAGES[1]['version']:
        raise RuntimeError('A different typing_extensions runtime was imported')
    if Path(typing_extensions.__file__).resolve().parent != site.resolve():
        raise RuntimeError('A different typing_extensions module was imported')
    return psycopg


def canonical(value):
    if isinstance(value, (Decimal, date, datetime, UUID)):
        return [type(value).__name__, str(value)]
    if isinstance(value, bytes):
        return ['bytes', value.hex()]
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return ['float', str(value)]
    if isinstance(value, (list, tuple)):
        return [canonical(item) for item in value]
    if isinstance(value, dict):
        return {key: canonical(item) for key, item in sorted(value.items())}
    return value


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--vexd', type=Path, default=Path('/dev/shm/dugres-velox-build/build/src/vexd/vexd'))
    parser.add_argument('--client-root', type=Path, default=Path(os.environ.get('DUGRES_IMAGE_CLIENT_TEST_ROOT', '/dev/shm/dugres-full-native/clients')) / 'psycopg')
    parser.add_argument('--acquire-client', action='store_true', help='Explicit standalone preparation only; automated regressions require prebuilt offline inputs')
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-psycopg-tests'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--port', type=int, default=55467)
    args = parser.parse_args()
    if os.geteuid() == 0 or not args.work_root.is_absolute() or not 1024 <= args.port <= 65535:
        raise RuntimeError('Use an unprivileged OS user, an absolute private work root and an unprivileged port')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', args.port))
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    data, sock = work / 'data', work / 'socket'
    sock.mkdir(mode=0o700)
    if len(os.fsencode(sock / ('.s.PGSQL.' + str(args.port)))) > 107:
        raise RuntimeError('Use a shorter private work root for PostgreSQL Unix sockets')
    secret = secrets.token_hex(32)
    key = work / 'segment.key'
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    log = work / 'postgres.log'
    extension = args.pg_prefix / 'lib/postgresql/dugres.so'
    before_hash = sha256(extension)
    before_engine = sha256(args.vexd)
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith('PG'):
            environment.pop(name)
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
        'scope': 'Actual locked psycopg pure-Python client/libpq, TLS/SCRAM, heap/colstore and one scoped real Velox query; not full driver, JDBC/.NET, Docker or source-build acceptance',
        'client_packages': CLIENT_PACKAGES, 'client_source_built': False,
        'client_lock_sha256': sha256(LOCK_PATH), 'client_preparation_tool_sha256': sha256(PREPARATION_TOOL),
        'extension_sha256': before_hash, 'vexd_sha256': before_engine,
        'postgres_binary_sha256': sha256(args.pg_prefix / 'bin/postgres'), 'libpq_sha256': sha256(args.pg_prefix / 'lib/libpq.so'),
        'harness_sha256': sha256(__file__), 'checks': {}, 'docker_image_verified': False}
    output, connections = [], []
    engine = None
    engine_log = None
    started = False

    def redact(text):
        return text.replace(secret + '-wrong', '<redacted>').replace(secret, '<redacted>')

    def command(arguments, *, text=None, timeout=60):
        result = subprocess.run([str(value) for value in arguments], input=text, env=environment,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        output.append(redact(result.stdout))
        if result.returncode:
            raise RuntimeError(Path(str(arguments[0])).name + ' failed: ' + redact(result.stdout[-2400:]))
        return result.stdout.strip()

    def sql(statement, database='postgres'):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-qAt', '-v', 'ON_ERROR_STOP=1',
            '-h', sock, '-p', args.port, '-U', 'postgres', '-d', database], text=statement)

    def pg_start():
        if sha256(extension) != before_hash:
            raise RuntimeError('Extension changed before PostgreSQL launch')
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', log, '-w', 'start'])

    def custom(plan):
        if plan.get('Custom Plan Provider') == 'DugresAggregate':
            return plan
        for child in plan.get('Plans', []):
            found = custom(child)
            if found:
                return found
        return None

    try:
        # A fresh cache prefix prevents unrelated pre-existing bytecode from
        # substituting for the wheel source bytes verified immediately below.
        sys.pycache_prefix = str(work / 'pycache')
        psycopg = client_inputs(args.client_root, args.acquire_client)
        from psycopg.types.json import Jsonb
        report['client_prepared_inputs_sha256'] = sha256(args.client_root / _inputs.MANIFEST)
        if psycopg.pq.__impl__ != 'python' or psycopg.pq.version() != 180007:
            raise RuntimeError('The test requires the selected PostgreSQL18.7 libpq and pure-Python adapter')
        mapped_libpq = {Path(line.split()[-1]).resolve() for line in Path('/proc/self/maps').read_text().splitlines()
            if len(line.split()) >= 6 and 'libpq.so' in line.split()[-1]}
        if mapped_libpq != {(args.pg_prefix / 'lib/libpq.so').resolve()}:
            raise RuntimeError('The process did not load exactly the selected libpq')
        report.update(psycopg_version=psycopg.__version__, pq_implementation=psycopg.pq.__impl__, libpq_version=psycopg.pq.version())
        checks = report['checks']
        checks['exact_wheel_and_installed_bytes_verified'] = True
        report['postgres_version'] = command([args.pg_prefix / 'bin/postgres', '--version'])
        for name in ('ca', 'wrong-ca'):
            command(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
                '-subj', '/CN=DUGRES ' + name, '-keyout', work / (name + '.key'), '-out', work / (name + '.crt')])
        command(['openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=localhost',
            '-keyout', work / 'server.key', '-out', work / 'server.csr'])
        (work / 'server.ext').write_text('subjectAltName=DNS:localhost,IP:127.0.0.1\n'
            'basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n')
        command(['openssl', 'x509', '-req', '-in', work / 'server.csr', '-CA', work / 'ca.crt',
            '-CAkey', work / 'ca.key', '-CAcreateserial', '-days', '2', '-extfile', work / 'server.ext', '-out', work / 'server.crt'])
        for path in work.glob('*.key'):
            path.chmod(0o600)
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--auth-local=trust',
            '--auth-host=reject', '--encoding=UTF8', '--no-locale'])
        engine_log = (work / 'vexd.log').open('w')
        engine = subprocess.Popen([str(args.vexd), '--socket', str(work / 'vexd.sock'), '--memory-limit', '268435456'],
            env=environment, stdout=engine_log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        while not (work / 'vexd.sock').is_socket():
            if engine.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('Actual Velox daemon failed to start')
            time.sleep(.05)
        with (data / 'postgresql.conf').open('a') as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport={args.port}\nunix_socket_directories='{sock}'\n"
                f"ssl=on\nssl_cert_file='{work / 'server.crt'}'\nssl_key_file='{work / 'server.key'}'\n"
                "ssl_min_protocol_version='TLSv1.2'\nshared_preload_libraries='dugres'\ndugres.enabled=off\n"
                f"dugres.segment_key_file='{key}'\ndugres.socket_path='{work / 'vexd.sock'}'\n"
                "password_encryption='scram-sha-256'\nlog_statement=none\nlog_min_error_statement=panic\n"
                "timezone='UTC'\nlog_timezone='UTC'\ndatestyle='ISO, YMD'\n")
        (data / 'pg_hba.conf').write_text('local all postgres trust\nlocal all all reject\n'
            'hostssl psycopg_fixture psycopg_app 127.0.0.1/32 scram-sha-256\nhost all all 0.0.0.0/0 reject\n')
        pg_start()
        started = True
        sql("CREATE ROLE psycopg_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '" +
            secret + "'; CREATE DATABASE psycopg_fixture OWNER psycopg_app;")
        sql('CREATE EXTENSION dugres;', 'psycopg_fixture')
        assert sql("SELECT rolpassword LIKE 'SCRAM-SHA-256$%' AND NOT rolsuper FROM pg_authid WHERE rolname='psycopg_app'") == 't'
        parameters = dict(host='127.0.0.1', port=args.port, dbname='psycopg_fixture', user='psycopg_app',
            password=secret, sslmode='verify-full', sslrootcert=str(work / 'ca.crt'), connect_timeout=5,
            autocommit=True, prepare_threshold=2, application_name='dugres_psycopg_acceptance')

        def connect(**overrides):
            connection = psycopg.connect(**(parameters | overrides))
            connections.append(connection)
            return connection

        for change in ({'password': secret + '-wrong'}, {'sslrootcert': str(work / 'wrong-ca.crt')}, {'sslmode': 'disable'}):
            try:
                connection = connect(**change)
            except psycopg.OperationalError:
                pass
            else:
                connection.close()
                raise AssertionError('Negative TLS/SCRAM connection succeeded')
        connection = connect()
        observed_ssl = connection.execute('SELECT ssl,version FROM pg_stat_ssl WHERE pid=pg_backend_pid()').fetchone()
        assert observed_ssl[0] and observed_ssl[1] in ('TLSv1.2', 'TLSv1.3')
        assert connection.info.server_version == 180007
        checks['verified_tls_scram_and_wrong_password_ca_plaintext_rejection'] = True
        definition = '(id int PRIMARY KEY,s smallint,b bigint,n numeric(18,4),wide numeric,r real,f double precision,d date,ts timestamp,tz timestamptz,payload text,raw bytea,u uuid,flag boolean,a integer[],j jsonb)'
        for table, method in [('psycopg_heap', 'heap'), ('psycopg_colstore', 'colstore')]:
            connection.execute('CREATE TABLE ' + table + definition + ' USING ' + method)
        identity = UUID('12345678-1234-5678-9abc-def012345678')
        rows = [
            (1, -32768, -9223372036854775808, Decimal('-99999999999999.9999'), Decimal('-1E+80'),
             1.5, -2.125, date(1969, 12, 31), datetime(2000, 1, 1, 12, 34, 56, 789012),
             datetime(2000, 1, 1, 12, 34, 56, 789012, tzinfo=timezone(timedelta(hours=5, minutes=30))),
             'quote\' slash\\ snowman \u2603 music \U0001d11e', b'\x00\x01\x7f\x80\xff', identity, True, [1, None, -2], Jsonb({'label': 'unicode \u03bb', 'number': 7, 'null': None})),
            (2, 32767, 9223372036854775807, Decimal('12345678901234.1250'), Decimal('NaN'),
             float('inf'), float('nan'), date(2400, 2, 29), datetime(1969, 12, 31, 23, 59, 59),
             datetime(1969, 12, 31, 23, 59, 59, tzinfo=timezone.utc), '', b'', identity, False, [], Jsonb([])),
            (3,) + (None,) * 15,
            (4, 0, 0, Decimal('0.0000'), Decimal('Infinity'), -0.0, float('-inf'), date(2000, 1, 1),
             datetime(2400, 2, 29), datetime(2400, 2, 29, tzinfo=timezone.utc), 'long-' * 8192,
             bytes(range(256)) * 40, identity, None, [0], Jsonb({'nested': [1, 2, 3]})),
        ]
        statement = 'INSERT INTO {table} VALUES(' + ','.join(['%s'] * 16) + ')'
        for table in ('psycopg_heap', 'psycopg_colstore'):
            with connection.cursor() as cursor:
                cursor.executemany(statement.format(table=table), rows)
        results = {}
        for table in ('psycopg_heap', 'psycopg_colstore'):
            for binary in (False, True):
                result = connection.execute('SELECT * FROM ' + table + ' ORDER BY id', binary=binary).fetchall()
                results[table + '_' + str(binary)] = canonical(result)
                assert isinstance(result[0][3], Decimal) and isinstance(result[0][7], date)
                assert result[0][:11] == rows[0][:11]
                assert result[1][:4] == rows[1][:4]
                assert str(result[1][4]) == 'NaN' and math.isinf(result[1][5]) and math.isnan(result[1][6])
                assert result[2] == rows[2]
                assert str(result[3][4]) == 'Infinity' and result[3][6] == float('-inf')
                assert isinstance(result[0][8], datetime) and result[0][9].tzinfo is not None
                assert isinstance(result[0][11], bytes) and result[0][11] == rows[0][11]
                assert isinstance(result[0][12], UUID) and result[0][14] == [1, None, -2]
                assert result[0][15] == {'label': 'unicode \u03bb', 'number': 7, 'null': None}
                assert result[3][10] == rows[3][10] and result[3][11] == rows[3][11]
        assert all(value == next(iter(results.values())) for value in results.values())
        report['typed_result_sha256'] = hashlib.sha256(json.dumps(next(iter(results.values())), sort_keys=True).encode()).hexdigest()
        checks['text_binary_typed_bounds_null_unicode_toast_and_special_numeric_results'] = True
        for binary in (False, True):
            for table in ('psycopg_heap', 'psycopg_colstore'):
                for iteration in range(3):
                    value = connection.execute('SELECT n,payload FROM ' + table + ' WHERE id=%s', (1,), binary=binary, prepare=True).fetchone()
                    assert value == (rows[0][3], rows[0][10])
        assert connection.execute('SELECT count(*) FROM pg_prepared_statements').fetchone()[0] > 0
        checks['actual_server_prepared_parameter_queries_text_and_binary'] = True
        for table in ('psycopg_heap', 'psycopg_colstore'):
            for binary, begin in ((False, 1000), (True, 2000)):
                suffix = ' (FORMAT BINARY)' if binary else ''
                with connection.cursor().copy('COPY ' + table + '(id,b,n,payload) FROM STDIN' + suffix) as copy:
                    if binary:
                        copy.set_types(['int4', 'int8', 'numeric', 'text'])
                    for i in range(begin, begin + 256):
                        copy.write_row((i, i * -7, Decimal(i).scaleb(-4), 'copy-' + str(i)))
                with connection.cursor().copy('COPY (SELECT id,b,n,payload FROM ' + table +
                        f' WHERE id BETWEEN {begin} AND {begin + 255} ORDER BY id) TO STDOUT' + suffix) as copy:
                    copy.set_types(['int4', 'int8', 'numeric', 'text'])
                    returned = list(copy.rows())
                assert returned == [(i, i * -7, Decimal(i).scaleb(-4), 'copy-' + str(i)) for i in range(begin, begin + 256)]
        checks['text_and_binary_copy_in_and_out_with_exact_types'] = True
        try:
            with connection.transaction():
                for table in ('psycopg_heap', 'psycopg_colstore'):
                    connection.execute('INSERT INTO ' + table + '(id,payload) VALUES(8000,%s)', ('rollback',))
                raise ValueError('intentional application rollback')
        except ValueError:
            pass
        with connection.transaction():
            for table in ('psycopg_heap', 'psycopg_colstore'):
                connection.execute('INSERT INTO ' + table + '(id,payload) VALUES(9000,%s)', ('committed',))
            try:
                with connection.transaction():
                    connection.execute("UPDATE psycopg_colstore SET payload='savepoint-rollback' WHERE id=1")
                    connection.execute('INSERT INTO psycopg_colstore(id) VALUES(1)')
            except psycopg.errors.UniqueViolation as error:
                assert error.sqlstate == '23505'
            assert connection.execute('SELECT payload FROM psycopg_colstore WHERE id=1').fetchone()[0] == rows[0][10]
        assert connection.execute('SELECT count(*) FROM psycopg_colstore WHERE id=8000').fetchone()[0] == 0
        checks['transaction_rollback_nested_savepoint_error_and_commit'] = True
        with connection.transaction():
            with connection.cursor(name='dugres_psycopg_cursor', binary=True, scrollable=True) as cursor:
                cursor.itersize = 17
                cursor.execute('SELECT id,b,payload FROM psycopg_colstore ORDER BY id')
                first = cursor.fetchmany(31)
                cursor.scroll(0, mode='absolute')
                assert cursor.fetchmany(31) == first
                cursor.scroll(0, mode='absolute')
                all_rows = list(cursor)
            expected = connection.execute('SELECT id,b,payload FROM psycopg_heap ORDER BY id', binary=True).fetchall()
            assert all_rows == expected and len(all_rows) == 517
        checks['named_binary_cursor_chunking_scroll_and_heap_equality'] = True
        for query, state in [('SELECT 1/0', '22012'), ('SELECT * FROM table_that_does_not_exist', '42P01')]:
            try:
                connection.execute(query)
            except psycopg.Error as error:
                assert error.sqlstate == state
            else:
                raise AssertionError('Expected SQL error was not raised')
            assert connection.execute('SELECT 1').fetchone() == (1,)
        checks['sqlstate_error_mapping_and_following_command_recovery'] = True
        connection.execute('SET statement_timeout=100')
        try:
            connection.execute('SELECT pg_sleep(1)')
        except psycopg.errors.QueryCanceled as error:
            assert error.sqlstate == '57014'
        else:
            raise AssertionError('Server timeout did not interrupt the query')
        connection.execute('SET statement_timeout=0')
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(connection.execute, 'SELECT pg_sleep(30)')
            deadline = time.monotonic() + 5
            while sql(f"SELECT state='active' AND query='SELECT pg_sleep(30)' FROM pg_stat_activity WHERE pid={connection.info.backend_pid}") != 't':
                if time.monotonic() >= deadline:
                    raise RuntimeError('Cancellation target did not reach its active query')
                time.sleep(.02)
            connection.cancel_safe(timeout=5)
            try:
                future.result(timeout=10)
            except psycopg.errors.QueryCanceled as error:
                assert error.sqlstate == '57014'
            else:
                raise AssertionError('Client cancellation did not interrupt the query')
        assert connection.execute('SELECT 1').fetchone() == (1,)
        checks['server_timeout_and_actual_client_cancel_recover_connection'] = True
        connection.execute('SET max_parallel_workers_per_gather=0; SET enable_indexscan=off; SET enable_indexonlyscan=off; SET enable_bitmapscan=off')
        aggregate = 'SELECT count(*),sum(b),avg(b),min(b),max(b) FROM psycopg_colstore WHERE id BETWEEN 1000 AND 1255'
        baseline = connection.execute(aggregate).fetchone()
        connection.execute('SET dugres.enabled=on')
        assert connection.execute(aggregate, binary=True).fetchone() == baseline
        plan = connection.execute('EXPLAIN (ANALYZE,FORMAT JSON) ' + aggregate).fetchone()[0][0]['Plan']
        accelerated = custom(plan)
        assert accelerated and accelerated['DUGRES Path'].startswith('engine:'), plan
        assert accelerated['DUGRES Input Rows'] == 256
        report['actual_engine_plan'] = plan
        checks['real_velox_integer_aggregate_matches_native_typed_result'] = True
        connection.execute('SET dugres.enabled=off')
        assert sql("SELECT count(*) FROM ((TABLE psycopg_heap EXCEPT ALL TABLE psycopg_colstore) UNION ALL "
            "(TABLE psycopg_colstore EXCEPT ALL TABLE psycopg_heap)) d", 'psycopg_fixture') == '0'
        assert sql("SELECT bool_and((dugres_segment_info(anchor)->>'encrypted')::boolean) FROM dugres_internal.segments "
            "WHERE table_oid='psycopg_colstore'::regclass", 'psycopg_fixture') == 't'
        checks['final_heap_column_equality_and_actual_encrypted_segments'] = True
        for current in connections:
            current.close()
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        started = False
        pg_start()
        started = True
        connection = connect()
        persisted = connection.execute('SELECT * FROM psycopg_colstore ORDER BY id', binary=True).fetchall()
        assert len(persisted) == 517
        assert canonical(persisted[:4]) == next(iter(results.values()))
        assert sql("SELECT count(*) FROM ((TABLE psycopg_heap EXCEPT ALL TABLE psycopg_colstore) UNION ALL "
            "(TABLE psycopg_colstore EXCEPT ALL TABLE psycopg_heap)) d", 'psycopg_fixture') == '0'
        checks['actual_restart_encrypted_persistence_and_typed_client_reconnect'] = True
        if sha256(extension) != before_hash or sha256(args.vexd) != before_engine or sha256(__file__) != report['harness_sha256']:
            raise RuntimeError('A loaded native input or client harness changed during acceptance')
        report['extension_sha256_after_test'] = sha256(extension)
        checks['stable_native_and_harness_input_hashes'] = True
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        for current in connections:
            current.close()
        stopped = True
        if started:
            result = subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            stopped = result.returncode == 0
        if engine is not None:
            engine.terminate()
            try:
                engine.wait(timeout=10)
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait(timeout=10)
                stopped = False
        if engine_log is not None:
            engine_log.close()
        report['disposable_server_stopped'] = stopped
        if not stopped:
            report.update(status='failed', cleanup_error='Disposable service did not stop normally; its private directory was retained')
        if log.exists():
            (args.reports / 'psycopg-postgres.log').write_text(redact(log.read_text(errors='replace')))
        if (work / 'vexd.log').exists():
            (args.reports / 'psycopg-vexd.log').write_text(redact((work / 'vexd.log').read_text(errors='replace')))
        (args.reports / 'psycopg-test.log').write_text('\n'.join(output))
        (args.reports / 'psycopg-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if stopped:
            shutil.rmtree(work)
    if report['status'] != 'passed':
        raise RuntimeError(report.get('cleanup_error', 'Psycopg acceptance did not pass'))
    print('PASS: actual locked psycopg, TLS/SCRAM, text/binary types and COPY, transactions, cancellation, Velox and encrypted restart')


if __name__ == '__main__':
    main()

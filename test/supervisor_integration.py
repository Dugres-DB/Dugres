#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the real supervisor, PostgreSQL, and Velox using private test data."""
from datetime import datetime, timezone
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import shlex
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time

import pg8000.native


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def error_code(error):
    value = error.args[0] if error.args else None
    return value.get('C') if isinstance(value, dict) else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--engine-bin', type=Path, default=Path('/dev/shm/dugres-velox-build/build/src/vexd/vexd'))
    parser.add_argument('--engine-proof', type=Path,
                        help='Optional explicit build report whose daemon SHA-256 must match')
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-supervisor-tests'))
    parser.add_argument('--reports', type=Path, default=Path(__file__).resolve().parents[1] / 'reports/components')
    parser.add_argument('--port', type=int, default=55446)
    args = parser.parse_args()
    require(os.geteuid() != 0, 'Run the supervisor acceptance test as a non-root user')
    require(args.engine_bin.is_file(), 'The real, linked Velox daemon must be restored first')
    project = Path(__file__).resolve().parents[1]
    engine_sha = hashlib.sha256(args.engine_bin.read_bytes()).hexdigest()
    if args.engine_proof is not None:
        proof = json.loads(args.engine_proof.read_text())
        require(engine_sha == proof['daemon_sha256'], 'The daemon differs from the explicitly supplied build proof')
        proof_scope = 'explicit build report SHA-256 and actual runtime Velox health'
    else:
        self_test = subprocess.run([str(args.engine_bin), '--self-test'], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=30)
        require(self_test.returncode == 0, 'The supplied query engine failed its actual self-test')
        proof_scope = 'actual engine self-test and runtime Velox health; no prior build report supplied'
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(('127.0.0.1', args.port))
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    data, run = work / 'data', work / 'run'
    application_file, monitor_file = work / 'application.secret', work / 'monitor.secret'
    key_file, certificate_file = work / 'server.key', work / 'server.crt'
    segment_file = work / 'segment.key'
    segment_key = secrets.token_bytes(32)
    segment_file.write_bytes(segment_key)
    segment_file.chmod(0o444)
    application_password, monitor_password, rotated_password = [secrets.token_hex(32) for _ in range(3)]
    sensitive = [application_password, monitor_password, rotated_password, segment_key.hex()]
    for path, value in ((application_file, application_password), (monitor_file, monitor_password)):
        path.write_text(value)
        path.chmod(0o600)
    environment = os.environ.copy()
    for name in list(environment):
        if name.startswith(('DUGRES_', 'PG')):
            environment.pop(name)
    admin = getpass.getuser()
    environment.update(
        PGDATA=str(data), PGPORT=str(args.port),
        DUGRES_ADMIN_USER=admin,
        DUGRES_CONFIG_FILE=str(project / 'deploy/postgresql.conf.template'),
        DUGRES_ENGINE_BIN=str(args.engine_bin),
        DUGRES_SOCKET=str(run / 'vexd.sock'),
        DUGRES_MEMORY_LIMIT=str(128 * 1024 * 1024),
        DUGRES_LISTEN_BACKLOG='3',
        DUGRES_ARCHIVE_DIR=str(work / 'archive'),
        DUGRES_SPILL_DIR=str(work / 'spill'),
        DUGRES_SPILL_LIMIT=str(16 * 1024 * 1024),
        DUGRES_FLIGHT_ENABLED='0',
        DUGRES_PASSWORD_FILE=str(application_file),
        DUGRES_MONITOR_PASSWORD_FILE=str(monitor_file),
        DUGRES_TLS_CERT_FILE=str(certificate_file),
        DUGRES_TLS_KEY_FILE=str(key_file),
        DUGRES_TLS_CA_FILE=str(certificate_file),
        DUGRES_SEGMENT_KEY_FILE=str(segment_file),
    )
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', '')
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    report = {
        'recorded_at': datetime.now(timezone.utc).isoformat(),
        'status': 'failed',
        'scope': 'real native supervisor and database acceptance; no complete Docker image claim',
        'daemon_sha256': engine_sha,
        'engine_proof_supplied': args.engine_proof is not None,
        'engine_proof_scope': proof_scope,
        'supervisor_sha256': hashlib.sha256((project / 'tools/supervise.py').read_bytes()).hexdigest(),
        'template_sha256': hashlib.sha256((project / 'deploy/postgresql.conf.template').read_bytes()).hexdigest(),
        'checks': {},
    }
    output = []
    process = None
    logfile = None
    connections = []
    server_log = work / 'supervisor.log'

    def redact(text):
        for value in sensitive:
            text = text.replace(value, '<redacted>')
        return text

    def command(arguments, *, check=True, private=False, timeout=45):
        result = subprocess.run([str(value) for value in arguments], env=environment,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        if not private:
            output.append(redact(result.stdout))
        if check and result.returncode:
            detail = 'private query output suppressed' if private else redact(result.stdout[-2500:])
            raise RuntimeError(f'{Path(str(arguments[0])).name} failed ({result.returncode}): {detail}')
        return result

    def sql(statement, *, private=False):
        result = subprocess.run(
            [str(args.pg_prefix / 'bin/psql'), '-X', '--no-password', '-v', 'ON_ERROR_STOP=1',
             '-h', str(run), '-p', str(args.port), '-U', admin, '-d', 'dugres', '-Atq'],
            input=statement, env=environment, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=15)
        if not private:
            output.append(redact(result.stdout))
        if result.returncode:
            raise RuntimeError('private administrative SQL failed' if private else redact(result.stdout[-2500:]))
        return result.stdout.strip()

    def health():
        result = subprocess.run([sys.executable, str(project / 'tools/dugres-ctl'), 'health'],
                                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        return result.returncode == 0

    def wait_healthy(timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError('Supervisor exited during startup: ' + redact(server_log.read_text(errors='replace')[-5000:]))
            try:
                if health():
                    return
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.1)
        raise RuntimeError('The actual PostgreSQL/Velox health check did not become ready')

    def start(*, expect_failure=False):
        nonlocal process, logfile
        logfile = server_log.open('a', encoding='utf-8')
        process = subprocess.Popen([sys.executable, str(project / 'tools/supervise.py')],
                                   env=environment, stdout=logfile, stderr=subprocess.STDOUT)
        if expect_failure:
            require(process.wait(timeout=45) != 0, 'The supervisor accepted an unexpectedly privileged monitoring role')
            logfile.close()
            logfile = None
        else:
            wait_healthy()

    def close_connections():
        while connections:
            connection = connections.pop()
            try:
                connection.close()
            except Exception:
                pass

    def stop():
        nonlocal logfile
        close_connections()
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=45)
        if logfile is not None:
            logfile.close()
            logfile = None

    def connect(user, password, *, tls=True):
        connection = pg8000.native.Connection(user=user, password=password, database='dugres',
            host='127.0.0.1', port=args.port, timeout=10,
            ssl_context=ssl.create_default_context(cafile=str(certificate_file)) if tls else False)
        connections.append(connection)
        return connection

    def reject_connection(user, password, *, tls=True, expected_code=None):
        try:
            connection = connect(user, password, tls=tls)
        except Exception as error:
            if expected_code:
                require(error_code(error) == expected_code, 'Connection failed for an unexpected reason')
            return
        connection.close()
        raise AssertionError('The database accepted a connection that must be rejected')

    def engine_pid():
        require(process.poll() is None, 'The supervisor stopped before the engine recovery check')
        # Some container /proc mounts omit task/*/children. ps selects only
        # direct children, then uid and executable checks establish ownership.
        children = subprocess.run(['ps', '-o', 'pid=', '--ppid', str(process.pid)],
                                  text=True, stdout=subprocess.PIPE, check=False).stdout.split()
        matches = []
        for child in children:
            path = Path('/proc') / child
            try:
                arguments = (path / 'cmdline').read_bytes().split(b'\0')
                if path.stat().st_uid == os.geteuid() and arguments[0] == str(args.engine_bin).encode():
                    require(b'--listen-backlog' in arguments and
                            arguments[arguments.index(b'--listen-backlog') + 1] == b'3',
                            'The actual supervised daemon lacks the configured listen backlog')
                    matches.append(int(child))
            except FileNotFoundError:
                continue
        require(len(matches) == 1, 'The supervisor does not own exactly one real Velox daemon')
        return matches[0]

    def check_audited_ddl(label):
        require(app.run('SHOW pgaudit.log') == [['write,ddl']], 'The fixture did not use the product auditing configuration')
        # The AM handler can run after pgaudit wraps DUGRES's object hook.
        # Repeated DDL must preserve that hook chain and its safety checks.
        for index in range(3):
            table = f'supervisor_hook_{label}_{index}'
            app.run(f'CREATE TABLE {table}(payload text) USING colstore')
            app.run(f"INSERT INTO {table} VALUES ('preserved')")
            try:
                app.run(f'ALTER TABLE {table} ALTER COLUMN payload TYPE varchar')
            except Exception as error:
                require(error_code(error) == '0A000', 'The colstore type guard failed for an unexpected reason')
            else:
                raise AssertionError('The colstore accepted an unsupported type change')
            require(app.run(f'SELECT payload FROM {table}') == [['preserved']], 'Rejected DDL changed stored rows')
            app.run(f'DROP TABLE {table}')
        report['checks'][f'audited_colstore_ddl_and_type_guard_{label}'] = True

    def check_monitor_guard(label, setup, preserved, cleanup):
        sql(setup)
        before = sql("SELECT rolpassword FROM pg_authid WHERE rolname='dugres_monitor'", private=True)
        stop()
        start(expect_failure=True)
        require('database role initialization failed; password output was suppressed' in server_log.read_text(),
                'The role guard did not report the refused bootstrap')
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / 'guard-check.log', '-w', 'start',
                 '-o', shlex.join(['-k', str(run), '-p', str(args.port), '-c', 'listen_addresses=',
                                   '-c', 'config_file=' + environment['DUGRES_CONFIG_FILE'],
                                   '-c', 'dugres.archive_dir=' + str(work / 'archive'),
                                   '-c', 'pg_partman_bgw.role=' + admin])])
        after = sql("SELECT rolpassword FROM pg_authid WHERE rolname='dugres_monitor'", private=True)
        require(before == after, 'The rejected monitoring role had its password modified')
        require(sql(preserved) == 't', 'The guard silently changed existing monitoring rights or ownership')
        sql(cleanup)
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        start()
        connect('dugres_monitor', rotated_password).run('SELECT count(*) FROM pg_stat_database')
        report['checks'][label] = True

    def check_existing_extension_migration():
        marker = data / '.dugres-runtime-extensions'
        expected_marker = b'DUGRES runtime extensions initialized\n'
        require(marker.read_bytes() == expected_marker, 'Fresh initialization omitted its runtime extension marker')
        password_before = sql("SELECT rolpassword FROM pg_authid WHERE rolname='dugres'", private=True)
        sql('DROP EXTENSION vector; DROP EXTENSION hypopg;')
        require(sql("SELECT count(*) FROM pg_extension WHERE extname IN ('vector','hypopg')") == '0',
                'The legacy-volume fixture did not remove its selected extensions')
        stop()
        marker.unlink()
        # Only the missing extension marker may trigger this bootstrap. In
        # particular, restarting old data must not read or reset its password.
        optional = ('DUGRES_PASSWORD_FILE', 'DUGRES_MONITOR_PASSWORD_FILE', 'DUGRES_TLS_CERT_FILE',
                    'DUGRES_TLS_KEY_FILE', 'DUGRES_TLS_CA_FILE')
        saved = {name: environment.pop(name) for name in optional if name in environment}
        try:
            start()
            require(sql("SELECT count(*) FROM pg_extension WHERE extname IN "
                        "('dugres','pg_stat_statements','pgaudit','vector','hypopg','pg_cron','pg_partman')") == '7',
                    'Existing compatible data did not receive its runtime extensions')
            require(sql("SELECT has_schema_privilege('dugres','cron','USAGE')") == 't',
                    'The extension migration omitted application cron schema permission')
            require(marker.read_bytes() == expected_marker, 'The successful extension migration omitted its marker')
            require(stat.S_IMODE(marker.stat().st_mode) == 0o600, 'The runtime extension marker is not private')
            require(sql("SELECT rolpassword FROM pg_authid WHERE rolname='dugres'", private=True) == password_before,
                    'Runtime extension migration reset the existing application password')
            require(sql('SELECT count(*),sum(value) FROM public.supervisor_rows') == '100|10100',
                    'Runtime extension migration changed stored column data')
            report['checks']['existing_runtime_extensions_migrated_without_optional_services'] = True
            before = marker.stat()
            extension_oids = sql('SELECT string_agg(oid::text,\',\' ORDER BY extname) FROM pg_extension')
            stop()
            start()
            after = marker.stat()
            require((before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns),
                    'An initialized boot rewrote the runtime extension marker')
            require(sql('SELECT string_agg(oid::text,\',\' ORDER BY extname) FROM pg_extension') == extension_oids,
                    'An initialized boot recreated existing extensions')
            require(sql("SELECT rolpassword FROM pg_authid WHERE rolname='dugres'", private=True) == password_before,
                    'The idempotent boot reset the application password')
            require(sql('SELECT count(*),sum(value) FROM public.supervisor_rows') == '100|10100',
                    'The idempotent boot changed stored column data')
            report['checks']['runtime_extension_migration_third_boot_idempotent'] = True
            stop()
            for invalid in (b'unexpected runtime marker\n', b''):
                marker.write_bytes(invalid)
                start(expect_failure=True)
                require(marker.read_bytes() == invalid, 'The supervisor overwrote an unexpected runtime extension marker')
                require('runtime extension marker has unexpected contents' in server_log.read_text(),
                        'The invalid runtime extension marker was not rejected explicitly')
            report['checks']['invalid_runtime_extension_marker_rejected_without_overwrite'] = True
            marker.write_bytes(expected_marker)
        finally:
            environment.update(saved)
        start()
        connect('dugres', application_password).run('SELECT count(*) FROM public.supervisor_rows')
        report['checks']['application_login_survives_runtime_extension_migration'] = True

    try:
        command(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                 '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost,DNS:db,IP:127.0.0.1',
                 '-keyout', key_file, '-out', certificate_file])
        # Simulate a read-only secret mount: the supervisor must publish a
        # private runtime copy rather than change the mounted file's mode.
        key_file.chmod(0o444)
        start()
        report['checks']['actual_supervisor_bootstrap_and_velox_health'] = True
        require(stat.S_IMODE(key_file.stat().st_mode) == 0o444, 'The mounted key permissions were changed')
        require(stat.S_IMODE((run / 'tls/server.key').stat().st_mode) == 0o600, 'The runtime PostgreSQL key is not private')
        require(stat.S_IMODE((run / 'tls').stat().st_mode) == 0o700, 'The runtime TLS directory is not private')
        report['checks']['private_runtime_tls_copy_without_mount_chmod'] = True
        runtime_segment = run / 'keys/segment.key'
        require(stat.S_IMODE(segment_file.stat().st_mode) == 0o444, 'The mounted segment key permissions were changed')
        require(runtime_segment.read_bytes() == segment_key, 'The runtime segment key differs from the mounted secret')
        require(stat.S_IMODE(runtime_segment.stat().st_mode) == 0o600, 'The runtime segment key is not private')
        require(runtime_segment.stat().st_uid == os.geteuid(), 'The runtime segment key has the wrong owner')
        require(stat.S_IMODE((run / 'keys').stat().st_mode) == 0o700, 'The runtime segment key directory is not private')
        report['checks']['private_runtime_segment_key_copy_without_mount_chmod'] = True

        app = connect('dugres', application_password)
        reject_connection('dugres', 'wrong-password-for-acceptance', expected_code='28P01')
        reject_connection('dugres', application_password, tls=False, expected_code='28000')
        report['checks'].update(verified_tls_scram_login=True, wrong_password_rejected=True, plaintext_tcp_rejected=True)
        check_audited_ddl('dugres_before_pgaudit')
        app.run('CREATE TABLE supervisor_rows(id bigint PRIMARY KEY, value bigint) USING colstore')
        app.run('INSERT INTO supervisor_rows SELECT i, i*2 FROM generate_series(1,100) i')
        require(sql("SELECT count(*) > 0 AND bool_and((dugres_segment_info(anchor)->>'encrypted')::boolean) "
                    "FROM (SELECT anchor FROM dugres_internal.segments WHERE table_oid='public.supervisor_rows'::regclass "
                    "UNION ALL SELECT payload FROM dugres_internal.delta_rows "
                    "WHERE table_oid='public.supervisor_rows'::regclass AND payload IS NOT NULL) encoded") == 't',
                'The actual colstore payloads were not encrypted with the configured segment key')
        report['checks']['actual_column_segments_encrypted'] = True
        require(app.run('SELECT sum(value), count(*) FROM supervisor_rows') == [[10100, 100]], 'Real column aggregate results differ')
        require(app.run("SELECT dugres_status()->>'last_verified_backend'") == [['Velox']], 'The SQL bridge did not verify Velox')
        require(any('Dugres' in row[0] for row in app.run('EXPLAIN SELECT sum(value), count(*) FROM supervisor_rows')),
                'The ordinary SQL aggregate did not use the DUGRES CustomScan')
        report['checks']['ordinary_sql_colstore_and_real_velox'] = True

        monitor = connect('dugres_monitor', monitor_password)
        require(monitor.run("SELECT pg_has_role(current_user, 'pg_monitor', 'USAGE')") == [[True]], 'The monitoring privileges are not inherited')
        require(monitor.run('SELECT count(*) FROM pg_stat_database')[0][0] > 0, 'Monitoring statistics are unavailable')
        try:
            monitor.run('SELECT * FROM public.supervisor_rows')
        except Exception as error:
            require(error_code(error) == '42501', 'Monitoring table access failed for an unexpected reason')
        else:
            raise AssertionError('The monitoring role can read application table data')
        require(sql("SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) FROM pg_roles WHERE rolname='dugres_monitor'") == 't', 'The monitor has administrative privileges')
        report['checks']['dedicated_monitor_statistics_without_application_data'] = True
        require(sql("SELECT count(*) FROM pg_extension WHERE extname IN ('dugres','pg_stat_statements','pgaudit','vector','hypopg','pg_cron','pg_partman')") == '7', 'Required runtime extensions did not initialize')
        report['checks']['seven_runtime_extensions_initialized'] = True

        app.run('CREATE TABLE supervisor_tick(id bigint GENERATED ALWAYS AS IDENTITY)')
        job = app.run('SELECT cron.schedule(:name, :schedule, :command)', name='supervisor_acceptance',
                      schedule='1 second', command='INSERT INTO public.supervisor_tick DEFAULT VALUES')[0][0]
        deadline = time.monotonic() + 15
        while app.run('SELECT count(*) FROM supervisor_tick')[0][0] == 0:
            require(time.monotonic() < deadline, 'The real cron background worker did not execute its scheduled insert')
            time.sleep(0.1)
        require(app.run('SELECT cron.unschedule(CAST(:job AS bigint))', job=job) == [[True]], 'The scheduled acceptance job was not removed')
        report['checks']['cron_background_job_executed_and_unscheduled'] = True

        old_pid = engine_pid()
        os.kill(old_pid, signal.SIGKILL)
        deadline = time.monotonic() + 15
        while True:
            try:
                replacement = engine_pid()
                if replacement != old_pid:
                    break
            except AssertionError:
                pass
            require(time.monotonic() < deadline, 'The supervisor did not restart its killed Velox child')
            time.sleep(0.1)
        wait_healthy(timeout=15)
        report['checks']['real_engine_crash_restart_and_health_recovery'] = True
        queries = sql('SELECT query FROM pg_stat_statements', private=True)
        require(not any(secret in queries for secret in sensitive), 'A bootstrap credential appeared in query statistics')
        report['checks']['bootstrap_credentials_absent_from_query_statistics'] = True
        sql('GRANT pg_monitor TO dugres_monitor WITH INHERIT FALSE')
        require(sql("SELECT NOT pg_has_role('dugres_monitor','pg_monitor','USAGE')") == 't',
                'The fixture did not establish the existing non-inheritable membership')
        stop()

        monitor_file.write_text(rotated_password)
        reverse_template = work / 'pgaudit-first.conf'
        contents = Path(environment['DUGRES_CONFIG_FILE']).read_text()
        original = "shared_preload_libraries = 'dugres,pg_stat_statements,pgaudit,pg_cron,pg_partman_bgw'"
        replacement = "shared_preload_libraries = 'pgaudit,pg_stat_statements,dugres,pg_cron,pg_partman_bgw'"
        require(contents.count(original) == 1, 'The fixture cannot identify the expected preload configuration')
        reverse_template.write_text(contents.replace(original, replacement))
        reverse_template.chmod(0o600)
        environment['DUGRES_CONFIG_FILE'] = str(reverse_template)
        report['reverse_preload_template_sha256'] = hashlib.sha256(reverse_template.read_bytes()).hexdigest()
        start()
        app = connect('dugres', application_password)
        require(app.run('SELECT count(*), sum(value) FROM supervisor_rows') == [[100, 10100]], 'The supervisor restart lost column data')
        check_audited_ddl('pgaudit_before_dugres')
        reject_connection('dugres_monitor', monitor_password, expected_code='28P01')
        rotated_monitor = connect('dugres_monitor', rotated_password)
        rotated_monitor.run('SELECT count(*) FROM pg_stat_database')
        require(rotated_monitor.run("SELECT pg_has_role(current_user,'pg_monitor','USAGE')") == [[True]],
                'Existing non-inheritable monitoring membership was not repaired')
        report['checks']['existing_monitor_membership_inheritance_restored'] = True
        report['checks'].update(restart_preserves_column_data=True, monitor_secret_rotation=True, application_password_survives_restart=True)
        require(sql("SELECT count(*) FROM pg_extension WHERE extname IN ('dugres','pg_stat_statements','pgaudit','vector','hypopg','pg_cron','pg_partman')") == '7', 'Runtime extensions changed across restart')
        check_monitor_guard('unexpected_monitor_privileges_rejected_without_role_changes',
            'GRANT pg_read_all_data TO dugres_monitor',
            "SELECT pg_has_role('dugres_monitor','pg_read_all_data','member')",
            'REVOKE pg_read_all_data FROM dugres_monitor')
        check_monitor_guard('monitor_membership_admin_option_rejected_without_role_changes',
            'GRANT pg_monitor TO dugres_monitor WITH ADMIN OPTION',
            "SELECT admin_option FROM pg_auth_members WHERE roleid = 'pg_monitor'::regrole "
            "AND member = 'dugres_monitor'::regrole",
            'REVOKE ADMIN OPTION FOR pg_monitor FROM dugres_monitor')
        check_monitor_guard('direct_monitor_table_grant_rejected_without_role_changes',
            'GRANT SELECT ON public.supervisor_rows TO dugres_monitor',
            "SELECT has_table_privilege('dugres_monitor','public.supervisor_rows','SELECT')",
            'REVOKE SELECT ON public.supervisor_rows FROM dugres_monitor')
        check_monitor_guard('monitor_object_ownership_rejected_without_role_changes',
            'CREATE TABLE public.supervisor_monitor_owned(id integer); '
            'ALTER TABLE public.supervisor_monitor_owned OWNER TO dugres_monitor',
            "SELECT relowner = (SELECT oid FROM pg_roles WHERE rolname='dugres_monitor') "
            "FROM pg_class WHERE oid='public.supervisor_monitor_owned'::regclass",
            'DROP TABLE public.supervisor_monitor_owned')
        check_monitor_guard('monitor_database_create_grant_rejected_without_role_changes',
            'GRANT CREATE ON DATABASE dugres TO dugres_monitor',
            "SELECT has_database_privilege('dugres_monitor','dugres','CREATE')",
            'REVOKE CREATE ON DATABASE dugres FROM dugres_monitor')
        check_existing_extension_migration()
        stop()
        logs = server_log.read_text(errors='replace')
        require(not any(secret in logs for secret in sensitive), 'A plaintext credential appeared in the supervisor log')
        require('BEGIN PRIVATE KEY' not in logs, 'Private TLS key bytes appeared in the supervisor log')
        report['checks']['no_plaintext_credentials_or_key_in_logs'] = True
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        if process is not None and process.poll() is None:
            try:
                report['failure_activity'] = json.loads(redact(sql("""SELECT coalesce(json_agg(row_to_json(a)), '[]')
                    FROM (SELECT pid, usename, backend_type, state, wait_event_type, wait_event,
                                 left(query, 300) AS query, pg_blocking_pids(pid) AS blockers
                          FROM pg_stat_activity WHERE pid <> pg_backend_pid()) a""", private=True)))
            except Exception as diagnostic_error:
                report['diagnostic_error'] = redact(str(diagnostic_error))
        raise
    finally:
        close_connections()
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=45)
            except subprocess.TimeoutExpired:
                command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'immediate', '-w', 'stop'], check=False)
                process.kill()
                process.wait(timeout=10)
        if logfile is not None:
            logfile.close()
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'immediate', '-w', 'stop'], check=False)
        stopped = command([args.pg_prefix / 'bin/pg_ctl', '-D', data, 'status'], check=False).returncode == 3
        report['disposable_postgresql_stopped'] = stopped
        if not stopped:
            report['status'] = 'failed'
            report['error'] = 'The disposable PostgreSQL server did not stop; private state was retained'
        if server_log.exists():
            (args.reports / 'supervisor-server.log').write_text(redact(server_log.read_text(errors='replace')))
        (args.reports / 'supervisor-test.log').write_text('\n'.join(output))
        (args.reports / 'supervisor-test.json').write_text(redact(json.dumps(report, indent=2)) + '\n')
        if stopped:
            shutil.rmtree(work)
    require(report['status'] == 'passed', report.get('error', 'Supervisor acceptance did not pass'))
    print('PASS: real supervisor bootstrap, TLS, SCRAM roles, Velox restart, cron, persistence, and monitoring safeguards')


if __name__ == '__main__':
    main()

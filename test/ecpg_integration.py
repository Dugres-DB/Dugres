#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run the actual ECPG C program against disposable heap and column tables."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--example-bin', type=Path, default=Path('/workspace/scratch/dugres-ecpg/embedded_sql'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-ecpg-tests'))
    parser.add_argument('--report-dir', type=Path, default=Path(__file__).resolve().parents[1] / 'reports/components')
    parser.add_argument('--client-suite', action='store_true', help='Also run the real Flight/CSV/Parquet suite using this SCRAM application role')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError('Run the disposable PostgreSQL test as the task user')
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    binary_sha256 = hashlib.sha256(args.example_bin.read_bytes()).hexdigest()
    build_manifest = args.report_dir / 'ecpg-build.json'
    build = json.loads(build_manifest.read_text())
    if build['binary_sha256'] != binary_sha256:
        raise RuntimeError('The example binary differs from its recorded source build')
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    data, sock = work / 'data', work / 'socket'
    sock.mkdir(mode=0o700)
    server_log = work / 'postgres.log'
    secret = secrets.token_hex(32)
    password_file, wrong_password_file = work / 'pgpass', work / 'wrong-pgpass'
    for path, password in ((password_file, secret), (wrong_password_file, 'invalid-test-secret')):
        path.write_text(f'*:*:ecpg_fixture:ecpg_app:{password}\n')
        path.chmod(0o600)
    environment = os.environ.copy()
    for name in ('PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS'):
        environment.pop(name, None)
    environment.update(PGHOST=str(sock), PGPORT='55443', PGUSER='postgres', PGDATABASE='postgres')
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'native ECPG/libecpg client acceptance; column AM with automatic Velox offloading disabled',
              'binary_sha256': binary_sha256, 'checks': {}}
    output_log = []
    started = False

    def redact(text):
        return text.replace(secret, '<redacted>')

    def command(arguments, *, env=None, input_text=None, check=True):
        result = subprocess.run([str(value) for value in arguments], env=env or environment,
                                input=input_text, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=60)
        output_log.append(redact(result.stdout))
        if check and result.returncode:
            raise RuntimeError(f'{Path(str(arguments[0])).name} failed ({result.returncode}): {redact(result.stdout[-2000:])}')
        return result

    def sql(statement, *, env=None):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-v', 'ON_ERROR_STOP=1', '-Atq'],
                       env=env, input_text=statement).stdout.strip()

    try:
        report['postgresql_version'] = command([args.pg_prefix / 'bin/postgres', '--version']).stdout.strip()
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--auth-local=trust',
                 '--auth-host=reject', '--encoding=UTF8', '--no-locale'])
        with (data / 'postgresql.conf').open('a') as config:
            config.write(f"\nlisten_addresses=''\nport=55443\nunix_socket_directories='{sock}'\n"
                         "shared_preload_libraries='dugres'\ndugres.enabled=off\n"
                         "password_encryption='scram-sha-256'\nlog_statement=none\n"
                         "log_min_error_statement=panic\ntimezone='UTC'\nlog_timezone='UTC'\n")
        hba = data / 'pg_hba.conf'
        hba.write_text('local ecpg_fixture ecpg_app scram-sha-256\n' + hba.read_text())
        started = True
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', server_log, '-w', 'start'])
        admin_environment = environment.copy()
        admin_environment['DUGRES_ECPG_TEST_PASSWORD'] = secret
        sql(r"""\getenv application_password DUGRES_ECPG_TEST_PASSWORD
CREATE ROLE ecpg_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'application_password';
CREATE DATABASE ecpg_fixture OWNER ecpg_app;
""", env=admin_environment)
        admin_environment.pop('DUGRES_ECPG_TEST_PASSWORD', None)
        fixture_admin = environment.copy()
        fixture_admin['PGDATABASE'] = 'ecpg_fixture'
        sql('CREATE EXTENSION dugres;', env=fixture_admin)
        if sql("SELECT rolpassword LIKE 'SCRAM-SHA-256$%' AND NOT rolsuper FROM pg_authid WHERE rolname='ecpg_app'") != 't':
            raise RuntimeError('The application role is not a non-superuser SCRAM role')
        application = environment.copy()
        application.update(PGUSER='ecpg_app', PGDATABASE='ecpg_fixture', PGPASSFILE=str(wrong_password_file))
        rejected = command([args.example_bin], env=application, check=False)
        if rejected.returncode == 0 or 'SQLSTATE 08001' not in rejected.stdout:
            raise RuntimeError('ECPG accepted an incorrect application password')
        if 'password authentication failed for user "ecpg_app"' not in server_log.read_text():
            raise RuntimeError('The PostgreSQL server did not confirm password rejection')
        report['checks']['scram_rejects_wrong_password'] = True
        application['PGPASSFILE'] = str(password_file)
        executed = command([args.example_bin], env=application)
        observed = json.loads(executed.stdout.strip())
        expected = {'status': 'passed', 'heap_rows': 3, 'column_rows': 3, 'null_rows_per_table': 1,
                    'sum_per_table': 2, 'int64_bounds': True, 'prepared_parameters': True,
                    'savepoint_rollback': True, 'transaction_rollback': True, 'column_access_method': 'colstore'}
        if observed != expected:
            raise RuntimeError('The real ECPG program returned incorrect acceptance results')
        if sql("SELECT count(*) FROM pg_class WHERE relname IN ('dugres_ecpg_heap','dugres_ecpg_column')", env=fixture_admin) != '0':
            raise RuntimeError('The ECPG example did not remove its own sample tables')
        report['checks'].update(real_preprocessor_and_compiler=True, libecpg_runtime=True,
                                scram_accepts_private_password_file=True, non_superuser_application=True,
                                prepared_parameters=True, exact_int64_bounds=True, null_indicators=True,
                                heap_and_column_cursor_results=True, actual_colstore_access_method=True,
                                savepoint_rollback=True, transaction_rollback=True, sample_tables_removed=True)
        report['observed'] = observed
        if args.client_suite:
            project = Path(__file__).resolve().parents[1]
            clients = application.copy()
            clients.update(PGPASSWORD=secret, DUGRES_CLIENT_INTEGRATION='1',
                           PYTHONPATH=str(project), PGSSLMODE='disable')
            result = command([sys.executable, '-m', 'unittest', 'discover',
                              '-s', project / 'test/clients', '-p', 'test_integration.py', '-v'], env=clients)
            if 'Ran 5 tests' not in result.stdout or 'skipped=' in result.stdout:
                raise RuntimeError('The real client suite did not execute all five cases')
            report['checks']['flight_csv_parquet_client_suite'] = True
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        if started:
            stopped = subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                                     env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            report['disposable_server_stopped'] = stopped.returncode == 0
        else:
            report['disposable_server_stopped'] = True
        if not report['disposable_server_stopped']:
            report['status'] = 'failed'
            report['error'] = 'Disposable PostgreSQL server did not stop; its private work directory was retained'
        build['runtime_verified'] = report['status'] == 'passed' and report['disposable_server_stopped']
        build['runtime_test_report'] = 'ecpg-test.json'
        build_manifest.write_text(json.dumps(build, indent=2) + '\n')
        if server_log.exists():
            (args.report_dir / 'ecpg-postgres.log').write_text(redact(server_log.read_text(errors='replace')))
        (args.report_dir / 'ecpg-test.log').write_text('\n'.join(output_log))
        (args.report_dir / 'ecpg-test.json').write_text(json.dumps(report, indent=2) + '\n')
        password_file.unlink(missing_ok=True)
        wrong_password_file.unlink(missing_ok=True)
        if report['disposable_server_stopped']:
            shutil.rmtree(work)
    if not report['disposable_server_stopped']:
        raise RuntimeError(report['error'])
    print('PASS: real ECPG parameters, SCRAM, heap/column cursors, NULLs, int64 bounds, and rollback')


if __name__ == '__main__':
    main()

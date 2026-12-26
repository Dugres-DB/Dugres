#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise companion launchers with real PgBouncer, exporter and pgBackRest."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import pg8000.native


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--pooler-bin', type=Path, default=Path('/workspace/scratch/dugres-pooler/bin/pgbouncer'))
    parser.add_argument('--exporter-bin', type=Path, default=Path('/workspace/scratch/dugres-exporter/bin/postgres_exporter'))
    parser.add_argument('--backup-bin', type=Path, default=Path('/workspace/scratch/dugres-backup/bin/pgbackrest'))
    parser.add_argument('--launcher', type=Path,
                        default=Path(__file__).resolve().parents[1] / 'tools/dugres-service.py')
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-service-tests'))
    parser.add_argument('--reports', type=Path, default=Path(__file__).resolve().parents[1] / 'reports/components')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError('Run the disposable integration test as the database user')
    for port in (55444, 56444, 19188):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', port))
    with socket.socket(socket.AF_INET6) as probe:
        probe.bind(('::1', 55444))
    launcher = args.launcher.resolve(strict=True)
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    data, sock, repo = [work / name for name in ('data', 'socket', 'repo')]
    sock.mkdir(mode=0o700)
    repo.mkdir(mode=0o700)
    app_password = secrets.token_urlsafe(32) + '"\\'
    monitor_password, web_password, cipher_password = [secrets.token_hex(32) for _ in range(3)]
    sensitive = [app_password, monitor_password, web_password, cipher_password]
    for name, value in [('application.password', app_password), ('monitor.password', monitor_password), ('web.password', web_password)]:
        path = work / name
        path.write_text(value + '\n')
        path.chmod(0o600)
    config = work / 'backup.conf'
    config.write_text(f'''[global]
repo1-path={repo}
repo1-retention-full=2
repo1-cipher-type=aes-256-cbc
repo1-cipher-pass={cipher_password}
log-level-console=info
log-level-file=off
lock-path={work}/backup-lock
spool-path={work}/backup-spool
archive-timeout=30
process-max=1
compress-type=zst
[dugres]
pg1-path={data}
pg1-socket-path={sock}
pg1-port=55444
pg1-user=postgres
''')
    config.chmod(0o600)
    environment = os.environ.copy()
    for name in ('PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS'):
        environment.pop(name, None)
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', '')
    environment.update(DUGRES_BACKUP_CONFIG_FILE=str(config), DUGRES_BACKUP_BIN=str(args.backup_bin),
                       DUGRES_SERVICE_STATE_DIR=str(work / 'backup-state'), PGBACKREST_REPO1_PATH='/unused-inherited-repository')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'real same-image launcher paths against a disposable native PostgreSQL cluster; no Docker build',
              'checks': {}, 'launcher_sha256': hashlib.sha256(launcher.read_bytes()).hexdigest(),
              'binary_sha256': {name: hashlib.sha256(path.read_bytes()).hexdigest()
                                for name, path in [('pooler', args.pooler_bin), ('exporter', args.exporter_bin), ('backup', args.backup_bin)]}}
    logs, processes, outputs, connections = [], [], [], []
    pg_started = False

    def redact(text):
        for value in sensitive:
            text = text.replace(value, '<redacted>')
        return text

    def command(arguments, *, env=None, text=None, check=True):
        result = subprocess.run([str(value) for value in arguments], env=env or environment, input=text,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        logs.append(redact(result.stdout))
        if check and result.returncode:
            raise RuntimeError(f'{Path(str(arguments[0])).name} failed ({result.returncode}): {redact(result.stdout[-2000:])}')
        return result

    def sql(statement, *, database='postgres', env=None):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-v', 'ON_ERROR_STOP=1',
                        '-h', sock, '-p', '55444', '-U', 'postgres', '-d', database, '-Atq'],
                       env=env, text=statement).stdout.strip()

    def service(name, env):
        output = (work / (name + '.log')).open('w')
        outputs.append(output)
        process = subprocess.Popen([sys.executable, str(launcher), name], env=env,
                                   stdout=output, stderr=subprocess.STDOUT)
        processes.append(process)
        return process

    def wait_port(process, port):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError('A launched companion exited before accepting connections')
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError('A launched companion did not accept connections')

    def fetch(password=None):
        request = urllib.request.Request('https://127.0.0.1:19188/metrics')
        if password is not None:
            request.add_header('Authorization', 'Basic ' + base64.b64encode(('metrics:' + password).encode()).decode())
        try:
            with urllib.request.urlopen(request, context=ssl.create_default_context(cafile=str(work / 'server.crt')), timeout=10) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def backup(*arguments):
        return command([sys.executable, launcher, 'backup', '--stanza=dugres', *arguments]).stdout.strip()

    try:
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--auth-local=trust',
                 '--auth-host=scram-sha-256', '--encoding=UTF8', '--no-locale'])
        archive_command = shlex.join([sys.executable, str(launcher), 'pgbackrest', '--stanza=dugres', 'archive-push']) + ' %p'
        with (data / 'postgresql.conf').open('a') as output:
            output.write(f"\nlisten_addresses='127.0.0.1,::1'\nport=55444\nunix_socket_directories='{sock}'\n"
                         "password_encryption='scram-sha-256'\nlog_statement=none\nlog_min_error_statement=panic\n"
                         "archive_mode=on\nwal_level=replica\ntimezone='UTC'\nlog_timezone='UTC'\n"
                         "archive_command='" + archive_command.replace("'", "''") + "'\n")
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / 'postgres.log', '-w', 'start'])
        pg_started = True
        bootstrap = environment.copy()
        bootstrap.update(DUGRES_TEST_APPLICATION_PASSWORD=app_password, DUGRES_TEST_MONITOR_PASSWORD=monitor_password)
        sql(r'''\getenv application_password DUGRES_TEST_APPLICATION_PASSWORD
\getenv monitor_password DUGRES_TEST_MONITOR_PASSWORD
CREATE ROLE dugres LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'application_password';
CREATE ROLE dugres_monitor LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'monitor_password';
GRANT pg_monitor TO dugres_monitor;
CREATE DATABASE dugres OWNER dugres;
''', env=bootstrap)
        bootstrap.clear()
        command(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                 '-keyout', work / 'server.key', '-out', work / 'server.crt', '-subj', '/CN=localhost',
                 '-addext', 'subjectAltName=IP:127.0.0.1,DNS:localhost'])
        (work / 'server.key').chmod(0o600)
        base = environment.copy()
        base.update(DUGRES_BACKEND_HOST='127.0.0.1', PGPORT='55444', PGDATABASE='dugres',
                    DUGRES_TLS_CERT_FILE=str(work / 'server.crt'), DUGRES_TLS_KEY_FILE=str(work / 'server.key'),
                    PGPASSWORD='inherited-password-must-not-survive', DATA_SOURCE_NAME='unused-inherited-datasource')
        pool = base.copy()
        pool.update(PGUSER='dugres', DUGRES_PASSWORD_FILE=str(work / 'application.password'),
                    DUGRES_SERVICE_STATE_DIR=str(work / 'pooler-state'), DUGRES_POOLER_BIN=str(args.pooler_bin),
                    DUGRES_POOLER_LISTEN_PORT='56444')
        pool_process = service('pooler', pool)
        wait_port(pool_process, 56444)
        context = ssl.create_default_context(cafile=str(work / 'server.crt'))
        app = pg8000.native.Connection(user='dugres', database='dugres', host='127.0.0.1', port=56444,
                                      password=app_password, ssl_context=context, timeout=10)
        connections.append(app)
        if app.run('SELECT current_user, rolsuper FROM pg_roles WHERE rolname=current_user') != [['dugres', False]]:
            raise RuntimeError('The pooler did not preserve the non-superuser application role')
        app.run('CREATE TABLE launcher_marker(id bigint PRIMARY KEY, value text)')
        app.run("INSERT INTO launcher_marker SELECT i, 'marker-'||i FROM generate_series(1,111) i")
        app.run('BEGIN')
        app.run("INSERT INTO launcher_marker VALUES(112,'rolled-back')")
        app.run('ROLLBACK')
        if app.run('SELECT count(*) FROM launcher_marker') != [[111]]:
            raise RuntimeError('Pooler transaction rollback changed committed row counts')
        prepared = app.prepare('SELECT :value::bigint + 1')
        for value in range(20):
            if prepared.run(value=value) != [[value + 1]]:
                raise RuntimeError('A named prepared statement returned incorrect results')
        prepared.close()
        for label, candidate_password, tls in [('wrong-password', 'invalid-test-password', context),
                                                ('plaintext', app_password, False)]:
            try:
                connection = pg8000.native.Connection(user='dugres', database='dugres', host='127.0.0.1',
                                                      port=56444, password=candidate_password, ssl_context=tls, timeout=5)
            except Exception:
                continue
            connection.close()
            raise RuntimeError('The pooler accepted a ' + label + ' connection')
        report['checks'].update(pooler_launcher_exec=True, pooler_scram_accept_reject=True,
                                pooler_tls_verified=True, pooler_plaintext_rejected=True,
                                transaction_rollback=True, named_prepared_statements=True)
        exporter = base.copy()
        exporter.update(DUGRES_SERVICE_STATE_DIR=str(work / 'exporter-state'), DUGRES_EXPORTER_BIN=str(args.exporter_bin),
                        DUGRES_MONITOR_PASSWORD_FILE=str(work / 'monitor.password'), DUGRES_EXPORTER_LISTEN_PORT='19188',
                        DUGRES_EXPORTER_WEB_PASSWORD_FILE=str(work / 'web.password'), DUGRES_BACKEND_HOST='::1%lo')
        export_process = service('exporter', exporter)
        wait_port(export_process, 19188)
        deadline = time.monotonic() + 30
        while True:
            status, body = fetch(web_password)
            if status == 200 and '\npg_up 1\n' in body:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('The exporter did not scrape the real database')
            time.sleep(0.1)
        if fetch()[0] != 401 or fetch('incorrect-test-password')[0] != 401:
            raise RuntimeError('Exporter HTTP authentication accepted missing or invalid credentials')
        if 'pg_stat_database_xact_commit{' not in body or 'datname="dugres"' not in body:
            raise RuntimeError('The exporter omitted actual PostgreSQL statistics')
        report['checks'].update(exporter_launcher_exec=True, exporter_tls_verified=True,
                                exporter_http_auth_accept_reject=True, actual_database_scrape=True,
                                exporter_scoped_ipv6_backend=True)
        for process in (pool_process, export_process):
            for filename in ('cmdline', 'environ'):
                contents = (Path('/proc') / str(process.pid) / filename).read_bytes()
                if any(value.encode() in contents for value in sensitive) or b'inherited-password-must-not-survive' in contents:
                    raise RuntimeError('A companion retained plaintext credentials in its arguments or environment')
        for directory in (work / 'pooler-state', work / 'exporter-state'):
            if stat.S_IMODE(directory.stat().st_mode) != 0o700:
                raise RuntimeError('A companion state directory is not private')
            for path in directory.iterdir():
                if path.is_file() and stat.S_IMODE(path.stat().st_mode) != 0o600:
                    raise RuntimeError('A rendered service file is not private')
        report['checks'].update(private_state_and_config_modes=True, no_plaintext_credentials_in_process_metadata=True)
        backup('stanza-create')
        backup('--type=full', '--start-fast', '--no-resume', 'backup')
        information = json.loads(backup('--output=json', 'info'))
        if not information[0]['backup'] or information[0]['cipher'] != 'aes-256-cbc':
            raise RuntimeError('The backup launcher did not create an actual encrypted repository backup')
        report['checks'].update(backup_launcher_exec=True, actual_encrypted_backup=True, inherited_backup_overrides_removed=True)
        report['backup_label'] = information[0]['backup'][-1]['label']
        invalid = pool.copy()
        invalid.pop('DUGRES_TLS_CERT_FILE')
        invalid.pop('DUGRES_TLS_KEY_FILE')
        invalid.update(DUGRES_POOLER_LISTEN_HOST='0.0.0.0', DUGRES_SERVICE_STATE_DIR=str(work / 'rejected-public'))
        rejected = command([sys.executable, launcher, 'pooler'], env=invalid, check=False)
        if rejected.returncode == 0 or 'require TLS' not in rejected.stdout:
            raise RuntimeError('The launcher accepted a public plaintext listener')
        invalid = pool.copy()
        invalid['DUGRES_BACKEND_HOST'] = '127.0.0.1\npassword=injection'
        if command([sys.executable, launcher, 'pooler'], env=invalid, check=False).returncode == 0:
            raise RuntimeError('The launcher accepted an INI injection')
        exposed = work / 'exposed-state'
        exposed.mkdir(mode=0o755)
        exposed.chmod(0o755)
        invalid = pool.copy()
        invalid['DUGRES_SERVICE_STATE_DIR'] = str(exposed)
        if command([sys.executable, launcher, 'pooler'], env=invalid, check=False).returncode == 0:
            raise RuntimeError('The launcher accepted a non-private state directory')
        if stat.S_IMODE(exposed.stat().st_mode) != 0o755:
            raise RuntimeError('The launcher changed permissions on a rejected existing directory')
        linked = work / 'linked-password'
        linked.symlink_to(work / 'application.password')
        invalid = pool.copy()
        invalid['DUGRES_PASSWORD_FILE'] = str(linked)
        if command([sys.executable, launcher, 'pooler'], env=invalid, check=False).returncode == 0:
            raise RuntimeError('The launcher followed a password-file symlink')
        padded = work / 'padded-monitor.password'
        padded.write_text(' fixture-must-not-appear ')
        padded.chmod(0o600)
        invalid = exporter.copy()
        invalid['DUGRES_MONITOR_PASSWORD_FILE'] = str(padded)
        rejected = command([sys.executable, launcher, 'exporter'], env=invalid, check=False)
        if rejected.returncode == 0 or 'must not begin or end with whitespace' not in rejected.stdout or \
                'fixture-must-not-appear' in rejected.stdout:
            raise RuntimeError('The launcher accepted or disclosed an exporter password that upstream would trim')
        private_options = (
            'repo1-azure-account', 'repo1-azure-endpoint', 'repo1-azure-key',
            'repo1-cipher-pass', 'repo1-cipher-pass-old', 'repo1-gcs-key',
            'repo1-s3-key', 'repo1-s3-key-secret', 'repo1-s3-sse-customer-key',
            'repo1-s3-token', 'repo1-sftp-private-key-passphrase',
            'repo1-s3-key-se', 'repo1-cipher-pass-ol', 'config-pat', 'config-incl',
        )
        for option in private_options:
            rejected = command([sys.executable, launcher, 'backup', '--' + option + '=fixture-must-not-appear', 'info'], check=False)
            if rejected.returncode == 0 or 'through the mounted configuration file' not in rejected.stdout or \
                    'fixture-must-not-appear' in rejected.stdout:
                raise RuntimeError('The launcher accepted or disclosed a private command-line backup option: ' + option)
        report['checks'].update(public_plaintext_rejected=True, config_injection_rejected=True,
                                unsafe_state_directory_rejected_without_chmod=True,
                                password_symlink_rejected=True, backup_command_line_credentials_rejected=True,
                                abbreviated_private_backup_options_rejected=True,
                                exporter_whitespace_password_rejected=True)
        report['private_backup_options_checked'] = len(private_options)
        report['rows_committed'] = 111
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        for connection in connections:
            try:
                connection.close()
            except Exception:
                pass
        for process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        for output in outputs:
            output.close()
        if pg_started:
            stopped = subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                                     env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            report['disposable_servers_stopped'] = stopped.returncode == 0
        else:
            report['disposable_servers_stopped'] = True
        for name in ('postgres', 'pooler', 'exporter'):
            path = work / (name + '.log')
            if path.exists():
                text = path.read_text(errors='replace')
                if any(secret in text for secret in sensitive):
                    report['status'] = 'failed'
                    report['error'] = 'A companion wrote a test secret to its log'
                (args.reports / ('service-launchers-' + name + '.log')).write_text(redact(text))
        (args.reports / 'service-launchers-test.log').write_text('\n'.join(logs))
        (args.reports / 'service-launchers-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if report['disposable_servers_stopped']:
            shutil.rmtree(work)
    if report['status'] != 'passed':
        raise RuntimeError(report.get('error', 'Service launcher integration failed'))
    print('PASS: real companion launchers, SCRAM/TLS, private configuration, metrics and encrypted backup')


if __name__ == '__main__':
    main()

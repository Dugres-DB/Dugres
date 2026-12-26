#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the packaged Prometheus launcher against a real TLS exporter."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prometheus-bin', type=Path, default=Path('/dev/shm/dugres-prometheus-runtime/bin/prometheus'))
    parser.add_argument('--exporter-bin', type=Path, default=Path('/workspace/scratch/dugres-exporter/bin/postgres_exporter'))
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--launcher', type=Path, default=project / 'tools/dugres-service.py')
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-prometheus-launcher-tests'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError('Run the disposable launcher acceptance as the database user')
    for port in (55450, 19190, 19091):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', port))
    binary_hash = digest(args.prometheus_bin)
    build = json.loads((args.reports / 'prometheus-build.json').read_text())
    if not build.get('source_build_completed') or build.get('binary_sha256') != binary_hash:
        raise RuntimeError('Prometheus must match its completed source-build report')
    args.work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    data, sock, credentials = work / 'data', work / 'socket', work / 'credentials'
    sock.mkdir(mode=0o700)
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'real native packaged service launcher, PostgreSQL, exporter and Prometheus; no complete Docker image claim',
              'launcher_sha256': digest(args.launcher), 'prometheus_sha256': binary_hash,
              'exporter_sha256': digest(args.exporter_bin), 'checks': {}}
    checks, secrets = report['checks'], []
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith('DUGRES_') and key not in {'PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS'}}
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', '')
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    processes, outputs = [], []
    pg_started = False

    def redact(text):
        for secret in secrets:
            text = text.replace(secret, '[redacted]')
        return text

    def command(arguments, *, text=None, env=None, check=True):
        result = subprocess.run([str(value) for value in arguments], input=text, text=True,
                                env=env or environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        if check and result.returncode:
            raise RuntimeError(Path(str(arguments[0])).name + ' failed: ' + redact(result.stdout[-1200:]))
        return result

    def sql(statement, env=None):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-v', 'ON_ERROR_STOP=1',
                        '-h', sock, '-p', '55450', '-U', 'postgres', '-d', 'postgres'], text=statement, env=env)

    def launch(service, settings):
        output = (work / (service + '.log')).open('w')
        outputs.append(output)
        child = subprocess.Popen([sys.executable, str(args.launcher), service], env=settings,
                                 stdout=output, stderr=subprocess.STDOUT)
        processes.append(child)
        return child

    def stop(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)

    def eventually(check, description, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(child.poll() is not None for child in processes):
                raise RuntimeError('A real launcher service exited before ' + description)
            try:
                value = check()
                if value:
                    return value
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(0.25)
        raise RuntimeError('Timed out waiting for ' + description)

    try:
        command([sys.executable, project / 'tools/configure-operations.py', '--secrets-dir', credentials])
        monitor_password = credentials.joinpath('monitor_password.txt').read_text().strip()
        metrics_password = credentials.joinpath('metrics_password.txt').read_text().strip()
        ui_password = credentials.joinpath('prometheus_password.txt').read_text().strip()
        secrets.extend([monitor_password, metrics_password, ui_password,
                        base64.b64encode(('metrics:' + metrics_password).encode()).decode(),
                        base64.b64encode(('metrics:' + ui_password).encode()).decode()])
        database_key = work / 'database.key'
        database_key.write_bytes(credentials.joinpath('db.key').read_bytes())
        database_key.chmod(0o600)
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--locale=C', '--encoding=UTF8',
                 '--auth-local=trust', '--auth-host=scram-sha-256', '--wal-segsize=1'])
        with (data / 'postgresql.conf').open('a') as output:
            output.write(f"\nport=55450\nlisten_addresses='127.0.0.1'\nunix_socket_directories='{sock}'\n"
                         f"ssl=on\nssl_cert_file='{credentials}/db.crt'\nssl_key_file='{database_key}'\n"
                         "shared_buffers='16MB'\nmax_connections=16\npassword_encryption='scram-sha-256'\n")
        (data / 'pg_hba.conf').write_text('local all all trust\nhostnossl all all 127.0.0.1/32 reject\n'
                                        'hostssl all all 127.0.0.1/32 scram-sha-256\n')
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / 'postgres.log', '-w', 'start'])
        pg_started = True
        sql("CREATE DATABASE dugres;\n\\getenv monitor_password DUGRES_FIXTURE_MONITOR_PASSWORD\n"
            "CREATE ROLE dugres_monitor LOGIN PASSWORD :'monitor_password';\n"
            "GRANT pg_monitor TO dugres_monitor; GRANT CONNECT ON DATABASE dugres TO dugres_monitor;\n",
            env=dict(environment, DUGRES_FIXTURE_MONITOR_PASSWORD=monitor_password))
        exporter_environment = dict(environment, DUGRES_EXPORTER_BIN=str(args.exporter_bin),
                                    DUGRES_SERVICE_STATE_DIR=str(work / 'exporter-state'),
                                    DUGRES_BACKEND_HOST='127.0.0.1', PGPORT='55450', PGDATABASE='dugres',
                                    DUGRES_BACKEND_SSLMODE='verify-full',
                                    DUGRES_BACKEND_TLS_CA_FILE=str(credentials / 'operations-ca.crt'),
                                    DUGRES_MONITOR_PASSWORD_FILE=str(credentials / 'monitor_password.txt'),
                                    DUGRES_EXPORTER_WEB_PASSWORD_FILE=str(credentials / 'metrics_password.txt'),
                                    DUGRES_EXPORTER_LISTEN_PORT='19190',
                                    DUGRES_EXPORTER_TLS_CERT_FILE=str(credentials / 'exporter.crt'),
                                    DUGRES_EXPORTER_TLS_KEY_FILE=str(credentials / 'exporter.key'))
        launch('exporter', exporter_environment)
        settings = dict(environment, DUGRES_PROMETHEUS_BIN=str(args.prometheus_bin),
                        DUGRES_SERVICE_STATE_DIR=str(work / 'prometheus-state'),
                        DUGRES_PROMETHEUS_DATA_DIR=str(work / 'tsdb'),
                        DUGRES_PROMETHEUS_LISTEN_PORT='19091',
                        DUGRES_PROMETHEUS_TLS_CERT_FILE=str(credentials / 'prometheus.crt'),
                        DUGRES_PROMETHEUS_TLS_KEY_FILE=str(credentials / 'prometheus.key'),
                        DUGRES_PROMETHEUS_WEB_PASSWORD_FILE=str(credentials / 'prometheus_password.txt'),
                        DUGRES_PROMETHEUS_SCRAPE_HOST='127.0.0.1', DUGRES_PROMETHEUS_SCRAPE_PORT='19190',
                        DUGRES_PROMETHEUS_SCRAPE_PASSWORD_FILE=str(credentials / 'metrics_password.txt'),
                        DUGRES_PROMETHEUS_SCRAPE_CA_FILE=str(credentials / 'operations-ca.crt'))
        prometheus = launch('prometheus', settings)
        context = ssl.create_default_context(cafile=str(credentials / 'operations-ca.crt'))

        def request(path, password=ui_password):
            headers = {} if password is None else {'Authorization': 'Basic ' + base64.b64encode(('metrics:' + password).encode()).decode()}
            try:
                with urllib.request.urlopen(urllib.request.Request('https://localhost:19091' + path, headers=headers),
                                            context=context, timeout=5) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as error:
                return error.code, error.read()

        eventually(lambda: request('/-/ready')[0] == 200, 'authenticated TLS Prometheus readiness')
        if request('/api/v1/query?query=up', None)[0] != 401 or request('/api/v1/query?query=up', 'incorrect-password')[0] != 401:
            raise RuntimeError('Prometheus API accepted missing or incorrect HTTP credentials')
        checks['actual_prometheus_launcher_tls_and_http_authentication'] = True

        def query(expression):
            status, body = request('/api/v1/query?' + urllib.parse.urlencode({'query': expression}))
            if status != 200:
                return []
            result = json.loads(body)
            return result.get('data', {}).get('result', []) if result.get('status') == 'success' else []

        def samples(expression, expected):
            result = query(expression)
            return result if result and all(float(value['value'][1]) == expected for value in result) else None

        eventually(lambda: samples('pg_up{job="dugres"}', 1), 'actual verified TLS exporter scrape')
        checks['generated_configuration_scrapes_actual_postgresql_metrics'] = True
        state = work / 'prometheus-state'
        if any(stat.S_IMODE(path.stat().st_mode) != 0o600 for path in state.iterdir() if path.is_file()):
            raise RuntimeError('A generated Prometheus configuration or credential file is not private')
        if stat.S_IMODE(work.joinpath('tsdb').stat().st_mode) != 0o700:
            raise RuntimeError('The actual TSDB data directory is not private')
        if state.joinpath('scrape.password').read_text().strip() != metrics_password:
            raise RuntimeError('The exporter scrape password was not copied correctly')
        command_line = command(['ps', '-p', str(prometheus.pid), '-o', 'args=']).stdout
        if any(secret in command_line for secret in secrets):
            raise RuntimeError('Prometheus received plaintext credentials through command arguments')
        if '--storage.tsdb.retention.time=12h' not in command_line or '--storage.tsdb.retention.size=1GB' not in command_line:
            raise RuntimeError('The actual Prometheus process lacks its bounded retention settings')
        checks['private_generated_state_and_tsdb'] = True
        checks['credentials_absent_from_actual_process_arguments'] = True
        checks['actual_process_has_bounded_retention_flags'] = True
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        pg_started = False
        eventually(lambda: samples('pg_up{job="dugres"}', 0), 'actual database outage scrape')
        eventually(lambda: samples('ALERTS{alertname="DugresDatabaseUnavailable",alertstate="firing"}', 1),
                   'generated availability rule firing')
        checks['generated_availability_rule_fires_on_real_database_outage'] = True
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / 'postgres.log', '-w', 'start'])
        pg_started = True
        eventually(lambda: samples('pg_up{job="dugres"}', 1), 'actual database recovery scrape')
        eventually(lambda: not query('ALERTS{alertname="DugresDatabaseUnavailable",alertstate="firing"}'),
                   'generated availability rule resolution')
        checks['generated_availability_rule_resolves_after_recovery'] = True

        for name in ('DUGRES_PROMETHEUS_TLS_CERT_FILE', 'DUGRES_PROMETHEUS_TLS_KEY_FILE', 'DUGRES_PROMETHEUS_WEB_PASSWORD_FILE'):
            rejected = dict(settings, DUGRES_PROMETHEUS_LISTEN_HOST='0.0.0.0', DUGRES_SERVICE_STATE_DIR=str(work / 'rejected-state'))
            rejected.pop(name)
            result = command([sys.executable, args.launcher, 'prometheus'], env=rejected, check=False)
            if result.returncode == 0 or any(secret in result.stdout for secret in secrets):
                raise RuntimeError('A non-loopback Prometheus listener accepted incomplete TLS/authentication or disclosed credentials')
        checks['remote_listeners_reject_incomplete_tls_or_authentication'] = True
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        for child in reversed(processes):
            stop(child)
        if pg_started:
            command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'immediate', '-w', 'stop'], check=False)
        for output in outputs:
            output.close()
        for name in ('postgres', 'exporter', 'prometheus'):
            path = work / (name + '.log')
            if path.exists():
                contents = path.read_text(errors='replace')
                if any(secret in contents for secret in secrets):
                    report['status'] = 'failed'
                    checks['credentials_absent_from_service_logs'] = False
                (args.reports / ('prometheus-launcher-test-' + name + '.log')).write_text(redact(contents))
        checks.setdefault('credentials_absent_from_service_logs', True)
        report['disposable_services_stopped'] = all(child.poll() is not None for child in processes)
        (args.reports / 'prometheus-launcher-test.json').write_text(json.dumps(report, indent=2) + '\n')
        shutil.rmtree(work)
    if report['status'] != 'passed':
        raise RuntimeError('Actual Prometheus launcher acceptance failed; inspect its component report')
    print('PASS: real Prometheus launcher, authenticated TLS, generated scrape and outage alerts')


if __name__ == '__main__':
    os.umask(0o077)
    main()

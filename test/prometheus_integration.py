#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify a source-built Prometheus against a real TLS/SCRAM database exporter."""
import argparse
import base64
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


def sha256(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prometheus-bin', type=Path, default=Path('/dev/shm/dugres-prometheus-runtime/bin/prometheus'))
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--exporter-bin', type=Path, default=Path('/workspace/scratch/dugres-exporter/bin/postgres_exporter'))
    parser.add_argument('--launcher', type=Path, default=project / 'tools/dugres-service.py')
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-prometheus-tests'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError('Run the disposable database integration as an unprivileged database user')
    for port in (55447, 19189, 19090):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', port))
    binary_hashes = {'prometheus': sha256(args.prometheus_bin), 'exporter': sha256(args.exporter_bin)}
    launcher_hash = sha256(args.launcher)
    build_report_path = args.reports / 'prometheus-build.json'
    build_report = json.loads(build_report_path.read_text())
    source_lock = json.loads((project / 'tools/dependencies/sources.lock.json').read_text())
    source_pin = next(item for item in source_lock['sources'] if item['name'] == 'prometheus')
    if not build_report.get('source_build_completed') or \
            build_report.get('binary_sha256') != binary_hashes['prometheus'] or \
            build_report.get('source', {}).get('commit') != source_pin['commit']:
        raise RuntimeError('Native acceptance requires the recorded locked-source Prometheus binary')
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    data, sock = work / 'data', work / 'socket'
    sock.mkdir(mode=0o700)
    password, web_password = secrets.token_hex(32), secrets.token_hex(32)
    sensitive = (password, web_password, base64.b64encode(('metrics:' + web_password).encode()).decode())
    for name, value in (('monitor.password', password), ('scrape.password', web_password)):
        path = work / name
        path.write_text(value + '\n')
        path.chmod(0o600)
    environment = os.environ.copy()
    for key in ('PGPASSWORD', 'PGPASSFILE', 'PGOPTIONS', 'PGSERVICE', 'PGSERVICEFILE'):
        environment.pop(key, None)
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', '')
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'actual native Prometheus, exporter and PostgreSQL; no complete Docker image or license approval',
              'checks': {}, 'binary_sha256': binary_hashes,
              'launcher_sha256': launcher_hash}
    processes, outputs, captured = [], [], []
    pg_started = False

    def redact(text):
        for value in sensitive:
            text = text.replace(value, '<redacted>')
        return text

    def command(arguments, *, text=None, env=None, check=True):
        result = subprocess.run([str(value) for value in arguments], input=text, text=True, env=env or environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        captured.append(redact(result.stdout))
        if check and result.returncode:
            raise RuntimeError(f'{Path(str(arguments[0])).name} failed: {redact(result.stdout[-1800:])}')
        return result

    def sql(statement, database='postgres', env=None):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-v', 'ON_ERROR_STOP=1',
                        '-h', sock, '-p', '55447', '-U', 'postgres', '-d', database, '-Atq'],
                       text=statement, env=env).stdout.strip()

    def launch(arguments, name, env=None):
        output = (work / (name + '.log')).open('w')
        outputs.append(output)
        child = subprocess.Popen([str(value) for value in arguments], env=env or environment,
                                 stdout=output, stderr=subprocess.STDOUT)
        processes.append(child)
        return child

    def stop(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=10)

    def request(path, *, exporter=False, auth=None):
        url = ('https://127.0.0.1:19189' if exporter else 'http://127.0.0.1:19090') + path
        request = urllib.request.Request(url)
        if auth is not None:
            request.add_header('Authorization', 'Basic ' + base64.b64encode(('metrics:' + auth).encode()).decode())
        context = ssl.create_default_context(cafile=str(work / 'server.crt')) if exporter else None
        try:
            with urllib.request.urlopen(request, context=context, timeout=5) as response:
                body = response.read()
                if response.headers.get('Content-Encoding') == 'gzip':
                    body = gzip.decompress(body)
                return response.status, body
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def eventually(check, description, timeout=45):
        deadline, last = time.monotonic() + timeout, None
        while time.monotonic() < deadline:
            if any(child.poll() is not None for child in processes):
                # Intentionally stopped instances are removed before retries.
                raise RuntimeError('A real test service exited before ' + description)
            try:
                last = check()
                if last:
                    return last
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(0.2)
        raise RuntimeError('Timed out waiting for ' + description + ': ' + str(last)[:180])

    def query(expression, timestamp=None):
        parameters = {'query': expression}
        if timestamp is not None:
            parameters['time'] = str(timestamp)
        status, body = request('/api/v1/query?' + urllib.parse.urlencode(parameters))
        if status != 200:
            return []
        decoded = json.loads(body)
        if decoded.get('status') != 'success':
            return []
        return decoded['data']['result']

    def sample(expression, predicate):
        values = query(expression)
        return values if values and all(predicate(float(value['value'][1])) for value in values) else None

    try:
        command(['openssl', 'req', '-new', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '2',
                 '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1',
                 '-keyout', work / 'server.key', '-out', work / 'server.crt'])
        (work / 'server.key').chmod(0o600)
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--encoding=UTF8',
                 '--locale=C', '--auth-local=trust', '--auth-host=scram-sha-256'])
        with (data / 'postgresql.conf').open('a') as stream:
            stream.write(f"\nport=55447\nlisten_addresses='127.0.0.1'\nunix_socket_directories='{sock}'\n"
                         f"ssl=on\nssl_cert_file='{work}/server.crt'\nssl_key_file='{work}/server.key'\n"
                         "shared_buffers='16MB'\nmax_connections=20\npassword_encryption='scram-sha-256'\n")
        (data / 'pg_hba.conf').write_text('local all all trust\nhostnossl all all 127.0.0.1/32 reject\n'
                                        'hostssl all all 127.0.0.1/32 scram-sha-256\n')
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / 'postgres.log', '-w', 'start'])
        pg_started = True
        secret_environment = dict(environment, DUGRES_TEST_MONITOR_SECRET=password)
        sql("CREATE DATABASE dugres;\n\\getenv monitor_secret DUGRES_TEST_MONITOR_SECRET\n"
            "CREATE ROLE dugres_monitor LOGIN PASSWORD :'monitor_secret';\n"
            "GRANT pg_monitor TO dugres_monitor;\nGRANT CONNECT ON DATABASE dugres TO dugres_monitor;\n",
            env=secret_environment)
        sql('CREATE TABLE observed_rows(id bigint PRIMARY KEY); INSERT INTO observed_rows SELECT generate_series(1,73);',
            database='dugres')
        exporter_environment = dict(environment, DUGRES_EXPORTER_BIN=str(args.exporter_bin),
                                    DUGRES_SERVICE_STATE_DIR=str(work / 'service-state'),
                                    DUGRES_BACKEND_HOST='127.0.0.1', PGPORT='55447', PGDATABASE='dugres',
                                    DUGRES_BACKEND_SSLMODE='verify-full', DUGRES_BACKEND_TLS_CA_FILE=str(work / 'server.crt'),
                                    DUGRES_MONITOR_PASSWORD_FILE=str(work / 'monitor.password'),
                                    DUGRES_EXPORTER_WEB_PASSWORD_FILE=str(work / 'scrape.password'),
                                    DUGRES_EXPORTER_LISTEN_PORT='19189',
                                    DUGRES_EXPORTER_TLS_CERT_FILE=str(work / 'server.crt'),
                                    DUGRES_EXPORTER_TLS_KEY_FILE=str(work / 'server.key'))
        exporter = launch([sys.executable, args.launcher, 'exporter'], 'exporter', exporter_environment)
        eventually(lambda: request('/metrics', exporter=True, auth=web_password)[0] == 200, 'real TLS exporter')
        assert request('/metrics', exporter=True)[0] == 401
        assert request('/metrics', exporter=True, auth='incorrect')[0] == 401
        report['checks']['exporter_tls_certificate_and_http_authentication'] = True
        rule = work / 'rules.yml'
        rule.write_text('groups:\n- name: dugres\n  interval: 1s\n  rules:\n'
                        '  - alert: DugresDatabaseUnavailable\n'
                        '    expr: pg_up{job="dugres-postgres"} == 0\n'
                        '    for: 0s\n    labels:\n      severity: critical\n')
        config = work / 'prometheus.yml'
        config.write_text('global:\n  scrape_interval: 2s\n  scrape_timeout: 1500ms\n  evaluation_interval: 1s\n'
                          'rule_files:\n- ' + json.dumps(str(rule)) + '\n'
                          'scrape_configs:\n- job_name: dugres-postgres\n  scheme: https\n'
                          '  static_configs:\n  - targets: ["127.0.0.1:19189"]\n'
                          '  basic_auth:\n    username: metrics\n    password_file: ' +
                          json.dumps(str(work / 'scrape.password')) + '\n'
                          '  tls_config:\n    ca_file: ' + json.dumps(str(work / 'server.crt')) +
                          '\n    server_name: "127.0.0.1"\n')
        config.chmod(0o600)
        arguments = [args.prometheus_bin, '--config.file=' + str(config), '--storage.tsdb.path=' + str(work / 'tsdb'),
                     '--web.listen-address=127.0.0.1:19090', '--storage.tsdb.retention.time=1h',
                     '--query.max-concurrency=2', '--query.max-samples=100000']
        prometheus = launch(arguments, 'prometheus')
        eventually(lambda: request('/-/ready')[0] == 200, 'source-built Prometheus readiness')
        status, body = request('/api/v1/status/buildinfo')
        assert status == 200
        build_info = json.loads(body)
        assert build_info['status'] == 'success' and build_info['data']['revision'] == source_pin['commit']
        report['checks']['running_server_reports_locked_source_revision'] = True
        healthy = eventually(lambda: sample('pg_up{job="dugres-postgres"}', lambda value: value == 1),
                             'actual scraped PostgreSQL connection')
        report['checks']['actual_tls_scrape_and_scram_postgresql_connection'] = True
        report['healthy_pg_up'] = healthy
        rows = eventually(lambda: sample('pg_stat_database_tup_inserted{datname="dugres"}', lambda value: value >= 73),
                          'real inserted-row database statistics')
        report['checks']['actual_database_counters_visible_in_promql'] = True
        report['database_insert_counter'] = rows
        ui_report = build_report
        def verify_asset(app):
            asset = next(item for item in ui_report['ui_assets'] if item['path'].startswith('static/' + app + '/')
                         and item['path'].endswith('.js'))
            # Upstream exposes the selected UI at /assets or /static rather
            # than its internal embedded filesystem prefix.
            status, body = request(asset['path'].removeprefix('static/' + app))
            assert status == 200 and hashlib.sha256(body).hexdigest() == asset['sha256'], app
        verify_asset('mantine-ui')
        assert request('/query')[0] == 200
        historical_time = healthy[0]['value'][0]
        stop(prometheus)
        processes.remove(prometheus)
        prometheus = launch(arguments + ['--enable-feature=old-ui'], 'prometheus-restarted')
        eventually(lambda: request('/-/ready')[0] == 200, 'Prometheus TSDB restart')
        verify_asset('react-app')
        assert request('/graph')[0] == 200
        report['checks']['both_built_in_ui_javascript_assets_match_source_build'] = True
        persisted = eventually(lambda: query('pg_up{job="dugres-postgres"}', historical_time),
                               'a sample queried at its original time before the TSDB process restart')
        assert all(float(value['value'][1]) == 1 for value in persisted)
        report['checks']['tsdb_samples_survive_process_restart'] = True
        report['persisted_historical_pg_up'] = persisted
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        pg_started = False
        eventually(lambda: sample('pg_up{job="dugres-postgres"}', lambda value: value == 0), 'real database outage scrape')
        firing = eventually(lambda: sample('ALERTS{alertname="DugresDatabaseUnavailable",alertstate="firing"}',
                                           lambda value: value == 1), 'real database outage alert')
        report['checks']['database_outage_causes_actual_alert_firing'] = True
        report['firing_alert'] = firing
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / 'postgres.log', '-w', 'start'])
        pg_started = True
        eventually(lambda: sample('pg_up{job="dugres-postgres"}', lambda value: value == 1), 'database scrape recovery')
        eventually(lambda: not query('ALERTS{alertname="DugresDatabaseUnavailable",alertstate="firing"}'),
                   'outage alert resolution')
        report['checks']['database_restart_resolves_outage_alert'] = True
        report['status'] = 'passed'
    finally:
        for child in reversed(processes):
            stop(child)
        if pg_started:
            command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'immediate', '-w', 'stop'], check=False)
        for output in outputs:
            output.close()
        for name in ('postgres', 'exporter', 'prometheus', 'prometheus-restarted'):
            path = work / (name + '.log')
            if path.exists():
                text = path.read_text(errors='replace')
                if any(value in text for value in sensitive):
                    report['status'] = 'failed'
                    report['checks']['no_credentials_in_logs'] = False
                (args.reports / ('prometheus-test-' + name + '.log')).write_text(redact(text))
        if 'no_credentials_in_logs' not in report['checks']:
            report['checks']['no_credentials_in_logs'] = True
        report['disposable_services_stopped'] = all(child.poll() is not None for child in processes)
        (args.reports / 'prometheus-test.json').write_text(json.dumps(report, indent=2) + '\n')
        (args.reports / 'prometheus-test-commands.log').write_text('\n'.join(captured))
        shutil.rmtree(work)
    if report['status'] != 'passed':
        raise RuntimeError('Real Prometheus acceptance failed; inspect the component report')
    build_report.update(runtime_verified=True, runtime_report='prometheus-test.json',
                        runtime_verified_at=datetime.now(timezone.utc).isoformat())
    build_report_path.write_text(json.dumps(build_report, indent=2) + '\n')
    print('Verified real Prometheus metrics, built-in UIs, TSDB restart, outage alert and recovery')


if __name__ == '__main__':
    main()

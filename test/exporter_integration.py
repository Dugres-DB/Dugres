#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Scrape the real PostgreSQL exporter with SCRAM, TLS and HTTP authentication."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--exporter-bin', type=Path, default=Path('/workspace/scratch/dugres-exporter/bin/postgres_exporter'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-exporter-build'))
    parser.add_argument('--reports', type=Path, default=Path(__file__).resolve().parents[1] / 'reports/components')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError('Run the disposable PostgreSQL test as the task user')
    # This native test uses Python 3.12's libcrypt bcrypt binding solely to
    # create the exporter's actual HTTP basic-auth password hash.
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', DeprecationWarning)
        import crypt
    if crypt.METHOD_BLOWFISH not in crypt.methods:
        raise RuntimeError('The native integration test requires libcrypt bcrypt support')
    for port in (55441, 19187):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', port))
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    data, sock = work / 'data', work / 'socket'
    sock.mkdir(mode=0o700)
    db_password, web_password = secrets.token_hex(32), secrets.token_hex(32)
    sensitive = [db_password, web_password]
    environment = os.environ.copy()
    for name in list(environment):
        if name.startswith('DATA_SOURCE_') or name in ('PGPASSWORD', 'PGSERVICE', 'PGSERVICEFILE', 'PGPASSFILE'):
            environment.pop(name, None)
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    environment['PATH'] = str(args.pg_prefix / 'bin') + ':' + environment.get('PATH', '')
    pg_running = False
    exporter, exporter_output = None, None
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'native exporter integration against a disposable PostgreSQL 18 database',
              'binary_sha256': hashlib.sha256(args.exporter_bin.read_bytes()).hexdigest(), 'checks': {}}

    def redact(text):
        for secret in sensitive:
            text = text.replace(secret, '[redacted]')
        return text

    def command(arguments, *, input_text=None, env=None, timeout=60):
        result = subprocess.run([str(x) for x in arguments], input=input_text, text=True, env=env or environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            raise RuntimeError(f'{Path(str(arguments[0])).name} failed: {redact(result.stdout[-2500:])}')
        return result.stdout.strip()

    def sql(statement):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-v', 'ON_ERROR_STOP=1',
                        '-h', sock, '-p', '55441', '-U', 'postgres', '-d', 'postgres', '-Atq'], input_text=statement)

    def fetch(password=None):
        request = urllib.request.Request('https://127.0.0.1:19187/metrics')
        if password is not None:
            value = base64.b64encode(('scrape:' + password).encode()).decode()
            request.add_header('Authorization', 'Basic ' + value)
        try:
            with urllib.request.urlopen(request, context=ssl.create_default_context(cafile=str(work / 'server.crt')), timeout=10) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def samples(body, name, database=None):
        output = []
        for line in body.splitlines():
            if not re.match(re.escape(name) + r'(?:\{|\s)', line):
                continue
            if database is not None and 'datname="' + database + '"' not in line:
                continue
            output.append(float(line.rsplit(' ', 1)[1]))
        return output

    try:
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--auth-local=trust',
                 '--auth-host=scram-sha-256', '--no-locale', '--encoding=UTF8'])
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', work / 'postgres.log', '-w', 'start',
                 '-o', '-k ' + str(sock) + " -p 55441 -c listen_addresses=127.0.0.1"])
        pg_running = True
        bootstrap = environment.copy()
        bootstrap['DUGRES_EXPORTER_TEST_PASSWORD'] = db_password
        command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-v', 'ON_ERROR_STOP=1', '-h', sock,
                 '-p', '55441', '-U', 'postgres', '-d', 'postgres'], env=bootstrap,
                input_text=r"""\getenv exporter_password DUGRES_EXPORTER_TEST_PASSWORD
CREATE ROLE exporter LOGIN PASSWORD :'exporter_password';
GRANT pg_monitor TO exporter;
CREATE TABLE exporter_marker(id bigint PRIMARY KEY, value text);
INSERT INTO exporter_marker SELECT i, 'marker-'||i FROM generate_series(1,111) i;
SELECT pg_stat_force_next_flush();
""")
        bootstrap.pop('DUGRES_EXPORTER_TEST_PASSWORD')
        user, password = work / 'user', work / 'password'
        user.write_text('exporter\n')
        password.write_text(db_password + '\n')
        user.chmod(0o600)
        password.chmod(0o600)
        command(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                 '-keyout', work / 'server.key', '-out', work / 'server.crt', '-subj', '/CN=localhost',
                 '-addext', 'subjectAltName=IP:127.0.0.1,DNS:localhost'])
        (work / 'server.key').chmod(0o600)
        auth_hash = crypt.crypt(web_password, crypt.mksalt(crypt.METHOD_BLOWFISH))
        sensitive.append(auth_hash)
        web = work / 'web.yml'
        web.write_text(f"tls_server_config:\n  cert_file: '{work}/server.crt'\n  key_file: '{work}/server.key'\n"
                       f"basic_auth_users:\n  scrape: '{auth_hash}'\n")
        web.chmod(0o600)
        exporter_output = (work / 'exporter.log').open('w')
        exporter = subprocess.Popen([str(args.exporter_bin), '--config.file=', '--web.listen-address=127.0.0.1:19187',
                                     '--web.config.file=' + str(web),
                                     '--datasource.uri=127.0.0.1:55441/postgres?sslmode=disable',
                                     '--datasource.user-file=' + str(user), '--datasource.pass-file=' + str(password)],
                                    env=environment, stdout=exporter_output, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while True:
            if exporter.poll() is not None:
                raise RuntimeError('The real exporter stopped before its first scrape')
            try:
                status, body = fetch(web_password)
                if status == 200 and samples(body, 'pg_up') == [1.0]:
                    break
            except (urllib.error.URLError, TimeoutError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError('Exporter did not return a successful real database scrape')
            time.sleep(0.1)
        if fetch()[0] != 401 or fetch('invalid-integration-password')[0] != 401:
            raise RuntimeError('The exporter accepted missing or incorrect HTTP credentials')
        report['checks'].update(real_postgres_scrape=True, scram_database_login=True,
                                verified_tls_certificate=True, basic_auth_accept_reject=True)
        # These values are native PostgreSQL statistics, not static exporter metadata.
        deadline = time.monotonic() + 10
        while True:
            status, body = fetch(web_password)
            inserted = samples(body, 'pg_stat_database_tup_inserted', 'postgres')
            committed = samples(body, 'pg_stat_database_xact_commit', 'postgres')
            if status == 200 and inserted and max(inserted) >= 111 and committed and max(committed) > 0:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Exporter did not report the actual inserted rows and committed transactions')
            time.sleep(0.1)
        if sql('SELECT count(*) FROM exporter_marker;') != '111':
            raise RuntimeError('The marker workload was not actually committed')
        report['checks']['actual_database_statistics'] = True
        report['observed_statistics'] = {'pg_up': 1, 'pg_stat_database_tup_inserted': max(inserted),
                                         'pg_stat_database_xact_commit': max(committed)}
        (args.reports / 'exporter-scrape.prom').write_text(redact(body))
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        if exporter is not None:
            exporter.terminate()
            try:
                exporter.wait(timeout=10)
            except subprocess.TimeoutExpired:
                exporter.kill()
                exporter.wait()
        if exporter_output is not None:
            exporter_output.close()
        if pg_running:
            subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                           env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        for name in ('postgres', 'exporter'):
            log = work / (name + '.log')
            if log.exists():
                text = log.read_text(errors='replace')
                if any(secret in text for secret in sensitive):
                    report['status'] = 'failed'
                    report['error'] = 'A test secret appeared in a component log'
                (args.reports / ('exporter-' + name + '.log')).write_text(redact(text))
        report['disposable_servers_stopped'] = True
        (args.reports / 'exporter-test.json').write_text(json.dumps(report, indent=2) + '\n')
        shutil.rmtree(work)
    if report['status'] != 'passed':
        raise RuntimeError(report.get('error', 'Exporter integration failed'))
    built_path = args.reports / 'exporter-build.json'
    if built_path.exists():
        built = json.loads(built_path.read_text())
        if built['sha256'] == report['binary_sha256']:
            built['integration_verified'] = True
            built_path.write_text(json.dumps(built, indent=2) + '\n')
    print('PASS: real PostgreSQL exporter metrics, SCRAM, TLS and HTTP basic authentication')


if __name__ == '__main__':
    main()

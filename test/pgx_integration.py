#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run the real source-built pgx client against disposable TLS/SCRAM DUGRES."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile


def sha256(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--client', type=Path, default=Path('/workspace/scratch/dugres-pgx-acceptance/pgx_acceptance'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-pgx-tests'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--port', type=int, default=55454)
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError('Run this disposable database acceptance as an unprivileged OS user')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', args.port))
    build_path = args.reports / 'pgx-build.json'
    build = json.loads(build_path.read_text())
    binary_hash = sha256(args.client)
    client_source = project / 'test/clients/pgx_acceptance.go'
    source_lock = json.loads((project / 'tools/dependencies/sources.lock.json').read_text())
    pin = next(item for item in source_lock['sources'] if item['name'] == 'pgx')
    if not build.get('source_build_completed') or build.get('binary_sha256') != binary_hash or \
            build.get('client_source_sha256') != sha256(client_source) or \
            build.get('source', {}).get('commit') != pin['commit']:
        raise RuntimeError('Acceptance requires the current client built from the locked actual pgx source')
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    data, sock = work / 'data', work / 'socket'
    sock.mkdir(mode=0o700)
    secret = secrets.token_hex(32)
    password = work / 'application.password'
    password.write_text(secret + '\n')
    password.chmod(0o600)
    pgpass = work / 'pgpass'
    pgpass.write_text(f'127.0.0.1:{args.port}:pgx_fixture:pgx_app:{secret}\n')
    pgpass.chmod(0o600)
    key = work / 'segment.key'
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    log = work / 'postgres.log'
    environment = os.environ.copy()
    for name in ('PGPASSWORD', 'PGPASSFILE', 'PGHOST', 'PGHOSTADDR', 'PGPORT', 'PGUSER', 'PGDATABASE',
                 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS', 'PGSSLMODE', 'PGSSLROOTCERT', 'PGSSLCERT',
                 'PGSSLKEY', 'PGSSLPASSWORD', 'PGTARGETSESSIONATTRS'):
        environment.pop(name, None)
    environment['LD_LIBRARY_PATH'] = str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', '')
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
        'scope': 'native real source-built pgx with TLS/SCRAM and heap/column AM; automatic Velox offloading disabled',
        'source_commit': pin['commit'], 'source_url': pin['url'], 'client_binary_sha256': binary_hash,
        'client_source_sha256': sha256(client_source), 'harness_sha256': sha256(__file__),
        'checks': {}, 'docker_image_verified': False, 'license_approved': False}
    extension = args.pg_prefix / 'lib/postgresql/dugres.so'
    before_hash = sha256(extension)
    report['extension_sha256_before_launch'] = before_hash
    report['postgres_binary_sha256'] = sha256(args.pg_prefix / 'bin/postgres')
    output = []
    started = False

    def redact(text):
        return text.replace(secret, '<redacted>')

    def command(arguments, *, text=None, env=None, timeout=60):
        result = subprocess.run([str(value) for value in arguments], input=text, env=env or environment,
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
            raise RuntimeError('The extension changed before PostgreSQL launch; rerun with a stable binary')
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', log, '-w', 'start'])

    try:
        report['postgres_version'] = command([args.pg_prefix / 'bin/postgres', '--version'])
        for name in ('ca', 'wrong-ca'):
            command(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
                '-subj', '/CN=DUGRES ' + name, '-keyout', work / (name + '.key'), '-out', work / (name + '.crt')])
        command(['openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=localhost',
            '-keyout', work / 'server.key', '-out', work / 'server.csr'])
        (work / 'server.ext').write_text('subjectAltName=DNS:localhost,IP:127.0.0.1\n'
            'basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n')
        command(['openssl', 'x509', '-req', '-in', work / 'server.csr', '-CA', work / 'ca.crt',
            '-CAkey', work / 'ca.key', '-CAcreateserial', '-days', '2', '-extfile', work / 'server.ext',
            '-out', work / 'server.crt'])
        for path in work.glob('*.key'):
            path.chmod(0o600)
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--auth-local=trust',
            '--auth-host=reject', '--encoding=UTF8', '--no-locale'])
        with (data / 'postgresql.conf').open('a') as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport={args.port}\nunix_socket_directories='{sock}'\n"
                f"ssl=on\nssl_cert_file='{work / 'server.crt'}'\nssl_key_file='{work / 'server.key'}'\n"
                "ssl_min_protocol_version='TLSv1.2'\nshared_preload_libraries='dugres'\ndugres.enabled=off\n"
                f"dugres.segment_key_file='{key}'\npassword_encryption='scram-sha-256'\n"
                "log_statement=none\nlog_min_error_statement=panic\ntimezone='UTC'\nlog_timezone='UTC'\n")
        (data / 'pg_hba.conf').write_text('local all postgres trust\nlocal all all reject\n'
            'hostssl pgx_fixture pgx_app 127.0.0.1/32 scram-sha-256\nhost all all 0.0.0.0/0 reject\n')
        pg_start()
        started = True
        # The password travels in stdin from a private file, never in argv or a logged command.
        sql("CREATE ROLE pgx_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '" +
            password.read_text().strip() + "';\nCREATE DATABASE pgx_fixture OWNER pgx_app;\n")
        sql('CREATE EXTENSION dugres;', 'pgx_fixture')
        if sql("SELECT rolpassword LIKE 'SCRAM-SHA-256$%' AND NOT rolsuper FROM pg_authid WHERE rolname='pgx_app'") != 't':
            raise RuntimeError('The actual application role does not have a SCRAM verifier')
        application = environment.copy()
        application.update(PGHOST='127.0.0.1', PGPORT=str(args.port), PGUSER='pgx_app', PGDATABASE='pgx_fixture',
            PGPASSFILE=str(pgpass), PGSSLMODE='verify-full', PGSSLROOTCERT=str(work / 'ca.crt'),
            DUGRES_PGX_WRONG_CA=str(work / 'wrong-ca.crt'))
        observed = json.loads(command([args.client], env=application, timeout=90))
        if observed.get('status') != 'passed' or len(observed.get('checks', {})) != 12 or \
                not all(observed['checks'].values()) or observed.get('automatic_velox_offloading') is not False:
            raise RuntimeError('The native client did not report all actual acceptance cases')
        if 'password authentication failed for user "pgx_app"' not in log.read_text():
            raise RuntimeError('The PostgreSQL log did not confirm the negative SCRAM case')
        if sql("SELECT count(*) FROM ((TABLE pgx_heap EXCEPT ALL TABLE pgx_colstore) UNION ALL "
               "(TABLE pgx_colstore EXCEPT ALL TABLE pgx_heap)) differences", 'pgx_fixture') != '0':
            raise RuntimeError('Heap and column tables differ after typed COPY, updates, and rollback')
        metadata = json.loads(sql("SELECT json_agg(dugres_segment_info(anchor)) FROM (SELECT anchor FROM dugres_internal.segments "
            "WHERE table_oid='pgx_colstore'::regclass UNION ALL SELECT payload FROM dugres_internal.delta_rows "
            "WHERE table_oid='pgx_colstore'::regclass AND payload IS NOT NULL) encoded", 'pgx_fixture'))
        widths = {block['width'] for item in metadata for block in item['column_blocks'] if block['type_oid'] == 1082}
        if widths != {1, 2, 4} or not all(item['encrypted'] for item in metadata):
            raise RuntimeError('Real encrypted DATE blocks did not exercise every signed storage width')
        report['checks'].update(observed['checks'])
        report['checks'].update(heap_column_contents_equal=True, encrypted_date_widths_1_2_4=True,
            server_scram_verifier_and_rejection=True)
        report['observed'] = observed
        report['date_block_widths'] = sorted(widths)
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        started = False
        pg_start()
        started = True
        if sql('SELECT count(*) FROM pgx_colstore', 'pgx_fixture') != '266':
            raise RuntimeError('Column rows did not survive the real PostgreSQL restart')
        if sql("SELECT count(*) FROM ((TABLE pgx_heap EXCEPT ALL TABLE pgx_colstore) UNION ALL "
               "(TABLE pgx_colstore EXCEPT ALL TABLE pgx_heap)) differences", 'pgx_fixture') != '0':
            raise RuntimeError('Typed heap and encrypted column contents diverged after restart')
        report['checks']['typed_heap_and_encrypted_column_restart_persistence'] = True
        if sha256(extension) != before_hash:
            raise RuntimeError('The extension changed during acceptance; the loaded binary evidence is inconsistent')
        report['extension_sha256_after_test'] = sha256(extension)
        report['checks']['stable_loaded_extension_binary'] = True
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        stopped = True
        if started:
            result = subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            stopped = result.returncode == 0
        report['disposable_server_stopped'] = stopped
        if not stopped:
            report['status'] = 'failed'
            report['error'] = 'Disposable PostgreSQL did not stop; its private work directory was retained'
        if log.exists():
            (args.reports / 'pgx-postgres.log').write_text(redact(log.read_text(errors='replace')))
        (args.reports / 'pgx-test.log').write_text('\n'.join(output))
        report_path = args.reports / 'pgx-test.json'
        report_path.write_text(json.dumps(report, indent=2) + '\n')
        build['runtime_verified'] = report['status'] == 'passed' and stopped
        build['runtime_test_report'] = report_path.name
        build_path.write_text(json.dumps(build, indent=2) + '\n')
        if stopped:
            shutil.rmtree(work)
    if not report['disposable_server_stopped']:
        raise RuntimeError(report['error'])
    print('PASS: actual pinned pgx, verified TLS/SCRAM, binary types/COPY, heap/column transactions, cancellation, and restart')


if __name__ == '__main__':
    main()

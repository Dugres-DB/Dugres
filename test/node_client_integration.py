#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the acquired node-postgres client against private TLS/SCRAM DUGRES."""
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
import tarfile
import tempfile


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--bundle', type=Path, default=Path('/workspace/scratch/dugres-node-client/node-client-runtime.tar.gz'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-node-tests'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--port', type=int, default=55457)
    parser.add_argument('--client-repetitions', type=int, default=1,
                        help='Repeat the real client workload in this private cluster to check intermittent races')
    args = parser.parse_args()
    if not 1 <= args.client_repetitions <= 30:
        parser.error('--client-repetitions must be between 1 and 30')
    if os.geteuid() == 0:
        raise RuntimeError('Run the private database fixture as an unprivileged OS user')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', args.port))
    build_path = args.reports / 'node-client-build.json'
    build = json.loads(build_path.read_text())
    if not build.get('source_build_completed') or build.get('bundle_sha256') != sha256(args.bundle) or \
            build.get('client_source_sha256') != sha256(project / 'test/clients/node_acceptance.js') or \
            build.get('downstream_patch', {}).get('sha256') != sha256(project / 'tools/dependencies/patches/node-postgres-binary-results.patch'):
        raise RuntimeError('Acceptance requires the actual current checked source-built client bundle')
    args.work_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='integration.', dir=args.work_root))
    work.chmod(0o700)
    with tarfile.open(args.bundle) as stream:
        stream.extractall(work, filter='data')
    runtime = work / 'runtime'
    for name, expected in json.loads((runtime / 'SHA256.json').read_text()).items():
        path = runtime / name
        if Path(name).is_absolute() or '..' in Path(name).parts or sha256(path) != expected:
            raise RuntimeError('Client runtime input differs from its checked bundle')
    data, sock = work / 'data', work / 'socket'
    sock.mkdir(mode=0o700)
    secret = secrets.token_hex(32)
    password = work / 'application.password'
    password.write_text(secret + '\n')
    password.chmod(0o600)
    key = work / 'segment.key'
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith('PG') or name in ('NODE_OPTIONS', 'NODE_PATH'):
            environment.pop(name, None)
    environment.update(LD_LIBRARY_PATH=str(args.pg_prefix / 'lib') + ':' + environment.get('LD_LIBRARY_PATH', ''), TZ='UTC')
    extension = args.pg_prefix / 'lib/postgresql/dugres.so'
    extension_hash = sha256(extension)
    log = work / 'postgres.log'
    output = []
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
        'scope': 'actual source-built downstream-patched node-postgres text/binary native acceptance; bounded interoperability scope',
        'downstream_patch': build.get('downstream_patch'),
        'extension_sha256_before_launch': extension_hash, 'bundle_sha256': sha256(args.bundle),
        'client_source_sha256': sha256(project / 'test/clients/node_acceptance.js'),
        'harness_sha256': sha256(__file__), 'checks': {}, 'docker_image_verified': False, 'license_approved': False,
        'client_repetitions_requested': args.client_repetitions, 'client_repetitions_completed': 0}
    started = False

    def redact(value):
        return value.replace(secret, '<redacted>')

    def command(arguments, text=None, env=None, timeout=90):
        try:
            result = subprocess.run([str(value) for value in arguments], input=text, env=env or environment,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            for label, partial in (('stdout', error.stdout), ('stderr', error.stderr)):
                if partial:
                    value = partial.decode(errors='replace') if isinstance(partial, bytes) else partial
                    output.append('Timed-out command ' + label + ':\n' + redact(value))
            report['subprocess_timeout'] = {'program': Path(str(arguments[0])).name, 'seconds': timeout}
            raise
        output.append(redact(result.stdout + result.stderr))
        if result.returncode:
            raise RuntimeError(Path(str(arguments[0])).name + ' failed: ' + redact((result.stdout + result.stderr)[-3000:]))
        return result.stdout.strip()

    def sql(statement, database='postgres'):
        return command([args.pg_prefix / 'bin/psql', '-X', '--no-password', '-qAt', '-v', 'ON_ERROR_STOP=1',
            '-h', sock, '-p', args.port, '-U', 'postgres', '-d', database], text=statement)

    def start():
        if sha256(extension) != extension_hash:
            raise RuntimeError('The installed extension changed during the private fixture')
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', log, '-w', 'start'])

    try:
        for name in ('ca', 'wrong-ca'):
            command(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
                '-subj', '/CN=DUGRES ' + name, '-keyout', work / (name + '.key'), '-out', work / (name + '.crt')])
        command(['openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=localhost',
            '-keyout', work / 'server.key', '-out', work / 'server.csr'])
        (work / 'server.ext').write_text('subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\n'
            'keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n')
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
            'hostssl node_fixture node_app 127.0.0.1/32 scram-sha-256\nhost all all 0.0.0.0/0 reject\n')
        start()
        started = True
        sql("CREATE ROLE node_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '" + secret + "';\n"
            'CREATE DATABASE node_fixture OWNER node_app;')
        sql('CREATE EXTENSION dugres;', 'node_fixture')
        if sql("SELECT rolpassword LIKE 'SCRAM-SHA-256$%' AND NOT rolsuper FROM pg_authid WHERE rolname='node_app'") != 't':
            raise RuntimeError('Application role is not a real non-superuser SCRAM account')
        application = environment.copy()
        application.update(PGPORT=str(args.port), PGSSLROOTCERT=str(work / 'ca.crt'),
            DUGRES_NODE_PASSWORD_FILE=str(password), DUGRES_NODE_WRONG_CA=str(work / 'wrong-ca.crt'))
        for iteration in range(args.client_repetitions):
            if iteration:
                sql('DROP TABLE node_heap,node_colstore;', 'node_fixture')
            observed = json.loads(command([runtime / 'bin/node', runtime / 'node_acceptance.js'], env=application, timeout=60))
            if observed.get('status') != 'passed' or not all(observed.get('checks', {}).values()) or \
                    len(observed.get('checks', {})) != 16 or observed.get('automatic_velox_offloading') is not False or \
                    observed.get('binary_result_probe', {}).get('status') != 'passed':
                raise RuntimeError('The actual Node client did not pass the required scoped checks')
            report['client_repetitions_completed'] = iteration + 1
        report['observed'] = observed
        report['checks'].update(observed['checks'])
        if 'password authentication failed for user "node_app"' not in log.read_text():
            raise RuntimeError('The server did not record actual negative SCRAM authentication')
        report['checks']['server_scram_verifier_and_rejection'] = True
        compare = "SELECT count(*) FROM ((TABLE node_heap EXCEPT ALL TABLE node_colstore) UNION ALL " \
                  "(TABLE node_colstore EXCEPT ALL TABLE node_heap)) differences"
        if sql(compare, 'node_fixture') != '0':
            raise RuntimeError('Heap and column rows differ after the actual client workload')
        metadata = json.loads(sql("SELECT json_agg(dugres_segment_info(anchor)) FROM (SELECT anchor FROM dugres_internal.segments "
            "WHERE table_oid='node_colstore'::regclass UNION ALL SELECT payload FROM dugres_internal.delta_rows "
            "WHERE table_oid='node_colstore'::regclass AND payload IS NOT NULL) encoded", 'node_fixture'))
        if not metadata or not all(item['encrypted'] for item in metadata):
            raise RuntimeError('The real column workload did not create encrypted segments')
        if not any(block['encoding'] in (3, 4) and block['type_oid'] == 1700
                   for item in metadata for block in item['column_blocks']):
            raise RuntimeError('The bounded NUMERIC client workload did not use actual coefficient storage')
        report['checks']['heap_column_equality_and_encrypted_segments'] = True
        report['checks']['exact_bounded_numeric_coefficient_codec_text_results'] = True
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        started = False
        start()
        started = True
        if sql(compare, 'node_fixture') != '0' or sql('SELECT count(*) FROM node_colstore', 'node_fixture') != '5':
            raise RuntimeError('Typed heap/column contents did not survive the actual restart')
        report['checks']['typed_heap_encrypted_column_restart'] = True
        if sha256(extension) != extension_hash:
            raise RuntimeError('The installed extension changed during native client acceptance')
        report['extension_sha256_after_test'] = sha256(extension)
        report['binary_result_probe'] = observed['binary_result_probe']
        report['binary_result_acceptance_verified'] = observed['binary_result_probe']['status'] == 'passed'
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = redact(str(error))
        raise
    finally:
        stopped = True
        # pg_ctl can time out after a postmaster has started. Inspect this
        # owned fixture even when start() did not return successfully.
        if started or (data / 'postmaster.pid').exists():
            result = subprocess.run([str(args.pg_prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            stopped = result.returncode == 0
        report['disposable_server_stopped'] = stopped
        if not stopped:
            report['status'] = 'failed'
            report['error'] = 'Disposable server did not stop; private directory retained'
        if log.exists():
            (args.reports / 'node-client-postgres.log').write_text(redact(log.read_text(errors='replace')))
        (args.reports / 'node-client-test.log').write_text('\n'.join(output))
        (args.reports / 'node-client-test.json').write_text(json.dumps(report, indent=2) + '\n')
        build['runtime_verified'] = report['status'] == 'passed' and stopped
        build['binary_result_acceptance_verified'] = report.get('binary_result_acceptance_verified', False)
        build_path.write_text(json.dumps(build, indent=2) + '\n')
        if stopped:
            shutil.rmtree(work)
    if not stopped:
        raise RuntimeError(report['error'])
    print('PASS: actual downstream-patched node-postgres text/binary, TLS/SCRAM, transaction, cancellation and restart acceptance')
    print('Binary result probe: ' + report['binary_result_probe']['status'])


if __name__ == '__main__':
    main()

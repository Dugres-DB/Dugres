#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify actual TLS preparation, repeat safety and scoped Compose wiring."""
from __future__ import annotations

import argparse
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
import threading


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def digests(directory):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in directory.iterdir() if path.is_file() and not path.is_symlink()}


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-operations-tests'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--openssl', default='openssl')
    args = parser.parse_args()
    args.work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    helper = project / 'tools/configure-operations.py'
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'native credential preparation, actual TLS and Compose parsing; no complete image or container-network claim',
              'helper_sha256': hashlib.sha256(helper.read_bytes()).hexdigest(),
              'compose_sha256': {name: hashlib.sha256((project / name).read_bytes()).hexdigest()
                                 for name in ('docker-compose.yml', 'deploy/operations.compose.yml')},
              'checks': {}}
    checks = report['checks']

    def command(arguments):
        result = subprocess.run([str(value) for value in arguments], text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=90)
        require(result.returncode == 0, 'Acceptance command failed: ' + Path(str(arguments[0])).name)
        return result.stdout

    def prepare(directory):
        return subprocess.run([sys.executable, str(helper), '--secrets-dir', str(directory),
                               '--openssl', args.openssl], text=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)

    def handshake(directory, service, hostname, *, rejected=False):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(5)
        address = listener.getsockname()
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(directory / (service + '.crt'), directory / (service + '.key'))
        failures = []

        def serve():
            try:
                with listener:
                    raw, _ = listener.accept()
                    with raw, server.wrap_socket(raw, server_side=True) as secured:
                        require(secured.recv(4) == b'ping', 'TLS server received an incorrect payload')
                        secured.sendall(b'pong')
            except Exception as error:
                failures.append(type(error).__name__)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = ssl.create_default_context(cafile=str(directory / 'operations-ca.crt'))
        verification_rejected = False
        try:
            with socket.create_connection(address, timeout=5) as raw:
                with client.wrap_socket(raw, server_hostname=hostname) as secured:
                    secured.sendall(b'ping')
                    require(secured.recv(4) == b'pong', 'TLS client received an incorrect payload')
        except ssl.SSLCertVerificationError:
            verification_rejected = True
        finally:
            thread.join(timeout=6)
            listener.close()
        require(not thread.is_alive(), 'TLS server did not terminate')
        if rejected:
            require(verification_rejected, 'A certificate with an incorrect hostname was accepted')
        else:
            require(not verification_rejected and not failures, 'A real verified TLS exchange failed')

    try:
        with tempfile.TemporaryDirectory(prefix='acceptance.', dir=args.work_root) as temporary:
            work = Path(temporary)
            prepared = work / 'secrets'
            result = prepare(prepared)
            require(result.returncode == 0, 'Initial credential preparation failed')
            original = digests(prepared)
            result = prepare(prepared)
            require(result.returncode == 0 and original == digests(prepared), 'Repeated preparation changed credential bytes')
            checks['repeat_preserves_all_credential_bytes'] = True
            require(stat.S_IMODE(prepared.stat().st_mode) == 0o700, 'Host secret directory is not private')
            for path in prepared.iterdir():
                require(stat.S_IMODE(path.stat().st_mode) == (0o600 if path.name == 'operations-ca.key' else 0o444),
                        'An expected mounted credential has incorrect permissions')
            checks['private_host_directory_and_container_readable_mounts'] = True
            for filename in ('dugres_password.txt', 'monitor_password.txt', 'metrics_password.txt', 'backup_password.txt', 'prometheus_password.txt'):
                require(prepared.joinpath(filename).read_text().strip() not in result.stdout + result.stderr,
                        'Preparation disclosed a password')
            require('BEGIN PRIVATE KEY' not in result.stdout + result.stderr, 'Preparation disclosed a private key')
            checks['credential_values_absent_from_preparation_output'] = True

            public_keys = []
            for service in ('db', 'pooler', 'exporter', 'flight', 'prometheus'):
                public_keys.append(command([args.openssl, 'x509', '-in', prepared / (service + '.crt'), '-pubkey', '-noout']))
                handshake(prepared, service, service)
            require(len(set(public_keys)) == 5, 'TLS private keys are shared between services')
            checks['five_independent_service_keys'] = True
            checks['five_actual_tls_hostname_verified_handshakes'] = True
            handshake(prepared, 'db', 'incorrect-hostname', rejected=True)
            checks['incorrect_tls_hostname_rejected'] = True

            environment = {key: value for key, value in os.environ.items() if not key.startswith('DUGRES_')}
            result = subprocess.run(['docker', 'compose', '--env-file', str(project / '.env.example'),
                                     '-f', str(project / 'docker-compose.yml'), '-f', str(project / 'deploy/operations.compose.yml'),
                                     'config', '--format', 'json'], env=environment, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            require(result.returncode == 0, 'Docker Compose did not parse the operation overlay')
            compose = json.loads(result.stdout)
            require(set(compose['services']) == {'db', 'pooler', 'exporter', 'flight', 'prometheus'}, 'Unexpected operations service set')
            require({value['image'] for value in compose['services'].values()} == {'dugres/db:development'},
                    'Operations programs do not use the same DUGRES image')
            for service in compose['services'].values():
                require(all(port['host_ip'] == '127.0.0.1' for port in service.get('ports', [])), 'A host port is exposed beyond loopback')
            mounted = {name: {entry['source'] for entry in value.get('secrets', [])}
                       for name, value in compose['services'].items()}
            require('dugres_password' not in mounted['exporter'] | mounted['flight'], 'Application credentials were shared with another service')
            require(not ({'monitor_password', 'backup_password', 'metrics_password', 'segment_key'} & mounted['flight']),
                    'Flight received a shared role or encryption credential')
            require('backup_password' not in mounted['pooler'] | mounted['exporter'], 'Backup credentials were shared with a reader service')
            require(mounted['prometheus'] == {'operations_ca', 'metrics_password', 'prometheus_password',
                                               'prometheus_certificate', 'prometheus_private_key'},
                    'Prometheus received database or encryption credentials')
            require(all(not value['file'].endswith('operations-ca.key') for value in compose['secrets'].values()),
                    'The CA signing key was configured as a mounted secret')
            require(compose['services']['pooler']['environment']['DUGRES_BACKEND_SSLMODE'] == 'verify-full' and
                    compose['services']['exporter']['environment']['DUGRES_BACKEND_SSLMODE'] == 'verify-full' and
                    compose['services']['flight']['environment']['PGSSLMODE'] == 'verify-full',
                    'A remote database connection can downgrade TLS verification')
            checks.update(compose_configuration_parsed=True, same_image_and_loopback_host_ports=True,
                          credential_mounts_scoped_to_services=True, ca_signing_key_not_mounted=True,
                          backend_tls_verification_required=True, prometheus_receives_no_database_credentials=True)

            damaged = work / 'mismatch'
            shutil.copytree(prepared, damaged)
            path = damaged / 'pooler.crt'
            path.chmod(0o600)
            path.write_bytes(damaged.joinpath('db.crt').read_bytes())
            path.chmod(0o444)
            before = digests(damaged)
            result = prepare(damaged)
            require(result.returncode != 0 and before == digests(damaged), 'A mismatched certificate was replaced or accepted')
            checks['mismatched_certificate_rejected_without_replacement'] = True

            symlinked = work / 'symlink'
            symlinked.mkdir(mode=0o700)
            symlinked.joinpath('dugres_password.txt').symlink_to(prepared / 'dugres_password.txt')
            require(prepare(symlinked).returncode != 0, 'A symlinked credential was accepted')
            checks['symlinked_credential_rejected'] = True

            reused = work / 'ca-key-reuse'
            shutil.copytree(prepared, reused)
            path = reused / 'db.key'
            path.chmod(0o600)
            path.write_bytes(reused.joinpath('operations-ca.key').read_bytes())
            path.chmod(0o444)
            csr, extension, replacement = work / 'db.csr', work / 'db.ext', work / 'db.crt'
            extension.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n'
                                 'extendedKeyUsage=serverAuth\nsubjectAltName=DNS:db,DNS:localhost,IP:127.0.0.1\n')
            command([args.openssl, 'req', '-new', '-key', path, '-subj', '/CN=db', '-out', csr])
            command([args.openssl, 'x509', '-req', '-sha256', '-days', '1', '-in', csr,
                     '-CA', reused / 'operations-ca.crt', '-CAkey', reused / 'operations-ca.key',
                     '-set_serial', '1789', '-extfile', extension, '-out', replacement])
            path = reused / 'db.crt'
            path.chmod(0o600)
            path.write_bytes(replacement.read_bytes())
            path.chmod(0o444)
            before = digests(reused)
            result = prepare(reused)
            require(result.returncode != 0 and 'CA signing key must not be reused' in result.stderr and before == digests(reused),
                    'A CA signing key was reused as a mounted service key')
            checks['ca_key_reuse_rejected_without_replacement'] = True
            report['status'] = 'passed'
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        (args.reports / 'operations-deployment-test.json').write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: real operations credentials, TLS, repeat safety and scoped Compose configuration')


if __name__ == '__main__':
    os.umask(0o077)
    main()

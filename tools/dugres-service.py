#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Render private service configuration and exec the real companion binary."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import sys
import tempfile
import warnings
from urllib.parse import urlencode, quote


# Secure options, including inherited settings, in pgBackRest's config schema.
# Prefix checks also reject its accepted abbreviated option spellings.
BACKUP_PRIVATE_OPTIONS = (
    'config', 'config-include-path', 'config-path',
    'repo-azure-account', 'repo-azure-endpoint', 'repo-azure-key',
    'repo-cipher-pass', 'repo-cipher-pass-old', 'repo-gcs-key',
    'repo-s3-key', 'repo-s3-key-secret', 'repo-s3-sse-customer-key',
    'repo-s3-token', 'repo-sftp-private-key-passphrase',
)


def clean(value: str, name: str) -> str:
    if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{name} must be a nonempty single-line value")
    return value


def identifier(value: str, name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", value):
        raise ValueError(f"{name} must be an ASCII database identifier of at most 63 characters")
    return value


def port(name: str, default: int) -> int:
    value = os.environ.get(name, str(default))
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise ValueError(f"{name} must be a port between 1 and 65535")
    return int(value)


def host(value: str, name: str, *, unix: bool = False) -> str:
    clean(value, name)
    if unix and value.startswith('/'):
        return str(absolute_path(value, name))
    try:
        ipaddress.ip_address(value)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,251}[A-Za-z0-9])?", value):
            raise ValueError(f"{name} must be an IP address or hostname") from None
    return value


def loopback(value: str) -> bool:
    if value.startswith('/') or value.casefold() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def absolute_path(value: str, name: str) -> Path:
    clean(value, name)
    path = Path(value)
    if not path.is_absolute() or str(path) != value.rstrip('/') or '..' in path.parts:
        raise ValueError(f"{name} must be a normalized absolute path")
    return path


def read_regular(path: Path, name: str, limit: int = 262144) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > limit or metadata.st_mode & 0o022:
            raise ValueError(f"{name} must be a regular file without group or other write permission")
        with os.fdopen(descriptor, 'r', encoding='utf-8') as source:
            descriptor = -1
            result = source.read(limit + 1)
        if len(result) > limit or '\0' in result:
            raise ValueError(f"{name} is invalid or too large")
        return result
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def password(name: str) -> str:
    filename = os.environ.get(name, '')
    if not filename:
        raise ValueError(f"{name} must identify a mounted password file")
    value = read_regular(absolute_path(filename, name), name, 4096).rstrip('\r\n')
    clean(value, name)
    if len(value) < 16:
        raise ValueError(f"{name} must contain at least 16 characters")
    return value


def state_directory(service: str) -> Path:
    value = os.environ.get('DUGRES_SERVICE_STATE_DIR', '/var/run/dugres/' + service)
    path = absolute_path(value, 'DUGRES_SERVICE_STATE_DIR')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise ValueError('DUGRES_SERVICE_STATE_DIR must be owned by the service user with mode 0700')
    finally:
        os.close(descriptor)
    return path


def private_text(path: Path, text: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.dugres-service-', delete=False) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def regular_path(value: str, name: str) -> Path:
    path = absolute_path(value, name)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o022:
            raise ValueError(f'{name} must identify a regular file without group or other write permission')
    finally:
        os.close(descriptor)
    return path


def tls_pair(service: str) -> tuple[Path, Path] | None:
    prefix = 'DUGRES_' + service.upper() + '_TLS_'
    cert = os.environ.get(prefix + 'CERT_FILE', os.environ.get('DUGRES_TLS_CERT_FILE', ''))
    key = os.environ.get(prefix + 'KEY_FILE', os.environ.get('DUGRES_TLS_KEY_FILE', ''))
    if bool(cert) != bool(key):
        raise ValueError('Both the TLS certificate and private key files are required')
    if not cert:
        return None
    certificate = regular_path(cert, prefix + 'CERT_FILE')
    private_key = regular_path(key, prefix + 'KEY_FILE')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # An encrypted key must fail rather than prompt on the service's terminal.
    context.load_cert_chain(certificate, private_key, password=lambda: '')
    return certificate, private_key


def backend() -> tuple[str, int, str, str, Path | None]:
    address = host(os.environ.get('DUGRES_BACKEND_HOST', '127.0.0.1'), 'DUGRES_BACKEND_HOST', unix=True)
    mode = os.environ.get('DUGRES_BACKEND_SSLMODE', 'disable' if loopback(address) else 'verify-full')
    if mode not in {'disable', 'verify-full'} or mode == 'disable' and not loopback(address):
        raise ValueError('Non-loopback PostgreSQL backends require verify-full TLS')
    ca = None
    if mode == 'verify-full':
        ca_value = os.environ.get('DUGRES_BACKEND_TLS_CA_FILE', os.environ.get('PGSSLROOTCERT', ''))
        if not ca_value:
            raise ValueError('DUGRES_BACKEND_TLS_CA_FILE is required for verify-full TLS')
        ca = regular_path(ca_value, 'DUGRES_BACKEND_TLS_CA_FILE')
    database = identifier(os.environ.get('PGDATABASE', 'dugres'), 'PGDATABASE')
    return address, port('PGPORT', 5432), database, mode, ca


def binary(name: str, default: str) -> str:
    value = os.environ.get(name, default)
    clean(value, name)
    resolved = shutil.which(value)
    if resolved is None:
        raise ValueError(f'{name} does not identify an executable binary')
    return resolved


def conninfo(value: str) -> str:
    return "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"


def auth_value(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def child_environment() -> dict[str, str]:
    result = os.environ.copy()
    for name in list(result):
        if name.startswith('DATA_SOURCE_') or name in {'PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS'}:
            result.pop(name, None)
    return result


def pooler() -> tuple[list[str], dict[str, str]]:
    state = state_directory('pooler')
    address, backend_port, database, mode, ca = backend()
    user = identifier(os.environ.get('PGUSER', 'dugres'), 'PGUSER')
    secret = password('DUGRES_PASSWORD_FILE')
    listen = host(os.environ.get('DUGRES_POOLER_LISTEN_HOST', '127.0.0.1'), 'DUGRES_POOLER_LISTEN_HOST')
    certificate = tls_pair('pooler')
    if not loopback(listen) and certificate is None:
        raise ValueError('Non-loopback pooler listeners require TLS certificate and key files')
    auth = state / 'users.txt'
    private_text(auth, auth_value(user) + ' ' + auth_value(secret) + '\n')
    config = state / 'pgbouncer.ini'
    text = f'''[databases]
{database} = host={conninfo(address)} port={backend_port} dbname={conninfo(database)}

[pgbouncer]
listen_addr = {listen}
listen_port = {port('DUGRES_POOLER_LISTEN_PORT', 6432)}
unix_socket_dir = {state}
unix_socket_mode = 0700
auth_type = scram-sha-256
auth_file = {auth}
pool_mode = transaction
max_prepared_statements = 100
default_pool_size = 20
max_client_conn = 100
server_reset_query = DISCARD ALL
server_tls_sslmode = {mode}
client_tls_sslmode = {'require' if certificate else 'disable'}
log_connections = 0
log_disconnections = 0
log_pooler_errors = 1
stats_period = 0
'''
    if ca:
        text += f'server_tls_ca_file = {ca}\n'
    if certificate:
        text += f'client_tls_cert_file = {certificate[0]}\nclient_tls_key_file = {certificate[1]}\n'
    private_text(config, text)
    return [binary('DUGRES_POOLER_BIN', 'pgbouncer'), str(config)], child_environment()


def web_auth_hash(service: str = 'exporter', default_user: str = 'metrics') -> tuple[str, str] | None:
    prefix = 'DUGRES_' + service.upper() + '_WEB_'
    plain = os.environ.get(prefix + 'PASSWORD_FILE', '')
    hashed = os.environ.get(prefix + 'PASSWORD_HASH_FILE', '')
    if plain and hashed:
        raise ValueError(f'Configure only one {service} HTTP password or bcrypt hash file')
    if not plain and not hashed:
        return None
    user = clean(os.environ.get(prefix + 'USERNAME', default_user), prefix + 'USERNAME')
    if ':' in user or len(user.encode('utf-8')) > 128:
        raise ValueError(f'The {service} HTTP username must not contain a colon or exceed 128 UTF-8 bytes')
    if hashed:
        result = read_regular(absolute_path(hashed, prefix + 'PASSWORD_HASH_FILE'),
                              prefix + 'PASSWORD_HASH_FILE', 256).strip()
    else:
        secret = password(prefix + 'PASSWORD_FILE')
        if len(secret.encode('utf-8')) > 72:
            raise ValueError(f'{service.capitalize()} HTTP passwords must not exceed 72 UTF-8 bytes for bcrypt')
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            try:
                import crypt
            except ImportError:
                raise ValueError('Use a bcrypt hash file when Python libcrypt support is unavailable') from None
        if crypt.METHOD_BLOWFISH not in crypt.methods:
            raise ValueError('This Python runtime cannot generate bcrypt; use an exporter HTTP password hash file')
        result = crypt.crypt(secret, crypt.mksalt(crypt.METHOD_BLOWFISH))
    if not result or not re.fullmatch(r'\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}', result):
        raise ValueError(f'The {service} HTTP password hash must be a bcrypt value')
    return user, result


def exporter() -> tuple[list[str], dict[str, str]]:
    state = state_directory('exporter')
    address, backend_port, database, mode, ca = backend()
    if address.startswith('/'):
        raise ValueError('The exporter backend currently requires an IP address or hostname')
    user = identifier(os.environ.get('DUGRES_MONITOR_USER', 'dugres_monitor'), 'DUGRES_MONITOR_USER')
    secret = password('DUGRES_MONITOR_PASSWORD_FILE')
    # The upstream exporter trims its password-file contents before login.
    if secret != secret.strip():
        raise ValueError('DUGRES_MONITOR_PASSWORD_FILE must not begin or end with whitespace')
    listen = host(os.environ.get('DUGRES_EXPORTER_LISTEN_HOST', '127.0.0.1'), 'DUGRES_EXPORTER_LISTEN_HOST')
    certificate = tls_pair('exporter')
    authentication = web_auth_hash()
    if not loopback(listen) and (certificate is None or authentication is None):
        raise ValueError('Non-loopback exporter listeners require TLS and HTTP authentication')
    username, password_file = state / 'username', state / 'password'
    private_text(username, user + '\n')
    private_text(password_file, secret + '\n')
    query = {'sslmode': mode}
    if ca:
        query['sslrootcert'] = str(ca)
    # RFC 6874 requires a zone separator such as %lo to be URL escaped.
    authority = '[' + quote(address, safe=':') + ']' if ':' in address else address
    uri = f'{authority}:{backend_port}/{quote(database, safe="")}?{urlencode(query)}'
    endpoint = '[' + listen + ']' if ':' in listen else listen
    command = [binary('DUGRES_EXPORTER_BIN', 'postgres_exporter'), '--config.file=',
               f'--web.listen-address={endpoint}:{port("DUGRES_EXPORTER_LISTEN_PORT", 9187)}',
               '--datasource.uri=' + uri, '--datasource.user-file=' + str(username),
               '--datasource.pass-file=' + str(password_file)]
    if certificate or authentication:
        web = state / 'web.yml'
        text = ''
        if certificate:
            text += 'tls_server_config:\n  cert_file: ' + json.dumps(str(certificate[0])) + '\n'
            text += '  key_file: ' + json.dumps(str(certificate[1])) + '\n'
        if authentication:
            text += 'basic_auth_users:\n  ' + json.dumps(authentication[0]) + ': ' + json.dumps(authentication[1]) + '\n'
        private_text(web, text)
        command.append('--web.config.file=' + str(web))
    return command, child_environment()


def prometheus() -> tuple[list[str], dict[str, str]]:
    state = state_directory('prometheus')
    data = absolute_path(os.environ.get('DUGRES_PROMETHEUS_DATA_DIR', '/var/lib/dugres/prometheus'),
                         'DUGRES_PROMETHEUS_DATA_DIR')
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(data, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise ValueError('DUGRES_PROMETHEUS_DATA_DIR must be owned by the service user with mode 0700')
    finally:
        os.close(descriptor)
    listen = host(os.environ.get('DUGRES_PROMETHEUS_LISTEN_HOST', '127.0.0.1'), 'DUGRES_PROMETHEUS_LISTEN_HOST')
    certificate = tls_pair('prometheus')
    authentication = web_auth_hash('prometheus', 'metrics')
    if not loopback(listen) and (certificate is None or authentication is None):
        raise ValueError('Non-loopback Prometheus listeners require TLS and HTTP authentication')

    scrape_host = host(os.environ.get('DUGRES_PROMETHEUS_SCRAPE_HOST', 'exporter'), 'DUGRES_PROMETHEUS_SCRAPE_HOST')
    scrape_port = port('DUGRES_PROMETHEUS_SCRAPE_PORT', 9187)
    scrape_user = clean(os.environ.get('DUGRES_PROMETHEUS_SCRAPE_USERNAME', 'metrics'), 'DUGRES_PROMETHEUS_SCRAPE_USERNAME')
    if ':' in scrape_user or len(scrape_user.encode('utf-8')) > 128:
        raise ValueError('The scrape HTTP username must not contain a colon or exceed 128 UTF-8 bytes')
    scrape_password = password('DUGRES_PROMETHEUS_SCRAPE_PASSWORD_FILE')
    scrape_ca = regular_path(os.environ.get('DUGRES_PROMETHEUS_SCRAPE_CA_FILE', ''), 'DUGRES_PROMETHEUS_SCRAPE_CA_FILE')
    password_file = state / 'scrape.password'
    private_text(password_file, scrape_password + '\n')
    target = ('[' + scrape_host + ']' if ':' in scrape_host else scrape_host) + ':' + str(scrape_port)
    rules = state / 'alerts.yml'
    # JSON is valid YAML and preserves the nested group/rule structure without
    # constructing indentation from independent strings.
    private_text(rules, json.dumps({'groups': [{'name': 'dugres', 'interval': '15s',
        'rules': [{'alert': 'DugresDatabaseUnavailable',
                   'expr': 'up{job="dugres"} == 0 or pg_up{job="dugres"} == 0',
                   'for': '30s', 'labels': {'severity': 'critical'},
                   'annotations': {'summary': 'DUGRES database metrics are unavailable'}}]}]}, indent=2) + '\n')
    config = state / 'prometheus.yml'
    private_text(config, 'global:\n  scrape_interval: 15s\n  scrape_timeout: 10s\n  evaluation_interval: 15s\n'
                        'rule_files:\n- ' + json.dumps(str(rules)) + '\n'
                        'scrape_configs:\n- job_name: dugres\n  scheme: https\n'
                        '  static_configs:\n  - targets: [' + json.dumps(target) + ']\n'
                        '  basic_auth:\n    username: ' + json.dumps(scrape_user) + '\n'
                        '    password_file: ' + json.dumps(str(password_file)) + '\n'
                        '  tls_config:\n    ca_file: ' + json.dumps(str(scrape_ca)) + '\n')
    endpoint = '[' + listen + ']' if ':' in listen else listen
    command = [binary('DUGRES_PROMETHEUS_BIN', 'prometheus'), '--config.file=' + str(config),
               '--storage.tsdb.path=' + str(data), '--storage.tsdb.retention.time=12h',
               '--storage.tsdb.retention.size=1GB',
               f'--web.listen-address={endpoint}:{port("DUGRES_PROMETHEUS_LISTEN_PORT", 9090)}']
    if certificate or authentication:
        web = state / 'web.yml'
        text = ''
        if certificate:
            text += 'tls_server_config:\n  cert_file: ' + json.dumps(str(certificate[0])) + '\n'
            text += '  key_file: ' + json.dumps(str(certificate[1])) + '\n'
        if authentication:
            text += 'basic_auth_users:\n  ' + json.dumps(authentication[0]) + ': ' + json.dumps(authentication[1]) + '\n'
        private_text(web, text)
        command.append('--web.config.file=' + str(web))
    return command, child_environment()


def backup(arguments: list[str]) -> tuple[list[str], dict[str, str]]:
    filename = os.environ.get('DUGRES_BACKUP_CONFIG_FILE', '')
    if not filename:
        raise ValueError('DUGRES_BACKUP_CONFIG_FILE must identify an explicit pgBackRest configuration')
    source = absolute_path(filename, 'DUGRES_BACKUP_CONFIG_FILE')
    text = read_regular(source, 'DUGRES_BACKUP_CONFIG_FILE')
    if not text.strip():
        raise ValueError('DUGRES_BACKUP_CONFIG_FILE must not be empty')
    for argument in arguments:
        clean(argument, 'backup argument')
        option = argument.split('=', 1)[0].casefold()
        name = option[2:] if option.startswith('--') else ''
        name = name.removeprefix('no-').removeprefix('reset-')
        name = re.sub(r'^(repo|pg)[0-9]+-', r'\1-', name)
        if option.startswith(('--config', '--no-config', '--reset-config')) or \
                option.endswith(('-password', '-cipher-pass', '-passphrase', '-key', '-key-secret', '-token')) or \
                name and any(candidate.startswith(name) for candidate in BACKUP_PRIVATE_OPTIONS):
            raise ValueError('Supply backup configuration and credentials through the mounted configuration file')
    state = state_directory('backup')
    config = state / 'pgbackrest.conf'
    private_text(config, text)
    environment = child_environment()
    for name in list(environment):
        if name.startswith('PGBACKREST_'):
            environment.pop(name, None)
    passfile = os.environ.get('DUGRES_BACKUP_PGPASSFILE', '')
    if passfile:
        contents = read_regular(absolute_path(passfile, 'DUGRES_BACKUP_PGPASSFILE'), 'DUGRES_BACKUP_PGPASSFILE')
        private_text(state / 'pgpass', contents)
        environment['PGPASSFILE'] = str(state / 'pgpass')
    return [binary('DUGRES_BACKUP_BIN', 'pgbackrest'), '--config=' + str(config), *arguments], environment


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', choices=['pooler', 'exporter', 'prometheus', 'backup', 'pgbackrest'])
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.service not in {'backup', 'pgbackrest'} and args.arguments:
        parser.error('Only the backup service accepts additional command arguments')
    if os.geteuid() == 0:
        raise ValueError('Run companion services as the database user')
    if args.service == 'pooler':
        command, environment = pooler()
    elif args.service == 'exporter':
        command, environment = exporter()
    elif args.service == 'prometheus':
        command, environment = prometheus()
    else:
        command, environment = backup(args.arguments)
    os.execvpe(command[0], command, environment)
    return 1


if __name__ == '__main__':
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, ssl.SSLError) as error:
        print('dugres-service: ' + str(error), file=sys.stderr)
        sys.exit(1)

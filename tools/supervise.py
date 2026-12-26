#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Initialize PostgreSQL and supervise its companion query engine."""

from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time

from backup_manager import configure as configure_backup


STOP = False


def log(message: str) -> None:
    print(f"dugres: {message}", file=sys.stderr, flush=True)


def request_stop(_signum: int, _frame: object) -> None:
    global STOP
    STOP = True


def positive_integer(name: str, default: int) -> int:
    value = os.environ.get(name, str(default))
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def absolute_path(name: str, default: str) -> Path:
    value = os.environ.get(name, default)
    path = Path(value)
    if not path.is_absolute() or any(c in value for c in ("\n", "\r", "\x00")):
        raise ValueError(f"{name} must be a valid absolute path")
    return path


def admin_user() -> str:
    value = os.environ.get("DUGRES_ADMIN_USER", "postgres")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value):
        raise ValueError("DUGRES_ADMIN_USER must be a simple PostgreSQL role name")
    return value


def engine_command(socket: Path, memory: int) -> list[str]:
    backlog = positive_integer("DUGRES_LISTEN_BACKLOG", 64)
    if backlog > 4096:
        raise ValueError("DUGRES_LISTEN_BACKLOG must be between 1 and 4096")
    command = [str(absolute_path("DUGRES_ENGINE_BIN", "/opt/dugres/bin/vexd")), "--socket", str(socket),
               "--memory-limit", str(memory), "--listen-backlog", str(backlog)]
    spill = os.environ.get("DUGRES_SPILL_DIR", "")
    if spill:
        path = Path(spill)
        if not path.is_absolute() or any(c in spill for c in ("\n", "\r", "\x00")):
            raise ValueError("DUGRES_SPILL_DIR must be a valid absolute path")
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            metadata = os.fstat(descriptor)
            if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
                raise ValueError("DUGRES_SPILL_DIR must be owned by the database user with mode 0700")
        finally:
            os.close(descriptor)
        limit = positive_integer("DUGRES_SPILL_LIMIT", 1073741824)
        if not 65536 <= limit <= (1 << 40):
            raise ValueError("DUGRES_SPILL_LIMIT must be between 65536 bytes and 1 TiB")
        command += ["--spill-dir", str(path), "--spill-limit", str(limit)]
    return command


def terminate(process: subprocess.Popen, timeout: float = 30) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def atomic_bytes(path: Path, contents: bytes) -> None:
    """Publish bootstrap state only after its file and parent directory sync."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=".dugres-bootstrap-", delete=False) as output:
            temporary = Path(output.name)
            output.write(contents)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_text(path: Path, contents: str) -> None:
    atomic_bytes(path, contents.encode("utf-8"))


def private_runtime_directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise ValueError("runtime secret directories must be private and owned by the database user")
    finally:
        os.close(descriptor)


def postgres_command(data: Path, socket: Path, port: int, backup=None) -> list[str]:
    command = [
        "postgres", "-D", str(data),
        "-c", "config_file=" + str(absolute_path("DUGRES_CONFIG_FILE", "/opt/dugres/etc/postgresql.conf.template")),
        "-c", f"unix_socket_directories={socket.parent}",
        "-c", f"port={port}",
        "-c", f"dugres.socket_path={socket}",
        "-c", "dugres.archive_dir=" + str(absolute_path("DUGRES_ARCHIVE_DIR", "/var/lib/dugres/archive")),
        "-c", "pg_partman_bgw.role=" + admin_user(),
    ]
    cert = os.environ.get("DUGRES_TLS_CERT_FILE", "")
    key = os.environ.get("DUGRES_TLS_KEY_FILE", "")
    if bool(cert) != bool(key):
        raise ValueError("DUGRES_TLS_CERT_FILE and DUGRES_TLS_KEY_FILE must be configured together")
    if cert:
        tls = socket.parent / "tls"
        private_runtime_directory(tls)
        for setting, filename in (("DUGRES_TLS_CERT_FILE", "server.crt"), ("DUGRES_TLS_KEY_FILE", "server.key")):
            contents = absolute_path(setting, "").read_text(encoding="ascii")
            # Read-only secrets can have platform-specific mount permissions.
            # PostgreSQL reads a private, atomically published runtime copy.
            atomic_text(tls / filename, contents)
        command += ["-c", "ssl=on", "-c", f"ssl_cert_file={tls / 'server.crt'}",
                    "-c", f"ssl_key_file={tls / 'server.key'}"]
        if os.environ.get("DUGRES_TLS_CA_FILE"):
            command += ["-c", "ssl_ca_file=" + str(absolute_path("DUGRES_TLS_CA_FILE", ""))]
    key = os.environ.get("DUGRES_SEGMENT_KEY_FILE")
    if key:
        source = absolute_path("DUGRES_SEGMENT_KEY_FILE", "")
        descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != 32 or metadata.st_mode & 0o022:
                raise ValueError("DUGRES_SEGMENT_KEY_FILE must be a 32-byte regular file without group or other write permission")
            with os.fdopen(descriptor, "rb") as mounted:
                descriptor = -1
                contents = mounted.read(33)
            if len(contents) != 32:
                raise ValueError("DUGRES_SEGMENT_KEY_FILE changed while being read")
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        keys = socket.parent / "keys"
        private_runtime_directory(keys)
        atomic_bytes(keys / "segment.key", contents)
        command.extend(["-c", f"dugres.segment_key_file={keys / 'segment.key'}"])
    if backup is not None:
        command.extend(backup.postgres_settings())
    return command


def psql_command(socket: Path, port: int, database: str) -> list[str]:
    return ["psql", "-X", "--no-password", "--set=ON_ERROR_STOP=1", "--host", str(socket.parent),
            "--port", str(port), "--username", admin_user(), "--dbname", database]


def wait_ready(process: subprocess.Popen, socket: Path, port: int) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if STOP:
            raise RuntimeError("initialization interrupted")
        if process.poll() is not None:
            raise RuntimeError("PostgreSQL stopped during initialization")
        result = subprocess.run(
            ["pg_isready", "-q", "-h", str(socket.parent), "-p", str(port), "-U", admin_user()],
            check=False, timeout=5,
        )
        if result.returncode == 0:
            return
        time.sleep(0.2)
    raise RuntimeError("PostgreSQL initialization timed out")


def read_password(setting: str) -> str:
    filename = os.environ.get(setting, "")
    if not filename:
        raise ValueError(f"set {setting} to a readable password secret")
    password = Path(filename).read_text(encoding="utf-8").rstrip("\r\n")
    if len(password) < 16 or "\n" in password or "\r" in password or "\x00" in password:
        raise ValueError("the password secret must contain one line of at least 16 characters")
    if password.casefold() in {"change-me", "password", "changeme", "change-me-change-me", "passwordpassword"}:
        raise ValueError("replace the example password with a private password")
    return password


def read_initial_password() -> str:
    return read_password("DUGRES_PASSWORD_FILE")


def development_schema_sql() -> str:
    """Use the selected PostgreSQL installation's checked migration asset."""
    result = subprocess.run(["pg_config", "--sharedir"], text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=False)
    shared = Path(result.stdout.strip())
    if result.returncode or not shared.is_absolute():
        raise RuntimeError("cannot locate the selected PostgreSQL extension assets with pg_config --sharedir")
    migration = shared / "extension" / "dugres-development-schema.sql"
    if migration.is_symlink() or not migration.is_file():
        raise RuntimeError("the current DUGRES development schema SQL is missing; install the rebuilt "
                           "extension assets for this PostgreSQL prefix before starting the volume")
    statement = migration.read_text(encoding="utf-8")
    if not statement.strip():
        raise RuntimeError("the installed DUGRES development schema SQL is empty; reinstall the extension assets")
    return statement


def bootstrap(data: Path, socket: Path, port: int, backup=None) -> None:
    marker = data / ".dugres-initialized"
    extension_marker = data / ".dugres-runtime-extensions"
    extension_marker_contents = b"DUGRES runtime extensions initialized\n"
    extensions_initialized = extension_marker.exists()
    if extension_marker.is_symlink() or (extensions_initialized and not extension_marker.is_file()):
        raise RuntimeError("the runtime extension marker must be a regular file")
    if extensions_initialized and extension_marker.read_bytes() != extension_marker_contents:
        raise RuntimeError("the runtime extension marker has unexpected contents; inspect it before retrying")
    initialized = marker.exists()
    monitor_configured = bool(os.environ.get("DUGRES_MONITOR_PASSWORD_FILE"))
    if initialized:
        if not (data / "PG_VERSION").is_file():
            raise RuntimeError("the initialization marker exists but PG_VERSION is missing")
        if (data / "PG_VERSION").read_text(encoding="ascii").strip() != "18":
            raise RuntimeError("this image requires a PostgreSQL 18 data directory")
        if marker.read_text(encoding="utf-8") != "DUGRES 0.2 initialization completed\n":
            raise RuntimeError("this storage version requires a new data directory; migrate legacy tables by logical export and reload")

    # CREATE EXTENSION IF NOT EXISTS does not reconcile development additions
    # on an existing extension. Validate/migrate every boot under the private
    # Unix socket, including volumes whose older marker already exists.
    schema_statement = development_schema_sql()

    password = None if initialized else read_initial_password()
    monitor_password = read_password("DUGRES_MONITOR_PASSWORD_FILE") if monitor_configured else None
    if not (data / "PG_VERSION").exists():
        if any(data.iterdir()):
            raise RuntimeError("PGDATA is not empty and has no PG_VERSION; inspect it before retrying")
        subprocess.run(
            ["initdb", "-D", str(data), "--username=" + admin_user(), "--encoding=UTF8", "--locale=C",
             "--auth-local=peer", "--auth-host=scram-sha-256", "--no-instructions"],
            check=True,
        )
    if (data / "PG_VERSION").read_text(encoding="ascii").strip() != "18":
        raise RuntimeError("this image requires a PostgreSQL 18 data directory")

    hba = data / "pg_hba.conf"
    hba_contents = hba.read_text(encoding="utf-8")
    if os.environ.get("DUGRES_TLS_CERT_FILE") and "# DUGRES TLS-only connections" not in hba_contents:
        hba_contents = ("# DUGRES TLS-only connections\n"
                        "hostnossl all all 0.0.0.0/0 reject\n"
                        "hostnossl all all ::/0 reject\n" + hba_contents)
        atomic_text(hba, hba_contents)
    if "# DUGRES container connections" not in hba_contents:
        atomic_text(hba, hba_contents + "\n# DUGRES container connections\n"
                    "host all all 0.0.0.0/0 scram-sha-256\n"
                    "host all all ::/0 scram-sha-256\n")

    # Bootstrap listens only on a private Unix socket. The password is passed to
    # psql through its environment and quoted by psql, never inserted into SQL.
    process = subprocess.Popen(postgres_command(data, socket, port, backup) + [
        "-c", "listen_addresses=", "-c", "log_statement=none", "-c", "log_min_error_statement=panic",
    ])
    try:
        wait_ready(process, socket, port)
        bootstrap_environment = os.environ.copy()
        statement = "\\set QUIET 1\nSET pg_stat_statements.track_utility = off;\nSET pgaudit.log = 'none';\n"
        if not initialized:
            bootstrap_environment["DUGRES_BOOTSTRAP_PASSWORD"] = password
            statement += r"""
\getenv application_password DUGRES_BOOTSTRAP_PASSWORD
SELECT format('CREATE ROLE %I LOGIN', 'dugres')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'dugres') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L', 'dugres', :'application_password') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', 'dugres', 'dugres')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'dugres') \gexec
"""
        if monitor_configured:
            bootstrap_environment["DUGRES_BOOTSTRAP_MONITOR_PASSWORD"] = monitor_password
            statement += r"""
\getenv monitor_password DUGRES_BOOTSTRAP_MONITOR_PASSWORD
SELECT format('CREATE ROLE %I LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', 'dugres_monitor')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'dugres_monitor') \gexec
DO $monitor_privileges$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'dugres_monitor'
               AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
       OR EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
                  JOIN pg_roles granted ON granted.oid = m.roleid
                  WHERE r.rolname = 'dugres_monitor'
                    AND (granted.rolname <> 'pg_monitor' OR m.admin_option))
       OR EXISTS (SELECT FROM pg_shdepend d JOIN pg_roles r ON r.oid = d.refobjid
                  WHERE r.rolname = 'dugres_monitor' AND d.refclassid = 'pg_authid'::regclass
                    AND NOT (d.dbid = 0 AND d.classid = 'pg_database'::regclass
                             AND d.objid = (SELECT oid FROM pg_database WHERE datname = 'dugres')
                             AND d.objsubid = 0 AND d.deptype = 'a'))
       OR EXISTS (SELECT FROM pg_database db
                  CROSS JOIN LATERAL aclexplode(coalesce(db.datacl, acldefault('d', db.datdba))) a
                  JOIN pg_roles r ON r.rolname = 'dugres_monitor'
                  WHERE a.grantor = r.oid
                     OR (a.grantee = r.oid AND (db.datname <> 'dugres'
                                               OR a.privilege_type <> 'CONNECT'
                                               OR a.is_grantable))) THEN
        RAISE EXCEPTION 'existing DUGRES monitor role has unexpected privileges';
    END IF;
END;
$monitor_privileges$;
SELECT format('ALTER ROLE %I LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', 'dugres_monitor', :'monitor_password') \gexec
GRANT pg_monitor TO dugres_monitor WITH INHERIT TRUE;
GRANT CONNECT ON DATABASE dugres TO dugres_monitor;
"""
        result = subprocess.run(psql_command(socket, port, "postgres"), input=statement, text=True,
                                env=bootstrap_environment, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, check=False)
        bootstrap_environment.pop("DUGRES_BOOTSTRAP_PASSWORD", None)
        bootstrap_environment.pop("DUGRES_BOOTSTRAP_MONITOR_PASSWORD", None)
        del password
        del monitor_password
        if result.returncode:
            raise RuntimeError("database role initialization failed; password output was suppressed")
        if not initialized or not extensions_initialized:
            subprocess.run(psql_command(socket, port, "dugres"),
                           input="SET pgaudit.log = 'none';\n"
                                 "CREATE EXTENSION IF NOT EXISTS dugres;\n"
                                 "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;\n"
                                 "CREATE EXTENSION IF NOT EXISTS pgaudit;\n"
                                 "CREATE EXTENSION IF NOT EXISTS vector;\n"
                                 "CREATE EXTENSION IF NOT EXISTS hypopg;\n"
                                 "CREATE EXTENSION IF NOT EXISTS pg_cron;\n"
                                 "GRANT USAGE ON SCHEMA cron TO dugres;\n"
                                 "CREATE SCHEMA IF NOT EXISTS partman;\n"
                                 "CREATE EXTENSION IF NOT EXISTS pg_partman SCHEMA partman;\n",
                           text=True, check=True)
        subprocess.run(psql_command(socket, port, "dugres"),
                       input="SET pgaudit.log = 'none';\nSET pg_stat_statements.track_utility = off;\n" + schema_statement,
                       text=True, stdout=subprocess.DEVNULL, check=True)
        log("development schema validated")
        if backup is not None:
            backup.initialize()
    finally:
        terminate(process)
    if process.returncode != 0:
        raise RuntimeError("PostgreSQL did not shut down cleanly after database initialization")
    if not extensions_initialized:
        atomic_bytes(extension_marker, extension_marker_contents)
        log("runtime extensions initialized")
    if not initialized:
        atomic_text(marker, "DUGRES 0.2 initialization completed\n")
        log("database initialization completed")


def run() -> int:
    if os.geteuid() == 0:
        raise RuntimeError("run this image as its postgres user")
    data = Path(os.environ.get("PGDATA", "/var/lib/postgresql/data"))
    socket = Path(os.environ.get("DUGRES_SOCKET", "/var/run/dugres/vexd.sock"))
    if not data.is_absolute() or not socket.is_absolute():
        raise ValueError("PGDATA and DUGRES_SOCKET must be absolute paths")
    if any(character in str(socket) for character in ("\n", "\r", "\x00")):
        raise ValueError("DUGRES_SOCKET contains an invalid character")
    memory = positive_integer("DUGRES_MEMORY_LIMIT", 268435456)
    if not (8 << 20) <= memory <= (1 << 40):
        raise ValueError("DUGRES_MEMORY_LIMIT must be between 8 MiB and 1 TiB")
    port = positive_integer("PGPORT", 5432)
    if port > 65535:
        raise ValueError("PGPORT must be at most 65535")
    data.mkdir(parents=True, exist_ok=True)
    socket.parent.mkdir(parents=True, exist_ok=True)
    data.chmod(0o700)
    socket.parent.chmod(0o700)
    absolute_path("DUGRES_ARCHIVE_DIR", "/var/lib/dugres/archive").mkdir(mode=0o700, parents=True, exist_ok=True)
    flight_setting = os.environ.get("DUGRES_FLIGHT_ENABLED", "0")
    if flight_setting not in {"0", "1"}:
        raise ValueError("DUGRES_FLIGHT_ENABLED must be 0 or 1")
    worker_command = engine_command(socket, memory)
    backup = configure_backup(data, socket.parent, port, admin_user())
    bootstrap(data, socket, port, backup)
    if STOP:
        return 0

    postgres = subprocess.Popen(postgres_command(data, socket, port, backup))
    engine: subprocess.Popen | None = None
    flight: subprocess.Popen | None = None
    backup_process: subprocess.Popen | None = None
    backup_restart_after = 0.0
    backup_backoff = 0.25
    backup_started = 0.0
    flight_restart_after = 0.0
    flight_backoff = 0.25
    flight_started = 0.0
    restart_after = 0.0
    backoff = 0.25
    engine_started = 0.0
    log("starting PostgreSQL and the query engine")
    try:
        if backup is not None:
            wait_ready(postgres, socket, port)
        while not STOP and postgres.poll() is None:
            now = time.monotonic()
            if engine is not None and engine.poll() is not None:
                log(f"query engine exited with status {engine.returncode}; scheduling restart")
                if now - engine_started > 30:
                    backoff = 0.25
                restart_after = now + backoff
                backoff = min(backoff * 2, 10.0)
                engine = None
            if engine is None and now >= restart_after:
                engine = subprocess.Popen(worker_command)
                engine_started = now
            if flight_setting == "1":
                if flight is not None and flight.poll() is not None:
                    log(f"Flight SQL exited with status {flight.returncode}; scheduling restart")
                    if now - flight_started > 30:
                        flight_backoff = 0.25
                    flight_restart_after = now + flight_backoff
                    flight_backoff = min(flight_backoff * 2, 10.0)
                    flight = None
                if flight is None and now >= flight_restart_after:
                    flight = subprocess.Popen([str(absolute_path("DUGRES_FLIGHT_BIN", "/opt/dugres/bin/dugres-flight"))])
                    flight_started = now
            if backup is not None:
                if backup_process is not None and backup_process.poll() is not None:
                    log(f"backup scheduler exited with status {backup_process.returncode}; scheduling restart")
                    if now - backup_started > 30:
                        backup_backoff = 0.25
                    backup_restart_after = now + backup_backoff
                    backup_backoff = min(backup_backoff * 2, 10.0)
                    backup_process = None
                if backup_process is None and now >= backup_restart_after:
                    backup_process = subprocess.Popen([
                        sys.executable, str(Path(__file__).with_name("backup_manager.py")), "run"])
                    backup_started = now
            time.sleep(0.1)
        if STOP:
            log("stopping database processes")
            return 0
        log(f"PostgreSQL exited with status {postgres.returncode}")
        return postgres.returncode if postgres.returncode and postgres.returncode > 0 else 1
    finally:
        if backup_process is not None:
            terminate(backup_process)
        if flight is not None:
            terminate(flight, timeout=5)
        terminate(postgres)
        if engine is not None:
            terminate(engine, timeout=5)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    os.umask(0o077)
    try:
        sys.exit(run())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        log(str(error))
        sys.exit(1)

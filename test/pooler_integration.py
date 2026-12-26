#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the actual PgBouncer binary against a disposable PostgreSQL server."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time

import pg8000.native


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-prefix", type=Path, default=Path("/workspace/scratch/dugres-package/artifacts/opt/pg"))
    parser.add_argument("--pooler-bin", type=Path, default=Path("/workspace/scratch/dugres-pooler/bin/pgbouncer"))
    parser.add_argument("--work-root", type=Path, default=Path("/dev/shm/dugres-pooler-build"))
    parser.add_argument("--report-dir", type=Path, default=Path(__file__).resolve().parents[1] / "reports/components")
    args = parser.parse_args()
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    require(args.pooler_bin.is_file(), "The actual PgBouncer binary is missing")
    require(os.geteuid() != 0, "Run the disposable PostgreSQL test as the task user")
    for port in (55438, 56438):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
    work = Path(tempfile.mkdtemp(prefix="integration.", dir=args.work_root))
    work.chmod(0o700)
    pgdata, pgsocket, poolsocket = [work / name for name in ("data", "pgsocket", "poolsocket")]
    pgsocket.mkdir(mode=0o700)
    poolsocket.mkdir(mode=0o700)
    pglog, poollog = work / "postgres.log", work / "pgbouncer.log"
    app_password, admin_password = secrets.token_hex(32), secrets.token_hex(32)
    sensitive = [app_password, admin_password]
    environment = os.environ.copy()
    for key in ("PGPASSWORD", "PGSERVICE", "PGSERVICEFILE", "PGPASSFILE"):
        environment.pop(key, None)
    environment["LD_LIBRARY_PATH"] = str(args.pg_prefix / "lib") + ":" + environment.get("LD_LIBRARY_PATH", "")
    report = {"recorded_at": datetime.now(timezone.utc).isoformat(), "status": "failed",
              "scope": "native development integration; no release artifact", "checks": {}}
    pooler = None
    log_output = None
    connections = []

    def command(arguments, **kwargs):
        return subprocess.run([str(x) for x in arguments], env=environment, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kwargs)

    def redact(message):
        for value in sensitive:
            message = message.replace(value, "<redacted>")
        return message

    def app_connection(password=None, tls=True):
        context = ssl.create_default_context(cafile=str(work / "server.crt")) if tls else False
        return pg8000.native.Connection(user="pooler_app", database="pooler_fixture",
            host="127.0.0.1", port=56438, password=app_password if password is None else password,
            ssl_context=context, timeout=10)

    try:
        report["postgresql"] = command([args.pg_prefix / "bin/postgres", "--version"]).stdout.decode().strip()
        report["pgbouncer"] = command([args.pooler_bin, "--version"]).stdout.decode().strip()
        report["binary_sha256"] = hashlib.sha256(args.pooler_bin.read_bytes()).hexdigest()
        command([args.pg_prefix / "bin/initdb", "-D", pgdata, "--auth-local=trust",
                 "--auth-host=scram-sha-256", "--no-locale", "--encoding=UTF8"])
        with (pgdata / "postgresql.conf").open("a") as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport=55438\nunix_socket_directories='{pgsocket}'\n"
                         "password_encryption='scram-sha-256'\nlog_statement='none'\n"
                         "log_min_error_statement='panic'\ntimezone='UTC'\nlog_timezone='UTC'\n")
        command([args.pg_prefix / "bin/pg_ctl", "-D", pgdata, "-l", pglog, "-w", "start"])
        admin = pg8000.native.Connection(user=getpass.getuser(), database="postgres",
                                        unix_sock=str(pgsocket / ".s.PGSQL.55438"), ssl_context=False)
        connections.append(admin)
        for role, password in (("pooler_app", app_password), ("pooler_admin", admin_password)):
            admin.run("CREATE ROLE " + role + " LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD "
                      + pg8000.native.literal(password))
        admin.run("CREATE DATABASE pooler_fixture OWNER pooler_app")
        verifiers = admin.run("SELECT rolname, rolpassword FROM pg_authid WHERE rolname IN ('pooler_app','pooler_admin') ORDER BY rolname")
        require(len(verifiers) == 2 and all(value.startswith("SCRAM-SHA-256$") for _, value in verifiers),
                "PostgreSQL did not create actual SCRAM verifiers")
        sensitive.extend(value for _, value in verifiers)
        auth = work / "users.txt"
        auth.write_text("".join(f'"{role}" "{value}"\n' for role, value in verifiers))
        auth.chmod(0o600)
        hba = work / "pooler_hba.conf"
        hba.write_text("local pgbouncer pooler_admin scram-sha-256\n"
                       "host pgbouncer all 127.0.0.1/32 reject\n"
                       "host all pooler_app 127.0.0.1/32 scram-sha-256\n"
                       "local all all reject\nhost all all 127.0.0.1/32 reject\n")
        command(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-keyout", work / "server.key", "-out", work / "server.crt", "-subj", "/CN=localhost",
                 "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"])
        (work / "server.key").chmod(0o600)
        config = work / "pgbouncer.ini"
        config.write_text(f"""[databases]
pooler_fixture = host=127.0.0.1 port=55438 dbname=pooler_fixture
[pgbouncer]
listen_addr = 127.0.0.1
listen_port = 56438
unix_socket_dir = {poolsocket}
unix_socket_mode = 0700
auth_type = hba
auth_hba_file = {hba}
auth_file = {auth}
admin_users = pooler_admin
pool_mode = transaction
default_pool_size = 2
reserve_pool_size = 0
max_client_conn = 32
max_prepared_statements = 100
client_tls_sslmode = require
client_tls_cert_file = {work / 'server.crt'}
client_tls_key_file = {work / 'server.key'}
server_tls_sslmode = disable
log_connections = 0
log_disconnections = 0
log_pooler_errors = 1
stats_period = 0
""")
        config.chmod(0o600)
        log_output = poollog.open("wb")
        pooler = subprocess.Popen([str(args.pooler_bin), str(config)], env=environment,
                                  stdout=log_output, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pooler.poll() is not None:
                raise RuntimeError("Actual PgBouncer process exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", 56438), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        first = app_connection()
        connections.append(first)
        require(first.run("SELECT current_user, rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname=current_user")
                == [["pooler_app", False, False, False]], "Application role has excessive PostgreSQL privileges")
        report["checks"]["scram_valid_password_and_non_superuser_application"] = True
        report["checks"]["tls_certificate_and_hostname_verified"] = True
        for label, password, tls in (("scram_invalid_password_rejected", secrets.token_hex(32), True),
                                     ("plaintext_client_rejected", app_password, False)):
            try:
                unexpected = app_connection(password, tls)
            except Exception:
                report["checks"][label] = True
            else:
                unexpected.close()
                raise AssertionError(label + " did not reject the connection")
        first.run("CREATE TABLE pooler_rows(id integer PRIMARY KEY, marker text NOT NULL)")
        first.run("BEGIN")
        first.run("INSERT INTO pooler_rows VALUES(1,'committed')")
        first.run("COMMIT")
        first.run("BEGIN")
        first.run("INSERT INTO pooler_rows VALUES(2,'rolled back')")
        first.run("ROLLBACK")
        require(first.run("SELECT id,marker FROM pooler_rows ORDER BY id") == [[1, "committed"]],
                "Transaction commit or rollback changed database contents")
        report["checks"]["commit_and_rollback"] = True
        barrier = threading.Barrier(6)

        def concurrent_query(index):
            connection = app_connection()
            try:
                barrier.wait(timeout=10)
                connection.run("BEGIN")
                pid = connection.run("SELECT pg_backend_pid()")[0][0]
                connection.run("INSERT INTO pooler_rows VALUES(:id,'concurrent')", id=index + 10)
                connection.run("SELECT pg_sleep(0.05)")
                connection.run("COMMIT")
                return pid
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=6) as workers:
            pids = list(workers.map(concurrent_query, range(6)))
        require(len(set(pids)) <= 2, "Concurrent transactions exceeded the actual two-server pool")
        require(first.run("SELECT count(*) FROM pooler_rows WHERE marker='concurrent'") == [[6]],
                "Concurrent pooled transactions lost rows")
        report["checks"]["six_concurrent_clients_on_two_backend_connections"] = True
        report["observed_backend_connections"] = len(set(pids))
        second = app_connection()
        connections.append(second)
        left = first.prepare("SELECT :value::integer + 1")
        right = second.prepare("SELECT :value::integer * 2")
        for number in range(8):
            require(left.run(value=number) == [[number + 1]], "First named prepared statement changed result")
            require(right.run(value=number) == [[number * 2]], "Second named prepared statement changed result")
        left.close()
        right.close()
        report["checks"]["named_protocol_prepared_statements_across_transaction_pooling"] = True
        console = pg8000.native.Connection(user="pooler_admin", password=admin_password, database="pgbouncer",
            unix_sock=str(poolsocket / ".s.PGSQL.56438"), ssl_context=False, timeout=5)
        connections.append(console)
        configuration = console.run("SHOW CONFIG")
        require(any(row[0] == "pool_mode" and row[1] == "transaction" for row in configuration),
                "Actual PgBouncer console does not report transaction pooling")
        require(oct(poolsocket.stat().st_mode & 0o777) == "0o700", "Private admin socket directory has broad permissions")
        try:
            prohibited = pg8000.native.Connection(user="pooler_admin", password=admin_password, database="pgbouncer",
                host="127.0.0.1", port=56438, ssl_context=ssl.create_default_context(cafile=str(work / "server.crt")), timeout=5)
        except Exception:
            report["checks"]["admin_console_private_socket_only"] = True
        else:
            prohibited.close()
            raise AssertionError("Pooler admin console accepted a TCP connection")
        report["status"] = "passed"
    except Exception as error:
        report["error"] = redact(str(error))
    finally:
        for connection in reversed(connections):
            try:
                connection.close()
            except Exception:
                pass
        if pooler is not None and pooler.poll() is None:
            pooler.terminate()
            try:
                pooler.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pooler.kill()
                pooler.wait()
        if log_output is not None:
            log_output.close()
        if (pgdata / "postmaster.pid").exists():
            try:
                command([args.pg_prefix / "bin/pg_ctl", "-D", pgdata, "-m", "fast", "-w", "stop"])
            except Exception:
                report["status"] = "failed"
                report["error"] = "Disposable PostgreSQL server did not stop cleanly"
        leaked = False
        for source, name in ((pglog, "pooler-postgres.log"), (poollog, "pooler-server.log")):
            if source.exists():
                original = source.read_text(errors="replace")
                leaked |= any(value in original for value in sensitive)
                (args.report_dir / name).write_text(redact(original))
        if leaked:
            report["status"] = "failed"
            report["error"] = "An authentication secret appeared in a temporary server log; persisted evidence was redacted"
        report["checks"]["authentication_secrets_absent_from_server_logs"] = not leaked
        report["disposable_servers_stopped"] = not (pgdata / "postmaster.pid").exists() and (pooler is None or pooler.poll() is not None)
        if report["disposable_servers_stopped"]:
            shutil.rmtree(work)
        (args.report_dir / "pooler-test.json").write_text(json.dumps(report, indent=2) + "\n")
    require(report["status"] == "passed", report.get("error", "Actual pooler integration failed"))
    build_report = args.report_dir / "pooler-build.json"
    if build_report.is_file():
        built = json.loads(build_report.read_text())
        require(built["sha256"] == report["binary_sha256"], "Tested PgBouncer binary differs from recorded build")
        built["integration_verified"] = True
        build_report.write_text(json.dumps(built, indent=2) + "\n")
    print("Actual PgBouncer SCRAM, TLS, transaction pooling and prepared statement tests passed")


if __name__ == "__main__":
    main()

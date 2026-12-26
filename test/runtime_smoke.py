#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise a built DUGRES runtime image using disposable Docker containers."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import uuid


class SmokeFailure(RuntimeError):
    """A runtime check failed; command output is deliberately kept private."""


class Docker:
    def __init__(self, endpoint: str) -> None:
        if not endpoint.startswith("unix:///"):
            raise SmokeFailure("the Docker endpoint must be an absolute Unix socket")
        self.command = ["docker", f"--host={endpoint}"]
        self.environment = os.environ.copy()
        for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            self.environment.pop(key, None)

    def run(self, arguments: list[str], *, description: str, check: bool = True,
            input_text: str | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(self.command + arguments, input=input_text, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=self.environment, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SmokeFailure(f"{description} could not complete") from error
        if check and result.returncode:
            raise SmokeFailure(f"{description} failed with exit status {result.returncode}")
        return result


def passed(description: str) -> None:
    print(f"PASS: {description}", flush=True)


def wait_health(docker: Docker, container: str, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = docker.run(["exec", container, "dugres-ctl", "health"],
                            description="runtime health query", check=False, timeout=5)
        if result.returncode == 0:
            return
        time.sleep(0.2)
    raise SmokeFailure("PostgreSQL and companion engine did not become healthy")


def sql(docker: Docker, container: str, statement: str) -> str:
    result = docker.run([
        "exec", "-i", container, "psql", "-X", "--no-password", "--set=ON_ERROR_STOP=1",
        "--host", "/var/run/dugres", "--username", "postgres", "--dbname", "dugres",
        "--no-align", "--tuples-only", "--quiet",
    ], input_text=statement, description="runtime SQL query", timeout=10)
    return result.stdout.strip()


def engine_pid(docker: Docker, container: str, *, kill: bool = False) -> int:
    statement = """import os
from pathlib import Path
import signal
matches = []
for process in Path('/proc').iterdir():
    if not process.name.isdecimal():
        continue
    try:
        executable = os.readlink(process / 'exe')
        arguments = (process / 'cmdline').read_bytes().split(bytes([0]))
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        continue
    if executable == '/opt/dugres/bin/vexd' and arguments[0] == b'/opt/dugres/bin/vexd':
        matches.append(int(process.name))
if len(matches) != 1:
    raise SystemExit(1)
pid = matches[0]
"""
    if kill:
        statement += "os.kill(pid, signal.SIGKILL)\n"
    statement += "print(pid)\n"
    result = docker.run(["exec", "-i", container, "python3", "-"], input_text=statement,
                        description="companion engine process check", timeout=10)
    try:
        return int(result.stdout.strip())
    except ValueError as error:
        raise SmokeFailure("the engine process check returned an invalid identifier") from error


def check_authentication(docker: Docker, container: str) -> None:
    # The secret remains inside the container; it is never passed as a command
    # argument, written to a report, or copied into Docker's configured env.
    statement = """import os
from pathlib import Path
import secrets
import subprocess
password = Path('/run/secrets/dugres_password').read_text(encoding='utf-8').rstrip('\\r\\n')
command = ['psql', '-X', '--no-password', '--set=ON_ERROR_STOP=1', '-h', '127.0.0.1',
           '-U', 'dugres', '-d', 'dugres', '-A', '-t', '-c', 'SELECT current_user;']
environment = os.environ.copy()
environment['PGPASSWORD'] = password
correct = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=5)
if correct.returncode != 0 or correct.stdout.strip() != 'dugres':
    raise SystemExit(1)
environment['PGPASSWORD'] = secrets.token_urlsafe(32)
wrong = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=5)
if wrong.returncode == 0 or 'password authentication failed' not in wrong.stderr:
    raise SystemExit(1)
"""
    docker.run(["exec", "-i", container, "python3", "-"], input_text=statement,
               description="SCRAM authentication checks", timeout=15)


def check_private_logs(docker: Docker, container: str, password: str) -> None:
    result = docker.run(["logs", container], description="runtime log inspection", timeout=10)
    if password in result.stdout or password in result.stderr:
        raise SmokeFailure("the runtime wrote a password to its logs")


def check_flight(docker: Docker, container: str) -> None:
    statement = """import sys, time
from pathlib import Path
sys.path.insert(0, '/opt/dugres/share/python')
import pyarrow.flight as flight
from src.flight.wire import query_command
password = Path('/run/secrets/dugres_password').read_text().rstrip('\\r\\n')
client = flight.FlightClient('grpc://127.0.0.1:8815')
for attempt in range(40):
    try:
        token = client.authenticate_basic_token('dugres', password)
        break
    except flight.FlightUnavailableError:
        time.sleep(0.1)
else:
    raise SystemExit('Flight startup timed out')
options = flight.FlightCallOptions(headers=[token])
info = client.get_flight_info(flight.FlightDescriptor.for_command(query_command('SELECT 42::bigint AS answer')), options)
result = client.do_get(info.endpoints[0].ticket, options).read_all()
if result.to_pydict() != {'answer': [42]}:
    raise SystemExit('Flight returned an incorrect Arrow result')
client.close()
"""
    docker.run(["exec", "-i", container, "/opt/dugres/python/bin/python", "-"],
               input_text=statement, description="packaged Flight SQL query", timeout=20)


def cleanup_owned(docker: Docker, name: str, token: str) -> None:
    inspect = docker.run(["inspect", name], description="disposable container cleanup lookup",
                         check=False, timeout=10)
    if inspect.returncode:
        return
    try:
        description = json.loads(inspect.stdout)[0]
        labels = description["Config"]["Labels"] or {}
        container_id = description["Id"]
    except (ValueError, KeyError, IndexError, TypeError):
        return
    if labels.get("dugres.runtime-smoke") == token:
        docker.run(["rm", "--force", "--volumes", container_id],
                   description="owned disposable container cleanup", check=False, timeout=60)


def run(image: str, endpoint: str, flight_enabled: bool = False) -> None:
    docker = Docker(endpoint)
    docker.run(["image", "inspect", image], description="local runtime image lookup", timeout=10)
    token = uuid.uuid4().hex
    name = f"dugres-runtime-smoke-{token[:16]}"
    invalid_name = f"dugres-invalid-secret-{token[:16]}"
    created: str | None = None
    with tempfile.TemporaryDirectory(prefix="dugres-runtime-smoke-") as directory:
        temporary = Path(directory)
        temporary.chmod(0o700)
        secret = temporary / "password"
        password = secrets.token_urlsafe(40)
        secret.write_text(password, encoding="ascii")
        secret.chmod(0o644)
        invalid_secret = temporary / "invalid-password"
        invalid_password = "passwordpassword"
        invalid_secret.write_text(invalid_password, encoding="ascii")
        invalid_secret.chmod(0o644)
        try:
            started = time.monotonic()
            result = docker.run([
                "run", "--pull=never", "--rm", "--detach", "--name", name,
                "--label", f"dugres.runtime-smoke={token}",
                "--mount", f"type=bind,src={secret},dst=/run/secrets/dugres_password,readonly",
                "--env", "DUGRES_PASSWORD_FILE=/run/secrets/dugres_password",
                "--env", f"DUGRES_FLIGHT_ENABLED={int(flight_enabled)}", image,
            ], description="disposable runtime creation", timeout=30)
            created = result.stdout.strip()
            if len(created) != 64 or any(character not in "0123456789abcdef" for character in created):
                raise SmokeFailure("Docker returned an invalid container identifier")
            wait_health(docker, created)
            passed("runtime bootstrap and PostgreSQL-to-engine health")
            passed(f"local image start to SQL/engine readiness: {time.monotonic() - started:.2f}s")

            if sql(docker, created, "SELECT current_setting('server_version_num')::int BETWEEN 180000 AND 189999;") != "t":
                raise SmokeFailure("the runtime is not PostgreSQL 18")
            version = docker.run(["exec", created, "psql", "--version"],
                                 description="psql version check", timeout=10)
            if not version.stdout.startswith("psql (PostgreSQL) 18."):
                raise SmokeFailure("the psql client is not PostgreSQL 18")
            linkage = docker.run(["exec", created, "ldd", "/opt/pg/bin/psql"],
                                 description="psql line-editor linkage", timeout=10)
            if "libedit" not in linkage.stdout or "libreadline" in linkage.stdout:
                raise SmokeFailure("psql is not linked exclusively to the expected line editor")
            passed("PostgreSQL 18 and psql libedit linkage")

            check_authentication(docker, created)
            passed("valid SCRAM login and rejection of an incorrect password")
            sql(docker, created, "CREATE TABLE runtime_smoke_marker (value text PRIMARY KEY) USING colstore;\n"
                                f"INSERT INTO runtime_smoke_marker VALUES ('{token}');\n")
            plan = sql(docker, created, "EXPLAIN (ANALYZE, FORMAT JSON) SELECT count(*) FROM runtime_smoke_marker;")
            if "engine: PostgreSQL TableAM scan" not in plan:
                raise SmokeFailure("the column table aggregate did not execute in the engine")
            passed("column storage and ordinary SQL CustomScan execution")
            if flight_enabled:
                check_flight(docker, created)
                passed("bundled Flight SQL role authentication and Arrow result stream")
            previous_engine = engine_pid(docker, created, kill=True)
            wait_health(docker, created)
            if engine_pid(docker, created) == previous_engine:
                raise SmokeFailure("the companion engine did not restart after its crash")
            passed("companion engine crash recovery")

            docker.run(["restart", "--time", "45", created],
                       description="runtime container restart", timeout=60)
            wait_health(docker, created)
            if sql(docker, created, "SELECT value FROM runtime_smoke_marker;") != token:
                raise SmokeFailure("the test row did not survive the container restart")
            passed("database row persistence across container restart")
            check_private_logs(docker, created, password)

            invalid = docker.run([
                "run", "--pull=never", "--rm", "--name", invalid_name,
                "--label", f"dugres.runtime-smoke={token}",
                "--mount", f"type=bind,src={invalid_secret},dst=/run/secrets/dugres_password,readonly",
                "--env", "DUGRES_PASSWORD_FILE=/run/secrets/dugres_password", image,
            ], description="invalid initialization secret check", check=False, timeout=20)
            if invalid.returncode != 1:
                raise SmokeFailure("the runtime did not reject its invalid initialization secret")
            if invalid_password in invalid.stdout or invalid_password in invalid.stderr:
                raise SmokeFailure("invalid-secret diagnostics exposed the password")
            passed("invalid initialization secret rejection without password logging")
            passed("runtime logs keep the valid password private")
        finally:
            # Labels prove ownership even if docker run timed out before it
            # returned an ID. No unrelated containers or volumes are touched.
            cleanup_owned(docker, name, token)
            cleanup_owned(docker, invalid_name, token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default=os.environ.get("DUGRES_IMAGE", "dugres/db:development"))
    parser.add_argument("--socket", default="unix:///var/run/docker.sock")
    parser.add_argument("--flight", action="store_true", help="exercise the optional supervised Flight service")
    arguments = parser.parse_args()
    try:
        run(arguments.image, arguments.socket, arguments.flight)
    except SmokeFailure as error:
        print(f"Runtime smoke test failed: {error}", file=sys.stderr)
        sys.exit(1)

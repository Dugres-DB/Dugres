#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise backend socket cleanup against deliberately broken local engines."""

from __future__ import annotations

import socket
import errno
import hashlib
import json
import os
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from column_concurrency import Session


class MockEngine:
    def __init__(self, path: Path, mode: str):
        self.path = path
        self.mode = mode
        self.accepted = 0
        self.closed = 0
        self.errors: list[str] = []
        self.stop = threading.Event()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(8)
        self.listener.settimeout(0.1)
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    @staticmethod
    def receive(connection: socket.socket, length: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < length:
            data = connection.recv(length - len(chunks))
            if not data:
                raise RuntimeError("backend disconnected before sending its request")
            chunks.extend(data)
        return bytes(chunks)

    def serve(self):
        replies = {
            "zero": struct.pack("!I", 0),
            "oversize": struct.pack("!I", 8 * 1024 * 1024 + 1),
            "malformed": struct.pack("!I", 1) + b"\xff",
            # A valid version-1 response with the wrong (zero) query ID.
            "mismatch": struct.pack("!I", 2) + b"\x08\x01",
        }
        while not self.stop.is_set():
            try:
                connection, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop.is_set():
                    return
                raise
            self.accepted += 1
            try:
                with connection:
                    connection.settimeout(3)
                    length = struct.unpack("!I", self.receive(connection, 4))[0]
                    if length > 8 * 1024 * 1024:
                        raise RuntimeError("backend emitted an oversized request")
                    self.receive(connection, length)
                    if self.mode == "close":
                        self.closed += 1
                        continue
                    if self.mode in replies:
                        connection.sendall(replies[self.mode])
                    # Stalled requests and malformed responses must both cause
                    # the backend to close its descriptor on the error path.
                    while connection.recv(4096):
                        pass
                    self.closed += 1
            except Exception as exc:
                self.errors.append(f"{type(exc).__name__}: {exc}")

    def __exit__(self, exc_type, exc, traceback):
        deadline = time.monotonic() + 1
        while self.closed < self.accepted and time.monotonic() < deadline:
            time.sleep(0.01)
        self.stop.set()
        self.listener.close()
        self.thread.join(timeout=4)
        if exc_type is None:
            if self.thread.is_alive():
                raise AssertionError("mock engine did not stop")
            if self.errors:
                raise AssertionError("; ".join(self.errors))
            if self.closed != self.accepted:
                raise AssertionError("backend retained a broken engine connection")


def quote_sql(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def check_case(directory: Path, mode: str, sqlstate: str, *, cancel=False):
    socket_path = directory / f"{mode}.sock"
    iterations = 0 if cancel else (4 if mode == "stall" else 20)
    expected_failure = f"""
        BEGIN
            PERFORM dugres_sum(ARRAY[1,2,3]::bigint[]);
            RAISE EXCEPTION 'Broken engine response was accepted';
        EXCEPTION WHEN SQLSTATE '{sqlstate}' THEN
            NULL;
        END;
    """
    timeout = 10000 if cancel else 75
    sql = f"""
        SET dugres.socket_path = {quote_sql(str(socket_path))};
        SET dugres.timeout_ms = {timeout};
        SET statement_timeout = {'100' if cancel else '0'};
        DO $test$
        DECLARE
            descriptors_before bigint;
            descriptors_after bigint;
            iteration integer;
        BEGIN
            {expected_failure}
            SELECT count(*) INTO descriptors_before FROM pg_ls_dir('/proc/self/fd');
            FOR iteration IN 1..{iterations} LOOP
                {expected_failure}
            END LOOP;
            SELECT count(*) INTO descriptors_after FROM pg_ls_dir('/proc/self/fd');
            IF descriptors_after > descriptors_before THEN
                RAISE EXCEPTION 'Engine error leaked descriptors: % -> %',
                    descriptors_before, descriptors_after;
            END IF;
        END
        $test$;
        SET statement_timeout = 0;
        SELECT 'backend-usable' WHERE (SELECT sum(value) FROM (VALUES (1),(2)) AS v(value)) = 3;
    """
    with MockEngine(socket_path, mode) as engine:
        result = subprocess.run(
            ["psql", "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
            input=sql,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        if result.returncode != 0 or "backend-usable" not in result.stdout:
            raise AssertionError(f"{mode}: {result.stdout}\n{result.stderr}")
        if engine.accepted != iterations + 1:
            raise AssertionError(f"{mode}: wrong request count: {engine.accepted}")
    print(f"PASS: bridge {mode}{' statement cancellation' if cancel else ''}")


class FullQueue:
    """Fill an actual AF_UNIX accept queue, without a fabricated response."""
    def __init__(self, path):
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(1)
        self.listener.settimeout(3)
        self.clients = []
        self.path = path
        self.errors = []
        try:
            for _ in range(128):
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.setblocking(False)
                result = client.connect_ex(str(path))
                if result in (errno.EAGAIN, errno.EWOULDBLOCK):
                    client.close()
                    break
                if result != 0:
                    client.close()
                    raise AssertionError('Unexpected Unix connect result: ' + str(result))
                self.clients.append(client)
            else:
                raise AssertionError('Fixture failed to saturate the actual accept queue')
            assert self.clients
        except Exception:
            self.close()
            raise

    def relay_once(self, engine_path):
        try:
            # The queued blockers arrived first. Drain them, then relay the
            # retried PostgreSQL request unchanged to the real Velox daemon.
            for _ in self.clients:
                connection, _ = self.listener.accept()
                connection.close()
            connection, _ = self.listener.accept()
            with connection, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as engine:
                connection.settimeout(3)
                engine.settimeout(3)
                engine.connect(engine_path)
                header = MockEngine.receive(connection, 4)
                length = struct.unpack('!I', header)[0]
                assert 0 < length <= 8 * 1024 * 1024
                engine.sendall(header + MockEngine.receive(connection, length))
                header = MockEngine.receive(engine, 4)
                length = struct.unpack('!I', header)[0]
                assert 0 < length <= 8 * 1024 * 1024
                connection.sendall(header + MockEngine.receive(engine, length))
        except Exception as error:
            self.errors.append(str(error))

    def close(self):
        for client in self.clients:
            client.close()
        self.listener.close()
        self.path.unlink(missing_ok=True)


def check_backpressure(directory):
    session = Session()
    checks = {}
    report = {'status': 'failed', 'scope': 'actual saturated Unix accept queue, transparent relay to real Velox, timeout/cancel/descriptor checks',
              'checks': checks}
    config = os.environ.get('PG_CONFIG', 'pg_config')
    library = Path(subprocess.check_output([config, '--pkglibdir'], text=True).strip()) / 'dugres.so'
    report['extension_sha256'] = hashlib.sha256(library.read_bytes()).hexdigest()

    def sql(statement):
        return session.run(statement.rstrip().rstrip(';') + ';')

    def cpu_seconds(pid):
        fields = Path('/proc/' + pid + '/stat').read_text().split(') ', 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')

    queue = None
    thread = None
    try:
        engine_path = sql("SELECT current_setting('dugres.socket_path');")
        pid = sql('SELECT pg_backend_pid();')
        queue = FullQueue(directory / 'queue-release.sock')
        report['actual_queued_blockers'] = len(queue.clients)
        sql('SET dugres.socket_path=' + quote_sql(str(queue.path)) + '; SET dugres.timeout_ms=2000;')
        started = time.monotonic()
        marker = session.send('SELECT dugres_sum(ARRAY[1,2,3]::bigint[]);')
        time.sleep(0.12)
        assert session.process.poll() is None, 'Queue saturation caused an immediate backend error'
        thread = threading.Thread(target=queue.relay_once, args=(engine_path,), daemon=True)
        thread.start()
        assert session.finish(marker, timeout=5) == '6'
        thread.join(timeout=5)
        assert not thread.is_alive() and not queue.errors, queue.errors
        assert sql("SELECT dugres_status()->>'last_verified_backend';") == 'Velox'
        report['queue_release_elapsed_seconds'] = round(time.monotonic() - started, 3)
        checks['eagain_retry_completes_after_queue_release_with_real_engine'] = True
        queue.close()
        queue = FullQueue(directory / 'queue-timeout.sock')
        sql('SET dugres.socket_path=' + quote_sql(str(queue.path)) + '; SET dugres.timeout_ms=100;')
        before = int(sql("SELECT count(*) FROM pg_ls_dir('/proc/self/fd');"))
        cpu_before = cpu_seconds(pid)
        started = time.monotonic()
        sql("DO $$ BEGIN FOR i IN 1..4 LOOP BEGIN PERFORM dugres_sum(ARRAY[1,2,3]::bigint[]); "
            "RAISE EXCEPTION 'Saturated queue unexpectedly completed'; EXCEPTION WHEN query_canceled THEN NULL; END; END LOOP; END $$;")
        elapsed = time.monotonic() - started
        cpu_used = cpu_seconds(pid) - cpu_before
        assert 0.3 <= elapsed < 5, elapsed
        assert cpu_used <= max(0.1, elapsed * 0.6), (cpu_used, elapsed)
        assert int(sql("SELECT count(*) FROM pg_ls_dir('/proc/self/fd');")) <= before
        report.update(timeout_elapsed_seconds=round(elapsed, 3), backend_cpu_seconds=round(cpu_used, 3))
        checks['queue_timeout_is_bounded_without_busy_spin'] = True
        checks['repeated_queue_timeouts_do_not_leak_descriptors'] = True
        sql('SET dugres.timeout_ms=10000; SET statement_timeout=100;')
        started = time.monotonic()
        sql("DO $$ BEGIN BEGIN PERFORM dugres_sum(ARRAY[1,2,3]::bigint[]); "
            "RAISE EXCEPTION 'Saturated queue unexpectedly completed'; EXCEPTION WHEN query_canceled THEN NULL; END; END $$;")
        assert time.monotonic() - started < 3
        sql('SET statement_timeout=0;')
        assert int(sql("SELECT count(*) FROM pg_ls_dir('/proc/self/fd');")) <= before
        checks['statement_cancel_interrupts_queue_retry_and_closes_socket'] = True
        sql('SET dugres.socket_path=' + quote_sql(engine_path) + ';')
        assert sql('SELECT dugres_sum(ARRAY[1,2,3]::bigint[]);') == '6'
        assert sql("SELECT dugres_status()->>'last_verified_backend';") == 'Velox'
        checks['same_backend_remains_usable_with_actual_velox'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report['status'] = 'passed'
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        if queue is not None:
            queue.close()
        session.close()
        output = Path(os.environ.get('DUGRES_REPORT_DIR', 'reports'))
        output.mkdir(parents=True, exist_ok=True)
        (output / 'bridge-backpressure-test.json').write_text(json.dumps(report, indent=2) + '\n')
    print('PASS: actual full accept queue, jittered retry, real Velox relay, bounded timeout and cancellation')


def main():
    with tempfile.TemporaryDirectory(prefix="dugres-bridge-") as temp:
        directory = Path(temp)
        for mode in ("zero", "oversize", "malformed", "mismatch"):
            check_case(directory, mode, "08P01")
        check_case(directory, "close", "08006")
        check_case(directory, "stall", "57014")
        check_case(directory, "stall-cancel", "57014", cancel=True)
        check_backpressure(directory)
    print("PASS: bridge errors close sockets and preserve the PostgreSQL backend")


if __name__ == "__main__":
    main()

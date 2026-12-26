#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise columnar MVCC versions and tuple-lock retries using local psql sessions."""
from __future__ import annotations

import os
import select
import subprocess
import time
import uuid


class Session:
    def __init__(self) -> None:
        self.process = subprocess.Popen(
            ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.pending = b""

    def send(self, statement: str) -> bytes:
        marker = ("dugres_done_" + uuid.uuid4().hex).encode()
        assert self.process.stdin is not None
        self.process.stdin.write(statement.encode() + b"\n\\echo " + marker + b"\n")
        self.process.stdin.flush()
        return marker

    def finish(self, marker: bytes, timeout: float = 20) -> str:
        deadline = time.monotonic() + timeout
        assert self.process.stdout is not None
        while marker + b"\n" not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("PostgreSQL session timed out")
            readable, _, _ = select.select([self.process.stdout], [], [], remaining)
            if readable:
                data = os.read(self.process.stdout.fileno(), 65536)
                if not data:
                    assert self.process.stderr is not None
                    raise AssertionError(self.process.stderr.read().decode())
                self.pending += data
        output, self.pending = self.pending.split(marker + b"\n", 1)
        return output.decode().strip()

    def run(self, statement: str) -> str:
        return self.finish(self.send(statement))

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(timeout=10)


def main() -> None:
    sessions = [Session() for _ in range(3)]
    observer, old, writer = sessions
    table = "de_column_mvcc_" + uuid.uuid4().hex
    value_index = table + "_value"
    try:
        observer.run("SET max_parallel_maintenance_workers=0;"
                     f"CREATE TABLE {table}(id integer PRIMARY KEY,value integer) USING colstore;"
                     f"INSERT INTO {table} VALUES(1,10);")
        assert old.run("BEGIN ISOLATION LEVEL REPEATABLE READ; SET LOCAL enable_seqscan=off;"
                       f"SELECT value FROM {table} WHERE id=1;") == "10"
        writer.run(f"UPDATE {table} SET id=2,value=20 WHERE id=1;")
        observer.run(f"CREATE INDEX {value_index} ON {table}(value);")
        assert value_index in old.run(f"EXPLAIN SELECT id FROM {table} WHERE value=10;")
        assert old.run(f"SELECT id FROM {table} WHERE value=10;") == "1",             "Index built after update omitted a recently-dead version"
        assert old.run(f"SELECT value FROM {table} WHERE id=1;") == "10"
        assert old.run(f"SELECT count(*) FROM {table} WHERE id=2;") == "0"
        assert old.run("SET LOCAL enable_seqscan=on; SET LOCAL enable_indexscan=off;"
                       f"SELECT id||':'||value FROM {table};") == "1:10"
        old.run("COMMIT;")
        assert observer.run(f"SELECT id||':'||value FROM {table};") == "2:20"

        old.run(f"BEGIN; UPDATE {table} SET value=30 WHERE id=2;")
        writer_pid = writer.run("SELECT pg_backend_pid();")
        marker = writer.send(f"BEGIN; UPDATE {table} SET id=3,value=value+10 "
                             "WHERE id=2 RETURNING id||':'||value;")
        deadline = time.monotonic() + 10
        while observer.run("SELECT coalesce(wait_event_type,'') FROM pg_stat_activity "
                           f"WHERE pid={writer_pid};") != "Lock":
            if time.monotonic() >= deadline:
                raise AssertionError("Concurrent updater did not wait for the tuple lock")
            time.sleep(0.02)
        old.run("COMMIT;")
        assert writer.finish(marker) == "3:40", "Tuple-lock retry used obsolete logical values"
        writer.run("COMMIT;")
        observer.run("SET enable_seqscan=off;")
        assert observer.run(f"SELECT count(*) FROM {table} WHERE id=2 OR value=20 OR value=30;") == "0"
        assert observer.run(f"SELECT id||':'||value FROM {table} WHERE id=3;") == "3:40"
        observer.run(f"VACUUM (FREEZE) {table};")
        assert observer.run(f"SELECT value FROM {table} WHERE id=3;") == "40"
        print("PASS: columnar old snapshots, changed index keys, tuple-lock wait and EPQ retry")
    finally:
        for session in sessions:
            try:
                session.run("ROLLBACK;")
            except Exception:
                pass
        try:
            observer.run(f"DROP TABLE IF EXISTS {table};")
        finally:
            for session in sessions:
                session.close()


if __name__ == "__main__":
    main()

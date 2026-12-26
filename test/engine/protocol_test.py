#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the daemon through its public framed protobuf socket protocol."""

import concurrent.futures
import pathlib
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time


def varint(value):
    data = bytearray()
    while value > 127:
        data.append((value & 127) | 128)
        value >>= 7
    data.append(value)
    return bytes(data)


def request(values=(), aggregate=1, version=1, memory=0, query_id=123):
    packed = b"".join(varint((value << 1) ^ (value >> 63)) for value in values)
    return (
        b"\x08" + varint(version)
        + b"\x10" + varint(query_id)
        + b"\x18" + varint(aggregate)
        + b"\x22" + varint(len(packed)) + packed
        + b"\x28" + varint(memory)
    )


def decode(payload):
    def integer(position):
        value = 0
        shift = 0
        while True:
            byte = payload[position]
            position += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value, position
            shift += 7
            assert shift < 70

    result = {"version": 0, "query_id": 0, "has_result": False, "result": 0, "error": ""}
    names = {1: "version", 2: "query_id", 3: "has_result", 4: "result", 5: "error",
             6: "batch", 7: "stats", 8: "engine_backend"}
    position = 0
    while position < len(payload):
        tag, position = integer(position)
        field, wire_type = tag >> 3, tag & 7
        if field not in names:
            if wire_type == 0:
                _, position = integer(position)
            elif wire_type == 2:
                length, position = integer(position)
                position += length
            else:
                raise AssertionError("Unexpected unknown wire type")
            continue
        if wire_type == 0:
            value, position = integer(position)
            if field == 4:
                value = (value >> 1) ^ -(value & 1)
            if field == 3:
                value = bool(value)
        elif wire_type == 2:
            length, position = integer(position)
            value = payload[position:position + length]
            if field in (5, 8):
                value = value.decode("utf-8")
            position += length
        else:
            raise AssertionError("Unexpected wire type")
        result[names[field]] = value
    return result


def exact(connection, size):
    result = bytearray()
    while len(result) < size:
        part = connection.recv(size - len(result))
        assert part, "Daemon closed the connection before a complete response"
        result.extend(part)
    return bytes(result)


def call(path, payload=None, length=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(3)
        deadline = time.monotonic() + 3
        while True:
            try:
                connection.connect(str(path))
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)
        payload = payload if payload is not None else request()
        connection.sendall(struct.pack("!I", len(payload) if length is None else length) + payload)
        response_length, = struct.unpack("!I", exact(connection, 4))
        assert response_length <= 4096
        return decode(exact(connection, response_length))


def start(executable, path):
    process = subprocess.Popen(
        [executable, "--socket", str(path), "--workers", "2", "--listen-backlog", "2"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            out, err = process.communicate()
            raise AssertionError(f"Daemon failed to start: {out} {err}")
        if path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.connect(str(path))
                return process
            except (ConnectionRefusedError, FileNotFoundError):
                pass
        time.sleep(0.01)
    process.kill()
    process.communicate()
    raise AssertionError("Daemon startup timed out")


def main():
    executable = sys.argv[1]
    with tempfile.TemporaryDirectory(prefix="dugres-protocol-") as directory:
        path = pathlib.Path(directory) / "vexd.sock"
        for invalid in ("0", "4097", "-1", "invalid", "999999999999999999999999"):
            rejected = subprocess.run([executable, "--socket", str(path), "--listen-backlog", invalid],
                                      capture_output=True, timeout=3)
            assert rejected.returncode != 0 and not path.exists(), "Invalid listen backlog was accepted"
        process = start(executable, path)
        try:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            response = call(path, request([10, -20, 30]))
            expected_backend = ("reference (development tests)"
                                if pathlib.Path(executable).name == "vexd-reference" else "Velox")
            assert response["engine_backend"] == expected_backend
            assert {key: response[key] for key in ("version", "query_id", "has_result", "result", "error")} == {
                "version": 1, "query_id": 123, "has_result": True, "result": 20, "error": ""}
            assert not call(path, request([]))["has_result"]
            assert call(path, request([], aggregate=2))["has_result"]
            assert call(path, request([], aggregate=2))["result"] == 0
            assert call(path, request([-(1 << 63)], aggregate=3))["result"] == -(1 << 63)
            assert call(path, request([(1 << 63) - 1], aggregate=4))["result"] == (1 << 63) - 1
            assert call(path, request([(1 << 63) - 1, 1]))["error"]
            malformed_v2 = call(path, request([1], version=2))
            assert malformed_v2["version"] == 2 and malformed_v2["error"]
            # Version 2 COUNT(*) over a typed two-row VALUES source, one NULL.
            # Build the protobuf bytes directly so this test needs no Python protobuf package.
            def message(field, payload):
                return varint((field << 3) | 2) + varint(len(payload)) + payload
            schema = message(1, b"\x10\x01\x18\x01")  # INT64 nullable
            batch = schema + message(2, message(1, b"\x08\x01\x18\x02"))
            batch += message(2, message(1, b"\x08\x01\x10\x01"))
            source_plan = b"\x08\x01" + message(3, batch)
            count_plan = b"\x08\x05" + message(2, source_plan) + message(7, b"\x08\x02\x28\x01")
            relational = b"\x08\x02\x10\x7b" + message(6, count_plan)
            output = call(path, relational)
            assert output["version"] == 2 and output["query_id"] == 123 and not output["error"]
            expected_batch = message(1, b"\x10\x01") + message(2, message(1, b"\x08\x01\x18\x04"))
            assert output["batch"] == expected_batch
            assert output["stats"]
            assert call(path, request([1], aggregate=0))["error"]
            assert call(path, request([1], memory=1))["error"]
            assert call(path, b"\xff")["error"]
            assert call(path, b"", length=0)["error"]
            assert call(path, b"", length=8 * 1024 * 1024 + 1)["error"]
            assert call(path, b"", length=8 * 1024 * 1024)["error"]

            # Partial and disconnected clients must not damage subsequent work.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.connect(str(path))
                connection.sendall(struct.pack("!I", 100) + b"\x08")
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda value: call(path, request([value, 10]))["result"], range(32)))
            assert results == [value + 10 for value in range(32)]

            # A second daemon must leave a live socket intact.
            duplicate = subprocess.run([executable, "--socket", str(path)], capture_output=True, timeout=3)
            assert duplicate.returncode != 0
            assert call(path, request([7]))["result"] == 7

            # Termination interrupts an incomplete request instead of waiting
            # for its entire network deadline.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as slow:
                slow.connect(str(path))
                slow.sendall(struct.pack("!I", 100) + b"\x08")
                process.send_signal(signal.SIGTERM)
                assert process.wait(timeout=2) == 0
            assert not path.exists(), "Graceful shutdown must remove its socket"
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=3)

        # Crash recovery permits a stale same-user socket to be reused.
        process = start(executable, path)
        process.kill()
        process.communicate(timeout=3)
        assert path.exists()
        process = start(executable, path)
        try:
            assert call(path, request([9]))["result"] == 9
        finally:
            process.terminate()
            process.communicate(timeout=3)

        # Existing ordinary files are never replaced by socket startup.
        path.write_text("preserve this file", encoding="utf-8")
        rejected = subprocess.run([executable, "--socket", str(path)], capture_output=True, timeout=3)
        assert rejected.returncode != 0
        assert path.read_text(encoding="utf-8") == "preserve this file"

    print("Engine socket protocol, concurrency, quota, and restart tests passed")


if __name__ == "__main__":
    main()

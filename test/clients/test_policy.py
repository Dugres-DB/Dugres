# SPDX-License-Identifier: MIT
"""Policy and wire tests run with the Python standard library alone."""

import base64
import io
from pathlib import Path
import tempfile
import unittest

from src.flight.policy import AuthenticationError, QuotaError, Sessions, basic_credentials, check_listener
from src.flight.wire import (QUERY_TYPE, field, fields, pack_any, parse_query, parse_ticket,
                             query_command, query_ticket, single_statement)
from src.load.loader import CopyRows, atomic_copy, copy_cell, identifier, load_csv


def basic(user="reader", password="example:test"):
    return {"authorization": ["Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()]}


class FakeConnection:
    autocommit = False

    def __init__(self, fail_copy=False):
        self.closed = self.committed = self.rolled_back = False
        self.statements = []
        self.fail_copy = fail_copy
        self.copied = ""

    def close(self):
        self.closed = True

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def cursor(self):
        return self

    def execute(self, statement, stream=None):
        self.statements.append(statement)
        if stream:
            while chunk := stream.read(17):
                self.copied += chunk
            if self.fail_copy:
                raise ValueError("COPY rejected")


class WireTests(unittest.TestCase):
    def test_standard_any_roundtrip(self):
        self.assertEqual(parse_query(query_command("SELECT 'λ'")), "SELECT 'λ'")
        handle = b"x" * 32
        self.assertEqual(parse_ticket(query_ticket(handle)), handle)

    def test_malformed_and_unsupported_fields(self):
        for command in (b"\x0a\xff", field(1, b"unknown"),
                        pack_any(QUERY_TYPE, field(1, b"SELECT 1") + field(2, b"transaction")),
                        pack_any(QUERY_TYPE, field(1, b"\xff")), query_command("\x00"),
                        query_command("SELECT 1") * 2, b"x" * (1024 * 1024 + 1)):
            with self.subTest(length=len(command)), self.assertRaises(ValueError):
                parse_query(command)
        with self.assertRaises(ValueError):
            parse_ticket(query_ticket(b"short"))

    def test_semicolon_injection_rejected(self):
        for query in ("SELECT 1; COMMIT; INSERT INTO private VALUES (1)", "SELECT 1;", "SELECT 1 AS x$tag$; COMMIT; SELECT $tag$", "SELECT 1 AS ©$tag$; COMMIT; SELECT $tag$", "SELECT 'unterminated", "SELECT /* missing"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                single_statement(query)
        for query in ("SELECT ';'", 'SELECT "semi;column" FROM x', "SELECT E'\\\';x'", "SELECT $$;$$", "SELECT $tag$;$tag$", "SELECT 1 -- ;\n", "SELECT 1 /* nested /* ; */ ; */"):
            self.assertEqual(single_statement(query), query)


class SessionTests(unittest.TestCase):
    def test_role_auth_token_expiry_and_quota(self):
        now = [10]
        connections = []
        def connect(user, password):
            self.assertEqual((user, password), ("reader", "example:test"))
            connections.append(FakeConnection())
            return connections[-1]
        sessions = Sessions(connect, ttl=2, maximum=1, clock=lambda: now[0])
        session = sessions.authenticate(basic())
        self.assertIs(sessions.authenticate({"Authorization": ["Bearer " + session.token]}), session)
        self.assertFalse(hasattr(session, "password"))
        with self.assertRaises(QuotaError):
            sessions.authenticate(basic())
        now[0] += 3
        with self.assertRaises(AuthenticationError):
            sessions.authenticate({"authorization": ["Bearer " + session.token]})
        self.assertTrue(connections[0].closed)
        self.assertEqual(len(sessions.sessions), 0)

    def test_invalid_credentials_headers_and_private_errors(self):
        def denied(user, password):
            raise RuntimeError("private backend error")
        sessions = Sessions(denied)
        for headers in ({}, {"authorization": ["Bearer missing"]}, {"authorization": ["Basic !!!"]},
                        {"authorization": ["Basic x", "Basic y"]}, basic()):
            with self.assertRaises(AuthenticationError) as error:
                sessions.authenticate(headers)
            self.assertNotIn("private", str(error.exception))
        with self.assertRaises(AuthenticationError):
            basic_credentials(base64.b64encode(b"empty:").decode())

    def test_tls_listener_policy(self):
        for host in ("127.0.0.1", "::1", "localhost"):
            check_listener(host, False)
        with self.assertRaises(ValueError):
            check_listener("0.0.0.0", False)
        check_listener("0.0.0.0", True)


class LoaderTests(unittest.TestCase):
    def test_identifiers_and_copy_escaping(self):
        self.assertEqual(identifier('a"b'), '"a""b"')
        for name in ("", "\x00", "λ" * 32):
            with self.assertRaises(ValueError):
                identifier(name)
        rows = CopyRows([[None, "", "\\N", "a\tb\nc\\", b"\x00\xff", True]])
        self.assertEqual(rows.read(), "\\N\t\t\\\\N\ta\\tb\\nc\\\\\t\\\\x00ff\tt\n")
        self.assertEqual(rows.read(), "")
        self.assertEqual(rows.row_count, 1)

    def test_atomic_replace_and_rollback(self):
        connection = FakeConnection()
        atomic_copy(connection, ['x";DROP TABLE y--'], ["text"], io.StringIO("one\n"), schema="public", table="target", mode="replace")
        self.assertTrue(connection.committed)
        self.assertIn('"x"";DROP TABLE y--" text', connection.statements[1])
        self.assertIn('DROP TABLE IF EXISTS "public"."target"', connection.statements)
        connection = FakeConnection(fail_copy=True)
        with self.assertRaises(ValueError):
            atomic_copy(connection, ["x"], ["text"], io.StringIO("one\n"), schema="public", table="target", mode="replace")
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)
        self.assertFalse(any(statement.startswith("DROP") for statement in connection.statements))

    def test_csv_header_null_multiline_and_bad_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.csv"
            path.write_text('id,note\n1,"two\nlines"\n2,\\N\n', encoding="utf-8")
            connection = FakeConnection()
            self.assertEqual(load_csv(connection, path, table="target"), 2)
            self.assertEqual(connection.copied, "1\ttwo\\nlines\n2\t\\N\n")
            path.write_text("id,note\n1,ok\n2\n")
            connection = FakeConnection()
            with self.assertRaises(ValueError):
                load_csv(connection, path, table="target")
            self.assertTrue(connection.rolled_back)
            self.assertFalse(connection.committed)


if __name__ == "__main__":
    unittest.main()

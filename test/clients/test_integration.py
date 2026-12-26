# SPDX-License-Identifier: MIT
"""Real PG18 + Arrow integration; opt in with DUGRES_CLIENT_INTEGRATION=1.

PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD identify a disposable database role
that may create and drop its own test schema. No credentials enter reports.
"""

import importlib.util
import os
from pathlib import Path
import secrets
import tempfile
import unittest

ENABLED = os.environ.get("DUGRES_CLIENT_INTEGRATION") == "1"
AVAILABLE = importlib.util.find_spec("pyarrow") is not None and importlib.util.find_spec("pg8000") is not None


@unittest.skipUnless(ENABLED and AVAILABLE, "set DUGRES_CLIENT_INTEGRATION=1 with optional client dependencies and a disposable PostgreSQL database")
class ClientIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pyarrow as pa
        import pyarrow.flight as flight
        from src.flight.gateway import PostgreSQLFlightServer
        from src.flight.policy import postgres_connection
        cls.pa, cls.flight = pa, flight
        cls.user, cls.password = os.environ["PGUSER"], os.environ["PGPASSWORD"]
        cls.connection = postgres_connection(cls.user, cls.password)
        cls.schema = "dugres_clients_" + secrets.token_hex(6)
        cursor = cls.connection.cursor()
        cursor.execute(f'CREATE SCHEMA "{cls.schema}"')
        cls.connection.commit()
        cursor.close()
        cls.server = PostgreSQLFlightServer(port=0, batch_rows=2)
        cls.client = flight.FlightClient(f"grpc://127.0.0.1:{cls.server.port}")
        cls.options = flight.FlightCallOptions(headers=[cls.client.authenticate_basic_token(cls.user, cls.password)])

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.server.shutdown()
        cursor = cls.connection.cursor()
        cursor.execute(f'DROP SCHEMA "{cls.schema}" CASCADE')
        cls.connection.commit()
        cursor.close()
        cls.connection.close()

    def query(self, sql):
        cursor = self.connection.cursor()
        try:
            cursor.execute(sql)
            return cursor.fetchall()
        finally:
            self.connection.rollback()
            cursor.close()

    def descriptor(self, sql):
        from src.flight.wire import query_command
        return self.flight.FlightDescriptor.for_command(query_command(sql))

    def test_csv_atomic_copy_quoted_identifiers_and_failed_replace(self):
        from src.load.loader import load_csv
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.csv"
            path.write_text('"odd""name",note\n1,"two\nlines"\n2,\\N\n3,\n', encoding="utf-8")
            self.assertEqual(load_csv(self.connection, path, schema=self.schema, table='csv"table'), 3)
            statement = f'SELECT * FROM "{self.schema}"."csv""table" ORDER BY 1'
            self.assertEqual(self.query(statement), (["1", "two\nlines"], ["2", None], ["3", ""]))
            path.write_text('"odd""name",note\n4,ok\n5\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_csv(self.connection, path, schema=self.schema, table='csv"table', mode="replace")
            self.assertEqual(len(self.query(statement)), 3)
            path.write_text('"odd""name",note\n9,new\n', encoding="utf-8")
            self.assertEqual(load_csv(self.connection, path, schema=self.schema, table='csv"table', mode="replace"), 1)
            self.assertEqual(self.query(statement), (["9", "new"],))

    def test_parquet_typed_copy_and_append(self):
        from datetime import date, datetime, timezone
        from decimal import Decimal
        import pyarrow.parquet as parquet
        from src.load.loader import load_parquet
        pa = self.pa
        table = pa.table({
            'integer': pa.array([1, None], type=pa.int64()),
            'unsigned': pa.array([2**64 - 1, 0], type=pa.uint64()),
            'decimal': pa.array([Decimal("1234.50"), None], type=pa.decimal128(10, 2)),
            'binary': pa.array([b"\x00\xff", b""], type=pa.binary()),
            'date': pa.array([date(2025, 1, 2), None], type=pa.date32()),
            'stamp': pa.array([datetime(2025, 1, 2, 3, 4, 5, 123456, timezone.utc), None], type=pa.timestamp("us", tz="UTC")),
            'text': pa.array(["λ\tline\n\\N", ""], type=pa.string()),
        })
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.parquet"
            parquet.write_table(table, path)
            self.assertEqual(load_parquet(self.connection, path, schema=self.schema, table="parquet_data", batch_rows=1), 2)
            rows = self.query(f'SELECT * FROM "{self.schema}".parquet_data ORDER BY "unsigned" DESC')
            self.assertEqual(rows[0][0:4], [1, Decimal(2**64 - 1), Decimal("1234.50"), b"\x00\xff"])
            self.assertEqual(rows[0][-1], "λ\tline\n\\N")
            self.assertEqual(load_parquet(self.connection, path, schema=self.schema, table="parquet_data", mode="append"), 2)
            self.assertEqual(self.query(f'SELECT count(*) FROM "{self.schema}".parquet_data')[0][0], 4)

    def test_flight_standard_query_arrow_batches_auth_and_ticket_isolation(self):
        flight = self.flight
        descriptor = self.descriptor("SELECT n::bigint AS n, CASE WHEN n=3 THEN NULL ELSE n::text END AS text FROM generate_series(1,5) n")
        info = self.client.get_flight_info(descriptor, self.options)
        second = flight.FlightClient(f"grpc://127.0.0.1:{self.server.port}")
        try:
            second_options = flight.FlightCallOptions(headers=[second.authenticate_basic_token(self.user, self.password)])
            with self.assertRaises(flight.FlightUnauthenticatedError):
                second.do_get(info.endpoints[0].ticket, second_options).read_all()
            with self.assertRaises(flight.FlightUnauthenticatedError):
                second.get_flight_info(descriptor)
            with self.assertRaises(flight.FlightUnauthenticatedError):
                second.authenticate_basic_token(self.user, secrets.token_urlsafe(32))
        finally:
            second.close()
        chunks = list(self.client.do_get(info.endpoints[0].ticket, self.options))
        self.assertEqual([chunk.data.num_rows for chunk in chunks], [2, 2, 1])
        table = self.pa.Table.from_batches([chunk.data for chunk in chunks])
        self.assertEqual(table.to_pydict(), {"n": [1, 2, 3, 4, 5], "text": ["1", "2", None, "4", "5"]})
        with self.assertRaises(flight.FlightUnauthenticatedError):
            self.client.do_get(info.endpoints[0].ticket, self.options).read_all()
        schema = self.client.get_schema(self.descriptor("SELECT 1::integer AS value"), self.options)
        self.assertEqual(schema.schema.field("value").type, self.pa.int32())
        # GetSchema releases its cursor, so a subsequent statement can execute.
        info = self.client.get_flight_info(self.descriptor("SELECT 1 AS value"), self.options)
        self.assertEqual(self.client.do_get(info.endpoints[0].ticket, self.options).read_all().num_rows, 1)

    def test_flight_read_only_and_statement_boundary(self):
        for sql in (f'CREATE TABLE "{self.schema}".forbidden (x int)', "SELECT 1; COMMIT", "SELECT 1; DELETE FROM anything", "SELECT 1 AS x$tag$; COMMIT; SELECT $tag$"):
            with self.subTest(sql=sql), self.assertRaises(self.flight.FlightServerError):
                self.client.get_flight_info(self.descriptor(sql), self.options)
        info = self.client.get_flight_info(self.descriptor("SELECT 'semi;colon' AS value"), self.options)
        self.assertEqual(self.client.do_get(info.endpoints[0].ticket, self.options).read_all().to_pydict(), {"value": ["semi;colon"]})

    def test_flight_result_quota_and_session_expiry(self):
        from src.flight.gateway import PostgreSQLFlightServer
        from src.flight.policy import Sessions
        now = [0]
        sessions = Sessions(ttl=10, clock=lambda: now[0])
        server = PostgreSQLFlightServer(port=0, sessions=sessions, batch_rows=1, max_rows=2)
        client = self.flight.FlightClient(f"grpc://127.0.0.1:{server.port}")
        try:
            options = self.flight.FlightCallOptions(headers=[client.authenticate_basic_token(self.user, self.password)])
            info = client.get_flight_info(self.descriptor("SELECT generate_series(1,3) AS n"), options)
            with self.assertRaises(self.flight.FlightUnavailableError):
                client.do_get(info.endpoints[0].ticket, options).read_all()
            now[0] = 11
            with self.assertRaises(self.flight.FlightUnauthenticatedError):
                client.get_flight_info(self.descriptor("SELECT 1"), options)
        finally:
            client.close()
            server.shutdown()


if __name__ == "__main__":
    unittest.main()

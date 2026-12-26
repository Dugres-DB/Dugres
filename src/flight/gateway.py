#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Serve the Flight SQL CommandStatementQuery path against PostgreSQL roles."""

from dataclasses import dataclass
import argparse
from pathlib import Path
import secrets
import threading
import time

import pyarrow as pa
import pyarrow.flight as flight

from .policy import AuthenticationError, QuotaError, Sessions, check_listener
from .wire import parse_query, parse_ticket, query_ticket, single_statement


class HeaderAuth(flight.ServerMiddleware):
    def __init__(self, session):
        self.session = session

    def sending_headers(self):
        return {"authorization": "Bearer " + self.session.token}


class AuthFactory(flight.ServerMiddlewareFactory):
    def __init__(self, sessions):
        self.sessions = sessions

    def start_call(self, info, headers):
        try:
            return HeaderAuth(self.sessions.authenticate(headers))
        except AuthenticationError as error:
            raise flight.FlightUnauthenticatedError(str(error)) from None
        except QuotaError as error:
            raise flight.FlightUnavailableError(str(error)) from None


class Handshake(flight.ServerAuthHandler):
    # HTTP Basic->Bearer authentication is implemented by middleware. Flight
    # still requires an auth handler to enable the standard Handshake RPC.
    def authenticate(self, outgoing, incoming):
        pass

    def is_valid(self, token):
        return ""


@dataclass
class Statement:
    handle: bytes
    cursor: object
    schema: object
    expires: float
    streaming: bool = False


def arrow_schema(description):
    types = {16: pa.bool_(), 20: pa.int64(), 21: pa.int16(), 23: pa.int32(),
             700: pa.float32(), 701: pa.float64(), 17: pa.binary(),
             25: pa.string(), 1042: pa.string(), 1043: pa.string(),
             1082: pa.date32(), 1083: pa.time64("us"),
             1114: pa.timestamp("us"), 1184: pa.timestamp("us", tz="UTC"),
             1700: pa.string(), 2950: pa.string()}
    fields = []
    for column in description:
        name, oid = column[:2]
        if oid not in types:
            raise ValueError(f"unsupported PostgreSQL result type OID {oid}")
        fields.append(pa.field(name, types[oid], metadata={b"dugres:postgresql:oid": str(oid).encode("ascii")}))
    return pa.schema(fields)


def record_batch(rows, schema):
    arrays = []
    for index, field in enumerate(schema):
        values = [row[index] for row in rows]
        if field.metadata[b"dugres:postgresql:oid"] in {b"1700", b"2950"}:
            values = [None if value is None else str(value) for value in values]
        arrays.append(pa.array(values, type=field.type))
    return pa.RecordBatch.from_arrays(arrays, schema=schema)


class PostgreSQLFlightServer(flight.FlightServerBase):
    def __init__(self, host="127.0.0.1", port=8815, *, sessions=None,
                 tls_certificates=None, batch_rows=4096, max_rows=1000000,
                 max_bytes=256 * 1024 * 1024, statement_timeout_ms=30000,
                 ticket_ttl=30):
        check_listener(host, bool(tls_certificates))
        if min(batch_rows, max_rows, max_bytes, statement_timeout_ms, ticket_ttl) <= 0:
            raise ValueError("Flight query limits must be positive")
        if batch_rows > 65536:
            raise ValueError("Flight batch rows cannot exceed 65536")
        self.sessions = sessions or Sessions()
        self.batch_rows, self.max_rows, self.max_bytes = batch_rows, max_rows, max_bytes
        self.statement_timeout_ms, self.ticket_ttl = statement_timeout_ms, ticket_ttl
        location = (flight.Location.for_grpc_tls if tls_certificates else flight.Location.for_grpc_tcp)(host, port)
        super().__init__(location, auth_handler=Handshake(), tls_certificates=tls_certificates,
                         middleware={"auth": AuthFactory(self.sessions)})
        self.stopping = threading.Event()
        self.reaper = threading.Thread(target=self._reap, name="flight-session-expiry", daemon=True)
        self.reaper.start()

    def _reap(self):
        while not self.stopping.wait(0.5):
            self.sessions.expire()

    def shutdown(self):
        self.stopping.set()
        result = super().shutdown()
        self.reaper.join(timeout=2)
        self.sessions.close()
        return result

    def _session(self, context):
        middleware = context.get_middleware("auth")
        if middleware is None:
            raise flight.FlightUnauthenticatedError("authentication is required")
        try:
            self.sessions.check(middleware.session)
        except AuthenticationError as error:
            raise flight.FlightUnauthenticatedError(str(error)) from None
        return middleware.session

    def _prepare(self, session, descriptor):
        try:
            sql = single_statement(parse_query(descriptor.command))
        except ValueError as error:
            raise flight.FlightServerError(str(error)) from None
        if not session.lock.acquire(blocking=False):
            raise flight.FlightUnavailableError("one query per session is allowed")
        try:
            try:
                self.sessions.check(session)
            except AuthenticationError as error:
                raise flight.FlightUnauthenticatedError(str(error)) from None
            if session.active is not None:
                raise flight.FlightUnavailableError("consume the pending query before submitting another")
            cursor = session.connection.cursor()
            try:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute("SET LOCAL standard_conforming_strings = on")
                cursor.execute(f"SET LOCAL statement_timeout = {int(self.statement_timeout_ms)}")
                cursor.execute(f"SET LOCAL idle_in_transaction_session_timeout = {int(self.ticket_ttl * 1000)}")
                cursor.execute("DECLARE dugres_flight_result NO SCROLL CURSOR FOR " + sql)
                cursor.execute("FETCH FORWARD 0 FROM dugres_flight_result")
                schema = arrow_schema(cursor.description)
                statement = Statement(secrets.token_bytes(32), cursor, schema,
                                      min(session.expires, self.sessions.clock() + self.ticket_ttl))
                session.active = statement
                return statement
            except Exception:
                cursor.close()
                session.connection.rollback()
                raise flight.FlightServerError("PostgreSQL query rejected or result type unsupported") from None
        finally:
            session.lock.release()

    def get_flight_info(self, context, descriptor):
        session = self._session(context)
        statement = self._prepare(session, descriptor)
        endpoint = flight.FlightEndpoint(flight.Ticket(query_ticket(statement.handle)), [])
        return flight.FlightInfo(statement.schema, descriptor, [endpoint], -1, -1)

    def get_schema(self, context, descriptor):
        session = self._session(context)
        statement = self._prepare(session, descriptor)
        with session.lock:
            try:
                return flight.SchemaResult(statement.schema)
            finally:
                statement.cursor.close()
                session.connection.rollback()
                session.active = None

    def do_get(self, context, ticket):
        session = self._session(context)
        try:
            handle = parse_ticket(ticket.ticket)
        except ValueError as error:
            raise flight.FlightServerError(str(error)) from None
        if not session.lock.acquire(blocking=False):
            raise flight.FlightUnavailableError("one query per session is allowed")
        try:
            statement = session.active
            if statement is None or statement.handle != handle or statement.streaming or self.sessions.clock() >= statement.expires:
                raise flight.FlightUnauthenticatedError("invalid, consumed, or expired statement ticket")
            statement.streaming = True
        finally:
            session.lock.release()
        return flight.GeneratorStream(statement.schema, self._batches(context, session, statement))

    def _batches(self, context, session, statement):
        with session.lock:
            rows_read = bytes_read = 0
            try:
                while True:
                    self._session(context)
                    if context.is_cancelled():
                        raise flight.FlightCancelledError("query was cancelled")
                    if self.sessions.clock() >= statement.expires:
                        raise flight.FlightTimedOutError("query ticket expired")
                    # FETCH bounds pg8000's in-memory result to one batch. A
                    # regular execute+fetchmany would buffer the entire query.
                    statement.cursor.execute(f"FETCH FORWARD {int(self.batch_rows)} FROM dugres_flight_result")
                    rows = statement.cursor.fetchall()
                    if not rows:
                        break
                    batch = record_batch(rows, statement.schema)
                    rows_read += len(rows)
                    bytes_read += batch.nbytes
                    if rows_read > self.max_rows or bytes_read > self.max_bytes:
                        raise flight.FlightUnavailableError("query result exceeded its row or byte quota")
                    yield batch
            except flight.FlightError:
                raise
            except AuthenticationError as error:
                raise flight.FlightUnauthenticatedError(str(error)) from None
            except Exception:
                raise flight.FlightServerError("PostgreSQL result stream failed") from None
            finally:
                try:
                    statement.cursor.close()
                    session.connection.rollback()
                finally:
                    session.active = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8815)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("--session-ttl", type=int, default=300)
    parser.add_argument("--max-sessions", type=int, default=32)
    parser.add_argument("--batch-rows", type=int, default=4096)
    parser.add_argument("--max-rows", type=int, default=1000000)
    parser.add_argument("--max-bytes", type=int, default=256 * 1024 * 1024)
    parser.add_argument("--statement-timeout-ms", type=int, default=30000)
    parser.add_argument("--ticket-ttl", type=int, default=30)
    options = parser.parse_args()
    if bool(options.tls_cert) != bool(options.tls_key):
        parser.error("--tls-cert and --tls-key must be supplied together")
    certificates = [(options.tls_cert.read_bytes(), options.tls_key.read_bytes())] if options.tls_cert else None
    server = PostgreSQLFlightServer(options.host, options.port,
        sessions=Sessions(ttl=options.session_ttl, maximum=options.max_sessions),
        tls_certificates=certificates, batch_rows=options.batch_rows,
        max_rows=options.max_rows, max_bytes=options.max_bytes,
        statement_timeout_ms=options.statement_timeout_ms, ticket_ttl=options.ticket_ttl)
    try:
        server.serve()
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()

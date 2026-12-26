#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Load CSV or Parquet with a single PostgreSQL transaction and COPY FROM STDIN."""

import argparse
import csv
from datetime import date, datetime, time
from decimal import Decimal
import io
import os
from pathlib import Path
import secrets
import re

from src.flight.policy import postgres_connection


def identifier(value):
    if not isinstance(value, str) or not value or "\x00" in value or len(value.encode("utf-8")) > 63:
        raise ValueError("PostgreSQL identifiers must contain 1 to 63 UTF-8 bytes without NUL")
    return '"' + value.replace('"', '""') + '"'


def columns_valid(names):
    for name in names:
        identifier(name)
    if not names or len(names) != len(set(names)):
        raise ValueError("input column names must be nonempty and unique")


def literal(value):
    if "\x00" in value:
        raise ValueError("SQL settings cannot contain NUL")
    return "'" + value.replace("'", "''") + "'"


def copy_cell(value):
    if value is None:
        return "\\N"
    if isinstance(value, bytes):
        value = "\\x" + value.hex()
    elif isinstance(value, bool):
        value = "t" if value else "f"
    elif isinstance(value, (datetime, date, time)):
        value = value.isoformat()
    else:
        value = str(value)
    if "\x00" in value:
        raise ValueError("PostgreSQL text values cannot contain NUL")
    return (value.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")
            .replace("\r", "\\r").replace("\b", "\\b").replace("\f", "\\f").replace("\v", "\\v"))


class CopyRows(io.TextIOBase):
    """Generate COPY text in bounded chunks, without materializing the input."""
    def __init__(self, rows):
        self.rows = iter(rows)
        self.pending = ""
        self.row_count = 0
        self.done = False
        self.error = None

    def read(self, size=-1):
        # pg8000 requests 8192 bytes. Bound unspecified reads as well; returning
        # a short nonempty read is permitted by the COPY stream protocol.
        size = 8192 if size is None or size < 0 else size
        while len(self.pending) < size and not self.done:
            try:
                row = next(self.rows)
                self.pending += "\t".join(copy_cell(value) for value in row) + "\n"
                self.row_count += 1
            except StopIteration:
                self.done = True
            except Exception as error:
                # pg8000 cannot recover if read() raises while COPY IN is in
                # progress. Finish the protocol, then roll the transaction back.
                self.error = error
                self.done = True
        result, self.pending = self.pending[:size], self.pending[size:]
        return result


def parquet_type(type_):
    import pyarrow as pa
    t = pa.types
    if t.is_dictionary(type_):
        return parquet_type(type_.value_type)
    if t.is_boolean(type_):
        return "boolean"
    if t.is_signed_integer(type_):
        return "smallint" if type_.bit_width <= 16 else "integer" if type_.bit_width <= 32 else "bigint"
    if t.is_unsigned_integer(type_):
        return "smallint" if type_.bit_width < 16 else "integer" if type_.bit_width < 32 else "bigint" if type_.bit_width < 64 else "numeric(20,0)"
    if t.is_float32(type_):
        return "real"
    if t.is_float64(type_):
        return "double precision"
    if t.is_decimal(type_):
        return f"numeric({type_.precision},{type_.scale})"
    if t.is_string(type_) or t.is_large_string(type_) or t.is_null(type_):
        return "text"
    if t.is_binary(type_) or t.is_large_binary(type_) or t.is_fixed_size_binary(type_):
        return "bytea"
    if t.is_date(type_):
        return "date"
    if t.is_time(type_) and type_.unit != "ns":
        return "time"
    if t.is_timestamp(type_) and type_.unit != "ns":
        return "timestamp with time zone" if type_.tz else "timestamp without time zone"
    raise ValueError(f"unsupported Parquet type: {type_}")


def atomic_copy(connection, names, types, stream, *, schema, table, mode="fail", access_method="heap"):
    if mode not in {"fail", "append", "replace"}:
        raise ValueError("load mode must be fail, append, or replace")
    if getattr(connection, "autocommit", False):
        raise ValueError("atomic loading requires autocommit to be disabled")
    columns_valid(names)
    if len(types) != len(names):
        raise ValueError("column type count does not match input")
    allowed_types = {"text", "boolean", "smallint", "integer", "bigint", "real",
                     "double precision", "bytea", "date", "time",
                     "timestamp with time zone", "timestamp without time zone"}
    if any(type_ not in allowed_types and not re.fullmatch(r"numeric\([0-9]{1,3},-?[0-9]{1,3}\)", type_) for type_ in types):
        raise ValueError("unsupported load column type")
    destination = identifier(schema) + "." + identifier(table)
    identifier(access_method)
    stage_name = "dugres_load_" + secrets.token_hex(12) if mode == "replace" else table
    stage = identifier(schema) + "." + identifier(stage_name)
    cursor = connection.cursor()
    try:
        cursor.execute("SET LOCAL standard_conforming_strings = on")
        if mode != "append":
            definition = ", ".join(identifier(name) + " " + type_ for name, type_ in zip(names, types))
            cursor.execute(f"CREATE TABLE {stage} ({definition}) USING {identifier(access_method)}")
        columns = ", ".join(identifier(name) for name in names)
        cursor.execute(f"COPY {stage} ({columns}) FROM STDIN WITH (FORMAT text)", stream=stream)
        if getattr(stream, "error", None) is not None:
            raise stream.error
        if mode == "replace":
            cursor.execute(f"DROP TABLE IF EXISTS {destination}")
            cursor.execute(f"ALTER TABLE {stage} RENAME TO {identifier(table)}")
        connection.commit()
    except BaseException:
        try:
            connection.rollback()
        except Exception:
            connection.close()
        raise
    finally:
        cursor.close()


def load_csv(connection, path, *, schema="public", table, mode="fail", delimiter=",", null="\\N", access_method="heap"):
    if len(delimiter) != 1 or delimiter in "\r\n\x00":
        raise ValueError("CSV delimiter must be one character other than newline or NUL")
    with Path(path).open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, delimiter=delimiter, strict=True)
        try:
            names = next(reader)
        except StopIteration:
            raise ValueError("CSV input must contain a header") from None
        columns_valid(names)

        def rows():
            for number, row in enumerate(reader, 2):
                if len(row) != len(names):
                    raise ValueError(f"CSV record {number} has the wrong column count")
                yield [None if value == null else value for value in row]

        stream = CopyRows(rows())
        atomic_copy(connection, names, ["text"] * len(names), stream, schema=schema, table=table, mode=mode, access_method=access_method)
        return stream.row_count


def load_parquet(connection, path, *, schema="public", table, mode="fail", batch_rows=4096, access_method="heap"):
    if not 1 <= batch_rows <= 65536:
        raise ValueError("Parquet batch rows must be between 1 and 65536")
    import pyarrow.parquet as parquet
    with parquet.ParquetFile(path) as source:
        arrow_schema = source.schema_arrow
        names = arrow_schema.names
        columns_valid(names)
        types = [parquet_type(field.type) for field in arrow_schema]

        def rows():
            for batch in source.iter_batches(batch_size=batch_rows):
                # Conversion remains bounded to one record batch.
                columns = [column.to_pylist() for column in batch.columns]
                yield from zip(*columns)

        stream = CopyRows(rows())
        atomic_copy(connection, names, types, stream, schema=schema, table=table, mode=mode, access_method=access_method)
        return stream.row_count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--table", required=True)
    parser.add_argument("--schema", default="public")
    parser.add_argument("--format", choices=("csv", "parquet"))
    parser.add_argument("--mode", choices=("fail", "append", "replace"), default="fail")
    parser.add_argument("--delimiter", default=",")
    parser.add_argument("--null", default="\\N")
    parser.add_argument("--batch-rows", type=int, default=4096)
    parser.add_argument("--access-method", choices=("heap", "colstore"), default="heap")
    args = parser.parse_args()
    format_ = args.format or args.path.suffix.lstrip(".").lower()
    if format_ not in {"csv", "parquet"}:
        parser.error("specify --format csv or --format parquet")
    user = os.environ.get("PGUSER")
    password = os.environ.get("PGPASSWORD")
    if not user or not password:
        parser.error("PGUSER and PGPASSWORD must be set in the environment")
    connection = postgres_connection(user, password)
    try:
        options = dict(schema=args.schema, table=args.table, mode=args.mode, access_method=args.access_method)
        if format_ == "csv":
            count = load_csv(connection, args.path, delimiter=args.delimiter, null=args.null, **options)
        else:
            count = load_parquet(connection, args.path, batch_rows=args.batch_rows, **options)
        print(f"Loaded {count} rows")
    finally:
        connection.close()


if __name__ == "__main__":
    main()

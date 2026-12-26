# SPDX-License-Identifier: MIT
"""The small, bounded protobuf subset needed by Flight SQL statement queries.

Wire field numbers follow Apache Arrow FlightSql.proto. Unknown fields are
rejected so unsupported transactions and protocol additions never run silently.
No generated protobuf runtime is required for these two messages.
"""

PREFIX = "type.googleapis.com/arrow.flight.protocol.sql."
QUERY_TYPE = PREFIX + "CommandStatementQuery"
TICKET_TYPE = PREFIX + "TicketStatementQuery"
MAX_COMMAND_BYTES = 1024 * 1024


def varint(value):
    if value < 0:
        raise ValueError("negative protobuf length")
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    return bytes(result + bytes([value]))


def field(number, value):
    return varint((number << 3) | 2) + varint(len(value)) + value


def fields(data, allowed):
    data = bytes(data)
    if len(data) > MAX_COMMAND_BYTES:
        raise ValueError("Flight SQL command exceeds size limit")
    offset = 0
    result = {}

    def take_varint():
        nonlocal offset
        value = 0
        for shift in range(0, 64, 7):
            if offset >= len(data):
                raise ValueError("truncated protobuf integer")
            byte = data[offset]
            offset += 1
            if shift == 63 and byte > 1:
                raise ValueError("protobuf integer overflow")
            value |= (byte & 127) << shift
            if not byte & 128:
                return value
        raise ValueError("protobuf integer overflow")

    while offset < len(data):
        tag = take_varint()
        number, kind = tag >> 3, tag & 7
        if number not in allowed or kind != 2 or number in result:
            raise ValueError("unsupported or duplicate protobuf field")
        length = take_varint()
        if length > len(data) - offset:
            raise ValueError("truncated protobuf field")
        result[number] = data[offset:offset + length]
        offset += length
    return result


def pack_any(type_url, message):
    return field(1, type_url.encode("ascii")) + field(2, message)


def unpack_any(data, expected):
    envelope = fields(data, {1, 2})
    if envelope.get(1) != expected.encode("ascii") or 2 not in envelope:
        raise ValueError("unsupported Flight SQL command")
    return envelope[2]


def query_command(sql):
    return pack_any(QUERY_TYPE, field(1, sql.encode("utf-8")))


def parse_query(data):
    message = fields(unpack_any(data, QUERY_TYPE), {1})
    try:
        query = message[1].decode("utf-8")
    except (KeyError, UnicodeError) as error:
        raise ValueError("Flight SQL query must contain UTF-8 SQL") from error
    if not query.strip() or "\x00" in query:
        raise ValueError("Flight SQL query is empty or contains NUL")
    return query


def query_ticket(handle):
    return pack_any(TICKET_TYPE, field(1, handle))


def parse_ticket(data):
    message = fields(unpack_any(data, TICKET_TYPE), {1})
    handle = message.get(1, b"")
    if len(handle) != 32:
        raise ValueError("invalid Flight SQL statement handle")
    return handle


def single_statement(query):
    """Reject statement separators outside PostgreSQL strings and comments.

    standard_conforming_strings must be enabled on the executing connection.
    The protocol accepts SQL without a trailing semicolon.
    """
    import re
    index = 0
    while index < len(query):
        if query.startswith("--", index):
            end = query.find("\n", index + 2)
            index = len(query) if end < 0 else end + 1
        elif query.startswith("/*", index):
            depth = 1
            index += 2
            while index < len(query) and depth:
                if query.startswith("/*", index):
                    depth += 1
                    index += 2
                elif query.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            if depth:
                raise ValueError("unterminated SQL comment")
        elif query[index] in "'\"":
            quote = query[index]
            escaped = quote == "'" and index > 0 and query[index - 1] in "eE" and (index < 2 or not (query[index - 2].isalnum() or query[index - 2] in "_$" or ord(query[index - 2]) >= 128))
            index += 1
            while index < len(query):
                if escaped and query[index] == "\\":
                    index += 2
                elif query[index] == quote:
                    index += 1
                    if index < len(query) and query[index] == quote:
                        index += 1
                    else:
                        break
                else:
                    index += 1
            else:
                raise ValueError("unterminated SQL string")
        elif query[index] == "$" and (index == 0 or not (query[index - 1].isalnum() or query[index - 1] in "_$" or ord(query[index - 1]) >= 128)) and (match := re.match(r"\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$", query[index:])):
            delimiter = match.group()
            end = query.find(delimiter, index + len(delimiter))
            if end < 0:
                raise ValueError("unterminated SQL dollar string")
            index = end + len(delimiter)
        elif query[index] == ";":
            raise ValueError("Flight SQL accepts one statement without a semicolon terminator")
        else:
            index += 1
    return query

import re
import socket
import asyncio
import threading
import contextlib

import pytest
from unittest.mock import patch

import psycopg
from parameterized import parameterized

from posthog.psycopg_helpers import (
    BINARY_RESULT_ERROR,
    UNEXPECTED_FETCH_RESULT_ERROR,
    BinaryResultRefusedError,
    UserServerAsyncCursor,
    UserServerCursor,
    UserServerServerCursor,
    find_refused_result,
    prefer_routable_addresses,
    resolve_psycopg_hostaddr_with_timeout,
)

_V6 = ["2600:1f16:1c4:661c:d148:b481:5246:e29d", "2600:1f16:1c4:6621:c8f:607d:ea25:4345"]
_V4 = ["13.58.18.166", "16.59.10.57"]
_HELPERS = "posthog.psycopg_helpers"


class TestPreferRoutableAddresses:
    @parameterized.expand(
        [
            ("v6_first", [*_V6, *_V4]),
            ("interleaved", [_V6[0], _V4[0], _V6[1], _V4[1]]),
            ("v6_last", [*_V4, *_V6]),
        ]
    )
    def test_unroutable_addresses_are_dropped_when_ipv6_has_no_route(self, _name, addresses):
        # An unroutable address left at the end of the list is not just wasted latency: psycopg
        # reports only the last attempt's error, so it overwrites the real one from an address
        # that reached the server.
        with patch(f"{_HELPERS}.has_ipv6_route", return_value=False):
            assert prefer_routable_addresses(addresses) == _V4

    def test_every_address_stands_when_ipv6_routes(self):
        with patch(f"{_HELPERS}.has_ipv6_route", return_value=True):
            assert prefer_routable_addresses([*_V6, *_V4]) == [*_V6, *_V4]

    def test_a_v6_only_host_keeps_its_addresses(self):
        # Unroutable beats nothing to connect to — and the route probe can be wrong.
        with patch(f"{_HELPERS}.has_ipv6_route", return_value=False):
            assert prefer_routable_addresses(_V6) == _V6

    def test_anything_that_is_not_an_ipv6_address_survives(self):
        with patch(f"{_HELPERS}.has_ipv6_route", return_value=False):
            assert prefer_routable_addresses(["db.example.com", _V6[0]]) == ["db.example.com"]


def _chained(
    error: Exception, *, cause: BaseException | None = None, context: BaseException | None = None
) -> Exception:
    error.__cause__ = cause
    error.__context__ = context
    return error


def _context_cycle() -> Exception:
    first, second = RuntimeError("first"), RuntimeError("second")
    first.__context__, second.__context__ = second, first
    return first


_REFUSAL = BinaryResultRefusedError(BINARY_RESULT_ERROR)


class TestFindRefusedResult:
    @parameterized.expand(
        [
            ("the_refusal_itself", lambda: _REFUSAL, _REFUSAL),
            ("a_failed_rollback", lambda: _chained(psycopg.OperationalError("rollback"), context=_REFUSAL), _REFUSAL),
            (
                "two_errors_deep",
                lambda: _chained(RuntimeError("outer"), cause=_chained(OSError("close"), context=_REFUSAL)),
                _REFUSAL,
            ),
            ("no_refusal", lambda: _chained(psycopg.OperationalError("rollback"), context=OSError("close")), None),
            ("a_context_cycle", _context_cycle, None),
        ]
    )
    def test_finds_the_refusal_anywhere_in_the_chain(self, _name, make_error, expected) -> None:
        assert find_refused_result(make_error()) is expected


class TestResolveTemporaryFailure:
    @parameterized.expand(
        [
            ("try_again", socket.EAI_AGAIN, "Temporary failure in name resolution"),
            ("system_error", socket.EAI_SYSTEM, "System error"),
            ("out_of_memory", socket.EAI_MEMORY, "Memory allocation failure"),
        ]
    )
    def test_a_resolver_failure_raises_a_retryable_error_when_asked(self, _name, errno, message) -> None:
        with patch(f"{_HELPERS}.socket.getaddrinfo", side_effect=socket.gaierror(errno, message)):
            with pytest.raises(psycopg.OperationalError, match="Temporary failure"):
                resolve_psycopg_hostaddr_with_timeout("db.example.com", 5432, 5, raise_on_temporary_failure=True)

    def test_a_name_that_does_not_exist_stays_a_refusal(self) -> None:
        missing = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        with patch(f"{_HELPERS}.socket.getaddrinfo", side_effect=missing):
            assert (
                resolve_psycopg_hostaddr_with_timeout("db.example.com", 5432, 5, raise_on_temporary_failure=True)
                is None
            )

    def test_a_try_again_answer_is_none_by_default(self) -> None:
        blip = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        with patch(f"{_HELPERS}.socket.getaddrinfo", side_effect=blip):
            assert resolve_psycopg_hostaddr_with_timeout("db.example.com", 5432, 5) is None


# ---------------------------------------------------------------------------
# Binary-format result refusal.
#
# A minimal Postgres wire server answers one query with one text column.
# `binary_column_format` sets the format code in RowDescription: 0 is text,
# 1 is binary. The guarded cursors must refuse a binary result before parsing
# starts, so the value bytes do not matter.


def _pg_message(tag: bytes, body: bytes) -> bytes:
    return tag + (len(body) + 4).to_bytes(4, "big") + body


def _row_description(format_codes: list[int]) -> bytes:
    body = len(format_codes).to_bytes(2, "big")
    for format_code in format_codes:
        body += b"a\x00"  # column name
        body += (0).to_bytes(4, "big")  # table oid
        body += (0).to_bytes(2, "big")  # column attnum
        body += (25).to_bytes(4, "big")  # text oid
        body += (-1).to_bytes(2, "big", signed=True)  # typlen
        body += (-1).to_bytes(4, "big", signed=True)  # typmod
        body += format_code.to_bytes(2, "big")
    return _pg_message(b"T", body)


def _data_row(values: list[bytes]) -> bytes:
    body = len(values).to_bytes(2, "big")
    for value in values:
        body += len(value).to_bytes(4, "big") + value
    return _pg_message(b"D", body)


def _copy_out_response(overall_format: int) -> bytes:
    body = overall_format.to_bytes(1, "big") + (1).to_bytes(2, "big")
    body += (0).to_bytes(2, "big")  # the column format stays text
    return _pg_message(b"H", body)


def _error_response(message: str) -> bytes:
    # SQLSTATE 57P01 is admin_shutdown, which psycopg raises as an `OperationalError`.
    fields = [b"SERROR", b"VERROR", b"C57P01", b"M" + message.encode()]
    return _pg_message(b"E", b"".join(field + b"\x00" for field in fields) + b"\x00")


def _startup_ok() -> list[bytes]:
    messages = [_pg_message(b"R", (0).to_bytes(4, "big"))]  # AuthenticationOk
    for name, value in [
        (b"client_encoding", b"UTF8"),
        (b"server_version", b"16.0"),
        (b"standard_conforming_strings", b"on"),
    ]:
        messages.append(_pg_message(b"S", name + b"\x00" + value + b"\x00"))
    messages.append(_pg_message(b"K", (1234).to_bytes(4, "big") + (5678).to_bytes(4, "big")))
    messages.append(_pg_message(b"Z", b"I"))
    return messages


_CANCEL_REQUEST_CODE = 80877102


class _FakeUserDatabaseServer:
    """Answer every query on a loopback socket with one row in the given column format.

    A COPY to STDOUT gets the format as its overall format only, and its column stays text. A FETCH
    gets one column per entry of `fetch_column_formats`, so it can differ from the DESCRIBE of its
    cursor. With `binary_query_prefix`, only the queries that start with it get the given format,
    and the rest get text. A query that starts with `error_query_prefix` gets an error.
    """

    def __init__(
        self,
        binary_column_format: int,
        fetch_column_formats: list[int] | None = None,
        *,
        binary_query_prefix: bytes | None = None,
        error_query_prefix: bytes | None = None,
    ) -> None:
        self._binary_column_format = binary_column_format
        self._fetch_column_formats = fetch_column_formats or [binary_column_format]
        self._binary_query_prefix = binary_query_prefix
        self._error_query_prefix = error_query_prefix
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen()
        self.port = self._socket.getsockname()[1]
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Wake the blocked `accept()` with a last connection, then join its thread.

        Closing a listening socket does not wake `accept()` on Linux.
        """
        self._closing.set()
        socket.create_connection(("127.0.0.1", self.port)).close()
        self._thread.join()
        self._socket.close()

    def _serve(self) -> None:
        while True:
            connection, _ = self._socket.accept()
            if self._closing.is_set():
                connection.close()
                return
            threading.Thread(target=self._serve_connection, args=(connection,), daemon=True).start()

    def _serve_connection(self, connection: socket.socket) -> None:
        with connection:
            try:
                self._handle(connection)
            except OSError:
                pass

    def _handle(self, connection: socket.socket) -> None:
        # The startup packet has no message tag: a length, then the payload.
        header = self._recv_exact(connection, 4)
        payload = self._recv_exact(connection, int.from_bytes(header, "big") - 4)
        # psycopg cancels a failed `stream()` on a second connection and waits for the server to
        # close it, so the close must come at once or each such test waits out the cancel timeout.
        if int.from_bytes(payload[:4], "big") == _CANCEL_REQUEST_CODE:
            return
        self._send_all(connection, _startup_ok())
        # psycopg reads the transaction status in ReadyForQuery to decide between BEGIN and SAVEPOINT.
        status = b"I"
        parsed_query = b""
        while True:
            header = self._recv_exact(connection, 5)
            tag = header[0:1]
            length = int.from_bytes(header[1:5], "big")
            body = self._recv_exact(connection, length - 4) if length > 4 else b""
            if tag == b"Q":
                query = body.rstrip(b"\x00").lstrip().upper()
                status = self._answer_query(connection, query, status)
            elif tag == b"P":  # Parse: a statement name, then the query text
                parsed_query = body.split(b"\x00")[1].lstrip().upper()
                self._send_all(connection, _pg_message(b"1", b""))
            elif tag == b"B":  # Bind
                self._send_all(connection, _pg_message(b"2", b""))
            elif tag == b"D":  # Describe
                describes_cursor = body[1:] != b"\x00"
                if parsed_query.startswith(b"DECLARE") and not describes_cursor:
                    self._send_all(connection, _pg_message(b"n", b""))  # NoData
                else:
                    self._send_all(connection, _row_description([self._format_for(parsed_query)]))
            elif tag == b"E":  # Execute
                if parsed_query.startswith(b"DECLARE"):
                    self._send_all(connection, _pg_message(b"C", b"DECLARE CURSOR\x00"))
                else:
                    row = _data_row([self._value(self._format_for(parsed_query))])
                    self._send_all(connection, [row, _pg_message(b"C", b"SELECT 1\x00")])
            elif tag == b"S":  # Sync
                self._send_all(connection, _pg_message(b"Z", status))
            elif tag == b"X":  # Terminate
                return

    def _format_for(self, query: bytes) -> int:
        if self._binary_query_prefix is None or query.startswith(self._binary_query_prefix):
            return self._binary_column_format
        return 0

    def _value(self, format_code: int) -> bytes:
        return b"refused" if format_code else b"hello"

    def _answer_query(self, connection: socket.socket, query: bytes, status: bytes) -> bytes:
        if self._error_query_prefix is not None and query.startswith(self._error_query_prefix):
            status = b"E" if status == b"T" else status
            messages = [_error_response("the server is shutting down")]
        elif query.startswith(b"COPY") and query.endswith(b"TO STDOUT"):
            messages = [
                _copy_out_response(self._binary_column_format),
                _pg_message(b"d", self._value(self._binary_column_format) + b"\n"),
                _pg_message(b"c", b""),
                _pg_message(b"C", b"COPY 1\x00"),
            ]
        else:
            if query.startswith(b"BEGIN") or query.startswith(b"ROLLBACK TO"):
                status = b"T"
            elif query.startswith((b"COMMIT", b"ROLLBACK")):
                status = b"I"
            format_codes = self._fetch_column_formats if query.startswith(b"FETCH") else [self._format_for(query)]
            messages = [
                _row_description(format_codes),
                _data_row([self._value(format_code) for format_code in format_codes]),
                _pg_message(b"C", b"SELECT 1\x00"),
            ]
        self._send_all(connection, [*messages, _pg_message(b"Z", status)])
        return status

    def _send_all(self, connection: socket.socket, messages: bytes | list[bytes]) -> None:
        connection.sendall(b"".join(messages if isinstance(messages, list) else [messages]))

    def _recv_exact(self, connection: socket.socket, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            chunk = connection.recv(size - len(data))
            if not chunk:
                raise OSError("client closed the connection")
            data.extend(chunk)
        return bytes(data)


def _execute(cursor: psycopg.Cursor) -> list[tuple]:
    return cursor.execute("SELECT a FROM example").fetchall()


def _stream(cursor: psycopg.Cursor) -> list[tuple]:
    return list(cursor.stream("SELECT a FROM example"))


def _copy_out(cursor: psycopg.Cursor) -> bytes:
    with cursor.copy("COPY example TO STDOUT") as copy:
        return b"".join(copy)


def _server_cursor_fetch(cursor: psycopg.Cursor) -> list[tuple]:
    with UserServerServerCursor(cursor.connection, "example") as server_cursor:
        server_cursor.execute("SELECT a FROM example")
        return server_cursor.fetchmany(1)


class TestRefuseBinaryResults:
    @parameterized.expand([("execute", _execute), ("stream", _stream), ("copy", _copy_out)])
    def test_user_server_cursor_refuses_a_binary_format_result(self, _name, read) -> None:
        server = _FakeUserDatabaseServer(binary_column_format=1)
        try:
            with contextlib.closing(
                psycopg.connect(host="127.0.0.1", port=server.port, sslmode="disable", cursor_factory=UserServerCursor)
            ) as connection:
                with connection.cursor() as cursor:
                    with pytest.raises(BinaryResultRefusedError, match="binary-format result"):
                        read(cursor)
                    with pytest.raises(psycopg.ProgrammingError):
                        cursor.fetchall()
        finally:
            server.close()

    @parameterized.expand(
        [
            ("binary_description", 1, None, BINARY_RESULT_ERROR),
            ("wider_fetch", 0, [0, 0, 0], UNEXPECTED_FETCH_RESULT_ERROR),
            ("binary_fetch", 0, [1], BINARY_RESULT_ERROR),
        ]
    )
    def test_user_server_server_cursor_refuses_a_result_it_cannot_load_safely(
        self, _name, binary_column_format, fetch_column_formats, message
    ) -> None:
        server = _FakeUserDatabaseServer(binary_column_format, fetch_column_formats)
        try:
            with psycopg.connect(host="127.0.0.1", port=server.port, sslmode="disable") as connection:
                with UserServerServerCursor(connection, "example") as cursor:
                    with pytest.raises(BinaryResultRefusedError, match=re.escape(message)):
                        cursor.execute("SELECT a FROM example")
                        cursor.fetchmany(1)
        finally:
            server.close()

    @parameterized.expand(
        [
            ("execute", _execute, [("hello",)]),
            ("copy", _copy_out, b"hello\n"),
            ("server_cursor", _server_cursor_fetch, [("hello",)]),
        ]
    )
    def test_user_server_cursor_accepts_a_text_format_result(self, _name, read, expected) -> None:
        server = _FakeUserDatabaseServer(binary_column_format=0)
        try:
            with psycopg.connect(
                host="127.0.0.1", port=server.port, sslmode="disable", cursor_factory=UserServerCursor
            ) as connection:
                with connection.cursor() as cursor:
                    assert read(cursor) == expected
        finally:
            server.close()

    def test_user_server_async_cursor_refuses_a_binary_format_result(self) -> None:
        server = _FakeUserDatabaseServer(binary_column_format=1)
        try:
            asyncio.run(self._run_binary_query(server.port))
        finally:
            server.close()

    async def _run_binary_query(self, port: int) -> None:
        async with await psycopg.AsyncConnection.connect(
            host="127.0.0.1", port=port, sslmode="disable", cursor_factory=UserServerAsyncCursor
        ) as connection:
            async with connection.cursor() as cursor:
                with pytest.raises(BinaryResultRefusedError, match="binary-format result"):
                    await cursor.execute("SELECT a FROM example")

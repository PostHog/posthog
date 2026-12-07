import socket
import struct
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest

import pytds

from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.connection import (
    MSSQL_DOMAIN_LOGIN_ERROR,
    MSSQL_UNSUPPORTED_LOGIN_CHARACTER_ERROR,
    _BoundedWriter,
    lift_size_limits,
    open_connection,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source import (
    _CONNECTION_DROPPED_ERROR,
    _CONNECTION_TIMED_OUT_ERROR,
    _RESPONSE_TOO_LARGE_MESSAGE,
    _SERVER_UNREACHABLE_VALIDATION_ERROR,
    MSSQLErrors,
    MSSQLSource,
)


@contextmanager
def _loopback_peer(answer: Callable[[socket.socket], None] | None) -> Iterator[int]:
    """Yield a loopback port. With `answer` a peer accepts one connection, without it nothing listens."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    if answer is None:
        # Bound and not listening, so the connect is refused and no other test can take the port.
        try:
            yield port
        finally:
            listener.close()
        return

    def _serve() -> None:
        peer, _ = listener.accept()
        with peer:
            answer(peer)

    listener.listen(1)
    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        thread.join(5)
        listener.close()


def _drop(peer: socket.socket) -> None:
    pass


def _answer_in_another_protocol(peer: socket.socket) -> None:
    peer.recv(4096)
    peer.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")


def _send_a_byte_now_and_then(peer: socket.socket) -> None:
    # Each byte arrives inside the socket timeout of one wait, so only a limit on the whole login ends it.
    peer.recv(4096)
    released = threading.Event()
    try:
        while not released.wait(0.05):
            peer.sendall(b"\x04")
    except OSError:
        pass


@pytest.mark.parametrize(
    "answer, expected_validation_message",
    [
        (None, _SERVER_UNREACHABLE_VALIDATION_ERROR),
        (_drop, _CONNECTION_DROPPED_ERROR),
        # A peer that is not a SQL Server makes the TDS parser raise its own error type.
        (_answer_in_another_protocol, _CONNECTION_DROPPED_ERROR),
        (_send_a_byte_now_and_then, _CONNECTION_TIMED_OUT_ERROR),
    ],
    ids=["nothing_listens", "peer_drops_the_login", "peer_is_not_sql_server", "peer_stalls_the_login"],
)
@pytest.mark.parametrize("require_encryption", [False, True])
def test_failed_connect_raises_an_error_the_source_classifies(answer, expected_validation_message, require_encryption):
    with _loopback_peer(answer) as port:
        with pytest.raises(pytds.OperationalError) as error:
            open_connection(
                "127.0.0.1",
                port,
                server_name="db.example.com",
                database="d",
                user="u",
                password="p",
                login_timeout_seconds=0.5,
                work_timeout_seconds=5,
                work_max_bytes=None,
                require_encryption=require_encryption,
            )

    message = str(error.value)
    # A login that only timed out can succeed later, so the sync retries it. The rest stop the sync.
    timed_out = expected_validation_message == _CONNECTION_TIMED_OUT_ERROR
    assert error_message_matches(message, MSSQLSource().get_non_retryable_errors()) is not timed_out
    assert not timed_out or error_message_matches(message, MSSQLSource().get_retryable_errors())
    assert next(text for key, text in MSSQLErrors.items() if key in message) == expected_validation_message


@pytest.mark.parametrize(
    "user, password, expected_error",
    [
        # python-tds writes wrong offsets for a character outside the Basic Multilingual Plane.
        ("u", "p\U0001f600", MSSQL_UNSUPPORTED_LOGIN_CHARACTER_ERROR),
        # As a SQL login, a domain user would send the domain password to the server.
        ("CORP\\alice", "p", MSSQL_DOMAIN_LOGIN_ERROR),
    ],
    ids=["character_outside_the_bmp", "domain_user"],
)
def test_login_the_driver_cannot_send_correctly_is_refused_before_the_connect(user, password, expected_error, mocker):
    dial = mocker.patch("socket.create_connection")
    with pytest.raises(pytds.OperationalError, match=expected_error):
        open_connection(
            "127.0.0.1",
            1,
            server_name="db.example.com",
            database="d",
            user=user,
            password=password,
            login_timeout_seconds=0.5,
            work_timeout_seconds=5,
            work_max_bytes=None,
            require_encryption=False,
        )

    dial.assert_not_called()
    assert error_message_matches(expected_error, MSSQLSource().get_non_retryable_errors())


def test_packet_size_from_the_server_cannot_exceed_the_protocol_limit():
    # The server names the size, and the writer allocates a buffer of that size at once.
    writer = _BoundedWriter(None, 4096, None)
    writer.bufsize = 32767
    with pytest.raises(pytds.InterfaceError):
        writer.bufsize = 2_000_000_000


_LOGIN7 = 0x10
_TDS74 = 0x74000004
_DONE = b"\xfd" + struct.pack("<HHQ", 0, 0, 0)


def _read_exactly(peer: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = peer.recv(size - len(data))
        if not chunk:
            raise ConnectionError("The client closed the connection")
        data += chunk
    return data


def _read_message(peer: socket.socket) -> int:
    packet_type, last = 0, False
    while not last:
        header = _read_exactly(peer, 8)
        packet_type, status, length = struct.unpack(">BBH", header[:4])
        _read_exactly(peer, length - 8)
        last = bool(status & 1)
    return packet_type


def _send_reply(peer: socket.socket, payload: bytes) -> None:
    # Until the login sets a packet size, the client reads packets of up to 4096 bytes.
    chunks = [payload[i : i + 4088] for i in range(0, len(payload), 4088)] or [b""]
    for number, chunk in enumerate(chunks, start=1):
        status = 1 if number == len(chunks) else 0
        peer.sendall(struct.pack(">BBHHBB", 0x04, status, len(chunk) + 8, 0, number % 256, 0) + chunk)


def _prelogin_reply(*, mars: bool) -> bytes:
    options = [(0x00, struct.pack(">LH", 0x10000000, 0)), (0x01, b"\x02"), (0x04, bytes([mars]))]
    table, data = b"", b""
    for token, value in options:
        table += struct.pack(">BHH", token, 5 * len(options) + 1 + len(data), len(value))
        data += value
    return table + b"\xff" + data


def _b_varchar(text: str) -> bytes:
    return bytes([len(text)]) + text.encode("utf-16-le")


def _loginack(tds_version: int) -> bytes:
    body = b"\x01" + struct.pack(">L", tds_version) + _b_varchar("SQL Server") + struct.pack(">L", 0x10000000)
    return b"\xad" + struct.pack("<H", len(body)) + body


def _env_change(change_type: int, value: str) -> bytes:
    body = bytes([change_type]) + _b_varchar(value) + _b_varchar("")
    return b"\xe3" + struct.pack("<H", len(body)) + body


def _login_reply(*tokens: bytes, tds_version: int = _TDS74) -> bytes:
    # The database change keeps python-tds from sending a `USE` query after the login.
    return _loginack(tds_version) + _env_change(1, "d") + b"".join(tokens)


def _info(text: str) -> bytes:
    body = struct.pack("<iBBH", 5701, 1, 0, len(text)) + text.encode("utf-16-le")
    body += _b_varchar("db") + _b_varchar("") + struct.pack("<i", 1)
    return b"\xab" + struct.pack("<H", len(body)) + body


def _varbinary_max_value_cut_short() -> bytes:
    metadata = b"\x81" + struct.pack("<H", 1) + struct.pack("<IHBH", 0, 0, 0xA5, 0xFFFF) + _b_varchar("v")
    return metadata + b"\xd1" + struct.pack("<QI", 100, 100) + b"x" * 10


def _null_rows(rows: int, columns: int, *, more: bool = False) -> bytes:
    nullable_int = struct.pack("<IHBB", 0, 1, 0x26, 4)
    metadata = b"\x81" + struct.pack("<H", columns) + (nullable_int + _b_varchar("c")) * columns
    done = b"\xfd" + struct.pack("<HHQ", int(more), 0, 0)
    return metadata + (b"\xd2" + b"\xff" * ((columns + 7) // 8)) * rows + done


class _FakeSqlServer:
    def __init__(self, login_reply: bytes, *, mars: bool = False, query_reply: bytes | None = None) -> None:
        self._login_reply = login_reply
        self._mars = mars
        self._query_reply = query_reply
        self.received_packet_types: list[int] = []

    def __call__(self, peer: socket.socket) -> None:
        try:
            self.received_packet_types.append(_read_message(peer))
            _send_reply(peer, _prelogin_reply(mars=self._mars))
            self.received_packet_types.append(_read_message(peer))
            _send_reply(peer, self._login_reply)
            if self._query_reply is not None:
                self.received_packet_types.append(_read_message(peer))
                _send_reply(peer, self._query_reply)
        except (ConnectionError, OSError):
            pass


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "login_reply, mars, expected_reason, expected_validation_message",
    [
        (b"", True, "turned on MARS", _CONNECTION_DROPPED_ERROR),
        (_login_reply(_DONE, tds_version=0x70000000), False, "TDS version", _CONNECTION_DROPPED_ERROR),
        (_login_reply(_env_change(3, "rot13"), _DONE), False, "not a text encoding", _CONNECTION_DROPPED_ERROR),
        (_login_reply(_info("m") * 1001, _DONE), False, "messages in one reply", _CONNECTION_DROPPED_ERROR),
        (_login_reply(_info("m" * 30_000) * 20, _DONE), False, "bytes", _RESPONSE_TOO_LARGE_MESSAGE),
    ],
    ids=[
        "mars",
        "tds_7_0",
        "non_text_charset",
        "message_limit",
        "login_size_limit",
    ],
)
def test_unsupported_login_reply_is_refused(login_reply, mars, expected_reason, expected_validation_message):
    server = _FakeSqlServer(login_reply, mars=mars)
    with _loopback_peer(server) as port:
        with pytest.raises(pytds.OperationalError) as error:
            open_connection(
                "127.0.0.1",
                port,
                server_name="db.example.com",
                database="d",
                user="u",
                password="p",
                login_timeout_seconds=5,
                work_timeout_seconds=5,
                work_max_bytes=None,
                require_encryption=False,
            )

    message = str(error.value)
    assert expected_reason in message
    assert error_message_matches(message, MSSQLSource().get_non_retryable_errors())
    assert next(text for key, text in MSSQLErrors.items() if key in message) == expected_validation_message
    # MARS is refused at the pre-login, before the client sends its login.
    assert server.received_packet_types == ([0x12] if mars else [0x12, _LOGIN7])


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "query_reply, expected_error",
    [
        (_varbinary_max_value_cut_short(), pytds.ClosedConnectionError),
        (_null_rows(6, 2), pytds.OperationalError),
    ],
    ids=["incomplete_value", "value_limit"],
)
def test_unsupported_query_reply_is_refused(query_reply, expected_error):
    server = _FakeSqlServer(_login_reply(_DONE), query_reply=query_reply)
    with _loopback_peer(server) as port:
        connection = open_connection(
            "127.0.0.1",
            port,
            server_name="db.example.com",
            database="d",
            user="u",
            password="p",
            login_timeout_seconds=5,
            work_timeout_seconds=5,
            work_max_bytes=1024 * 1024,
            work_max_values=10,
            require_encryption=False,
        )
        with pytest.raises(expected_error) as error, connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchall()

    if expected_error is pytds.OperationalError:
        assert next(text for key, text in MSSQLErrors.items() if key in str(error.value)) == _RESPONSE_TOO_LARGE_MESSAGE
        assert error_message_matches(str(error.value), MSSQLSource().get_non_retryable_errors())


def _connect_with_one_value_allowed(port: int) -> pytds.Connection:
    return open_connection(
        "127.0.0.1",
        port,
        server_name="db.example.com",
        database="d",
        user="u",
        password="p",
        login_timeout_seconds=5,
        work_timeout_seconds=5,
        work_max_bytes=1024 * 1024,
        work_max_values=1,
        require_encryption=False,
    )


def test_lifted_size_limits_let_the_next_reply_through():
    server = _FakeSqlServer(_login_reply(_DONE), query_reply=_null_rows(6, 2))
    with _loopback_peer(server) as port:
        connection = _connect_with_one_value_allowed(port)
        lift_size_limits(connection)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert len(cursor.fetchall()) == 6


def test_rest_of_a_pending_reply_is_read_under_the_limits():
    server = _FakeSqlServer(_login_reply(_DONE), query_reply=_null_rows(1, 1, more=True) + _null_rows(20, 1))
    with _loopback_peer(server) as port:
        connection = _connect_with_one_value_allowed(port)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert len(cursor.fetchall()) == 1
        with pytest.raises(pytds.OperationalError, match="values"):
            lift_size_limits(connection)

import socket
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
    open_connection,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source import (
    _CONNECTION_DROPPED_ERROR,
    _CONNECTION_TIMED_OUT_ERROR,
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
            require_encryption=False,
        )

    dial.assert_not_called()
    assert error_message_matches(expected_error, MSSQLSource().get_non_retryable_errors())


def test_packet_size_from_the_server_cannot_exceed_the_protocol_limit():
    # The server names the size, and the writer allocates a buffer of that size at once.
    writer = _BoundedWriter(None, 4096, None)  # type: ignore[arg-type]
    writer.bufsize = 32767
    with pytest.raises(pytds.InterfaceError):
        writer.bufsize = 2_000_000_000

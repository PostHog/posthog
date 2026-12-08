"""Opens one TDS connection to SQL Server with python-tds.

`pytds.connect` is not used, because it cannot do these things this source needs:

- Encrypt without a certificate check. It only encrypts with a CA file, and it always verifies.
- Refuse a redirect. It follows the server's routing answer to any host, with no host check.
- Fail on the first refused connect. It retries inside the login timeout and then raises a
  `TimeoutError` with no message.
- Limit how long a peer can hold the connection, how much it can send, and how large a packet
  buffer it can ask for.
- Refuse the server settings that this source does not support: MARS, a TDS version before 7.1,
  and a charset that is not a text encoding.

So this module fills `_TdsLogin` and drives `_TdsSocket` as `pytds.connect` does, with subclasses of
the private session, reader and writer classes. These are private names, which is why `python-tds` is
pinned to one version in `pyproject.toml`.
"""

from __future__ import annotations

import os
import time
import uuid
import codecs
import socket
import weakref
import collections

import pytds
import pytds.tz
import OpenSSL.SSL
from pytds import lcid, tds_base
from pytds.connection import NonMarsConnection
from pytds.tds_reader import _TdsReader
from pytds.tds_session import _TdsSession
from pytds.tds_socket import _TdsSocket
from pytds.tds_writer import _TdsWriter

# Stable prefixes, matched by `MSSQLSource.get_non_retryable_errors` and `MSSQLErrors`.
MSSQL_SERVER_UNREACHABLE_ERROR = "Could not open a TCP connection to SQL Server"
MSSQL_SERVER_CONNECTION_FAILED_ERROR = "SQL Server connection failed during the login"
MSSQL_CONNECT_TIMED_OUT_ERROR = "connection timed out"
# Stable prefix, matched by `MSSQLSource.get_retryable_errors`. The server was reachable, so a
# later attempt can succeed.
MSSQL_LOGIN_TIMED_OUT_ERROR = "SQL Server did not finish the login in time"
MSSQL_DOMAIN_LOGIN_ERROR = "SQL Server domain logins are not supported"
MSSQL_UNSUPPORTED_LOGIN_CHARACTER_ERROR = (
    "SQL Server login value holds a character outside the Basic Multilingual Plane"
)
# Stable prefix, matched by `MSSQLSource.get_non_retryable_errors` and `MSSQLErrors`.
MSSQL_RESPONSE_TOO_LARGE_ERROR = "SQL Server sent more data than the limit for this work"

# The largest packet the TDS protocol allows.
_MAX_PACKET_SIZE = 32767
_LOGIN_MAX_BYTES = 1024 * 1024
# python-tds keeps every error and info message of a reply in memory. The queries of this source send
# a few messages.
_MAX_SERVER_MESSAGES = 1000


class MSSQLRedirectError(Exception):
    """The server answered the login with a routing instruction to another host.

    This module never dials that host. Nothing has checked it.
    """

    def __init__(self, host: str, port: int) -> None:
        super().__init__(f"SQL Server redirected the connection to {host}:{port}")
        self.host = host
        self.port = port


class _DeadlineSocket:
    """The TCP socket of one connection, with a time limit and size limits on a whole unit of work.

    A socket timeout limits one wait for bytes. A peer that sends a few bytes inside each wait
    never reaches it, and so holds the thread, the socket and the SSH tunnel for as long as it
    likes. Here every wait gets only the time that is left of the unit of work, and the wait after
    that raises `TimeoutError`.

    python-tds keeps a whole result set in memory for `fetchall`, so the size limits bound the memory
    that one unit of work can use. A row of nulls is a few bits on the wire and a tuple in memory,
    so the bytes alone do not bound it, and the column values of the rows are counted too.
    """

    def __init__(self, sock: socket.socket, timeout_seconds: float, max_bytes: int | None) -> None:
        self._sock = sock
        self._closed = False
        self.restart(timeout_seconds, max_bytes)

    def restart(self, timeout_seconds: float, max_bytes: int | None = None, max_values: int | None = None) -> None:
        """Start a new unit of work that has `timeout_seconds` to finish, may receive `max_bytes`, and may
        read `max_values` column values."""
        self._deadline = time.monotonic() + timeout_seconds
        self._max_bytes = max_bytes
        self._received = 0
        self._max_values = max_values
        self._values = 0

    def _count(self, received: int) -> None:
        self._received += received
        if self._max_bytes is not None and self._received > self._max_bytes:
            raise pytds.OperationalError(f"{MSSQL_RESPONSE_TOO_LARGE_ERROR} ({self._max_bytes} bytes)")

    def lift_size_limits(self) -> None:
        self._max_bytes = None
        self._max_values = None

    def count_values(self, values: int) -> None:
        self._values += values
        if self._max_values is not None and self._values > self._max_values:
            raise pytds.OperationalError(f"{MSSQL_RESPONSE_TOO_LARGE_ERROR} ({self._max_values} values)")

    def _arm(self) -> None:
        # python-tds closes the socket when a read fails, and its next statement still writes to
        # it. That write must fail as the closed connection it is, and not as a bad file descriptor.
        if self._closed:
            raise pytds.ClosedConnectionError()
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out")
        self._sock.settimeout(remaining)

    def recv(self, size: int) -> bytes:
        self._arm()
        data = self._sock.recv(size)
        self._count(len(data))
        return data

    def recv_into(self, buffer: bytearray | memoryview, size: int = 0, flags: int = 0) -> int:
        self._arm()
        received = self._sock.recv_into(buffer, size, flags)
        self._count(received)
        return received

    def sendall(self, buf: bytes, flags: int = 0) -> None:
        self._arm()
        self._sock.sendall(buf, flags)

    def gettimeout(self) -> float | None:
        return self._sock.gettimeout()

    def settimeout(self, timeout: float | None) -> None:
        # python-tds lifts the socket timeout while it waits for a commit or a rollback. The deadline stays.
        pass

    def close(self) -> None:
        self._closed = True
        self._sock.close()


class _BoundedWriter(_TdsWriter):
    """A packet writer that refuses a buffer larger than the protocol allows.

    The server names the packet size, and python-tds allocates a buffer of that size at once. The
    stock writer takes any size, so a peer could make the process allocate until it is killed.
    """

    @property
    def bufsize(self) -> int:
        return len(self._buf)

    @bufsize.setter
    def bufsize(self, bufsize: int) -> None:
        if bufsize > _MAX_PACKET_SIZE:
            raise pytds.InterfaceError(f"The server asked for a packet size of {bufsize} bytes")
        _TdsWriter.bufsize.fset(self, bufsize)


class _GuardedReader(_TdsReader):
    """A packet reader that raises `ClosedConnectionError` when a reply ends before a value is complete.

    The stock reader returns no bytes there. Most of its callers raise that error on no bytes, and
    the one that reads a `max` value loops forever.
    """

    def recv(self, size: int) -> bytes:
        data = super().recv(size)
        if size and not data and self.stream_finished():
            self._session.close()
            raise pytds.ClosedConnectionError()
        return data


class _GuardedSession(_TdsSession):
    """A session that refuses a reply with more messages than `_MAX_SERVER_MESSAGES`, and counts the
    column values of each row against the limit of the unit of work."""

    _work: _DeadlineSocket

    def process_msg(self, marker: int) -> None:
        if len(self.messages) >= _MAX_SERVER_MESSAGES:
            self.bad_stream(f"The server sent more than {_MAX_SERVER_MESSAGES} messages in one reply")
        super().process_msg(marker)

    def process_row(self) -> None:
        self._count_values()
        super().process_row()

    def process_nbcrow(self) -> None:
        self._count_values()
        super().process_nbcrow()

    def _count_values(self) -> None:
        if self.res_info is not None:
            self._work.count_values(len(self.res_info.columns))


class _GuardedTdsSocket(_TdsSocket):
    """A `_TdsSocket` that refuses the server settings that this source does not support.

    python-tds writes each of these settings to an attribute of the socket while it reads a reply,
    so each attribute is a property here that raises before python-tds acts on the value.
    """

    def __init__(self, *, sock: _DeadlineSocket, login: tds_base._TdsLogin, **kwargs) -> None:
        super().__init__(sock=sock, login=login, **kwargs)
        session = self._main_session
        session.__class__ = _GuardedSession
        session._work = sock
        session._writer = _BoundedWriter(sock, login.blocksize, session)
        session._reader = _GuardedReader(session, sock)

    @property
    def _mars_enabled(self) -> bool:
        return False

    @_mars_enabled.setter
    def _mars_enabled(self, enabled: bool) -> None:
        # This source does not use MARS, and the session that `__init__` sets up must stay the one in use.
        if enabled:
            raise pytds.InterfaceError("The server turned on MARS, which the login did not ask for")

    @property
    def tds_version(self) -> int:
        return self._tds_version

    @tds_version.setter
    def tds_version(self, version: int) -> None:
        # Before TDS 7.1, python-tds decodes text with the codec that the server names, see `server_codec`.
        if version < tds_base.TDS71:
            raise pytds.InterfaceError(f"The server chose TDS version {version:#x}, which is not supported")
        self._tds_version = version

    @property
    def server_codec(self) -> codecs.CodecInfo:
        return self._server_codec

    @server_codec.setter
    def server_codec(self, codec: codecs.CodecInfo) -> None:
        # `codecs.lookup` also returns codecs that are not text encodings, and those cannot decode text.
        if not codec._is_text_encoding:
            raise pytds.InterfaceError(f"The server chose the charset {codec.name}, which is not a text encoding")
        self._server_codec = codec


_deadline_sockets: weakref.WeakKeyDictionary[pytds.Connection, _DeadlineSocket] = weakref.WeakKeyDictionary()


def restart_deadline(connection: pytds.Connection, timeout_seconds: float) -> None:
    """Give `connection` `timeout_seconds` for its next unit of work, such as one batch of rows."""
    _deadline_sockets[connection].restart(timeout_seconds)


def lift_size_limits(connection: pytds.Connection) -> None:
    """Remove the size limits of the current unit of work of `connection`, and keep its deadline.

    The rest of a pending reply is read first, under the limits. Otherwise the next statement reads
    it, when the limits are gone.
    """
    with connection.cursor() as cursor:
        cursor.cancel()
    _deadline_sockets[connection].lift_size_limits()


def close_connection(connection: pytds.Connection) -> None:
    """Close `connection` and its socket.

    python-tds ends an encrypted connection with a TLS shutdown before it closes the socket. The
    shutdown raises when the peer is already gone, and the socket would then stay open.
    """
    try:
        connection.close()
    except (OSError, OpenSSL.SSL.Error):
        pass
    finally:
        _deadline_sockets[connection].close()


def _tls_context() -> OpenSSL.SSL.Context:
    # The source has never verified the server certificate, and the connect form says so. A SQL
    # Server without a configured certificate presents a self-signed one, so a check would refuse it.
    context = OpenSSL.SSL.Context(OpenSSL.SSL.TLS_CLIENT_METHOD)
    context.set_verify(OpenSSL.SSL.VERIFY_NONE, None)
    # SQL Server does not speak TLS 1.3 inside the TDS pre-login exchange.
    context.set_max_proto_version(OpenSSL.SSL.TLS1_2_VERSION)
    return context


def open_connection(
    address: str,
    port: int,
    *,
    server_name: str,
    database: str,
    user: str,
    password: str,
    login_timeout_seconds: float,
    work_timeout_seconds: float,
    work_max_bytes: int | None,
    work_max_values: int | None = None,
    require_encryption: bool,
) -> pytds.Connection:
    """Connect to `address` and log in. The connection is in autocommit mode.

    `address` is the only host dialled. `server_name` is the name the login and the TLS handshake
    carry, so a gateway that routes on the name still sees it when `address` is a pinned IP.

    The TCP connect and the login each get `login_timeout_seconds`. All work after the login gets
    `work_timeout_seconds` in total, may receive `work_max_bytes` and may read `work_max_values` column
    values, until the caller starts a new unit with `restart_deadline`. `None` puts no limit on either.

    Raises `pytds.OperationalError` with a stable prefix when the server cannot be reached or drops
    the login, and `MSSQLRedirectError` when it routes the login to another host.
    """
    # python-tds counts the characters of a login value where the protocol counts UTF-16 code
    # units. A character outside the Basic Multilingual Plane is two units, so every value after
    # it would sit at the wrong offset, and the server would read a wrong password.
    # A user of the form `DOMAIN\user` is a Windows domain login, which needs NTLM. python-tds sends
    # its NTLM answer in the wrong kind of packet, and as a SQL login it would send the domain
    # password to the server. So the login is refused before anything is sent.
    if "\\" in user:
        raise pytds.OperationalError(MSSQL_DOMAIN_LOGIN_ERROR)
    if any(ord(character) > 0xFFFF for value in (server_name, database, user, password) for character in value):
        raise pytds.OperationalError(MSSQL_UNSUPPORTED_LOGIN_CHARACTER_ERROR)

    login = tds_base._TdsLogin()
    login.client_host_name = socket.gethostname()[:128]
    login.library = "Python TDS Library"
    login.app_name = "PostHog"
    # The login refuses a server name of more than 128 characters, and a DNS name can have 253.
    # python-tds encodes the name as ASCII for the TLS handshake.
    if not server_name.isascii():
        try:
            server_name = server_name.encode("idna").decode("ascii")
        except UnicodeError as e:
            raise pytds.OperationalError(f"{MSSQL_SERVER_UNREACHABLE_ERROR} ({server_name}:{port}): {e}") from e
    login.server_name = server_name if len(server_name) <= 128 else address
    # The error classifiers match the English text of the server.
    login.language = "us_english"
    login.port = port
    login.user_name = user
    login.password = password
    login.database = database
    login.tds_version = tds_base.TDS74
    login.client_lcid = lcid.LANGID_ENGLISH_US
    login.pid = os.getpid()
    login.client_id = uuid.getnode()
    login.client_tz = pytds.tz.local
    # The flag `pytds.connect` sets. It turns ANSI_DEFAULTS on, as an ODBC client does.
    login.option_flag2 = tds_base.TDS_ODBC_ON
    login.connect_timeout = login_timeout_seconds
    login.query_timeout = work_timeout_seconds
    login.bytes_to_unicode = True
    login.servers = collections.deque([(address, port, "")])
    login.tls_ctx = _tls_context()
    login.validate_host = False
    # With ENCRYPT_OFF, a server that can encrypt still encrypts the login packet, and the whole
    # connection when it requires that. A server that cannot encrypt gets the login in the clear.
    # ENCRYPT_ON makes the server encrypt the whole connection or refuse.
    login.enc_login_only = not require_encryption
    login.enc_flag = pytds.PreLoginEnc.ENCRYPT_ON if require_encryption else pytds.PreLoginEnc.ENCRYPT_OFF

    try:
        sock = socket.create_connection((address, port), login_timeout_seconds)
    except TimeoutError as e:
        raise pytds.OperationalError(
            f"{MSSQL_SERVER_UNREACHABLE_ERROR} ({server_name}:{port}): {MSSQL_CONNECT_TIMED_OUT_ERROR}"
        ) from e
    except OSError as e:
        raise pytds.OperationalError(f"{MSSQL_SERVER_UNREACHABLE_ERROR} ({server_name}:{port}): {e}") from e

    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        transport = _DeadlineSocket(sock, login_timeout_seconds, _LOGIN_MAX_BYTES)
        tds_socket = _GuardedTdsSocket(
            sock=transport,
            login=login,
            row_strategy=pytds.tuple_row_strategy,
            autocommit=True,
        )
        try:
            route = tds_socket.login()
        except pytds.DatabaseError:
            # The server answered the login with its own error, such as error 18456.
            raise
        except TimeoutError as e:
            raise pytds.OperationalError(
                f"{MSSQL_LOGIN_TIMED_OUT_ERROR} ({server_name}:{port}): {MSSQL_CONNECT_TIMED_OUT_ERROR}"
            ) from e
        except Exception as e:
            # Every other failure means the peer dropped the exchange or did not speak TDS. python-tds
            # raises whatever its parser hit on bytes it cannot read, such as a `ValueError`.
            raise pytds.OperationalError(
                f"{MSSQL_SERVER_CONNECTION_FAILED_ERROR} ({server_name}:{port}): {type(e).__name__}: {e}"
            ) from e
        if route is not None:
            raise MSSQLRedirectError(route["server"], route["port"])
        transport.restart(work_timeout_seconds, work_max_bytes, work_max_values)
        connection = NonMarsConnection(pooling=False, key=(), tds_socket=tds_socket)
        _deadline_sockets[connection] = transport
        return connection
    except BaseException:
        sock.close()
        raise

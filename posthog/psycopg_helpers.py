from __future__ import annotations

import socket
import ipaddress
import threading
from collections.abc import Callable
from functools import lru_cache
from time import monotonic
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg import sql
from psycopg.pq import Format
from psycopg.rows import TupleRow

if TYPE_CHECKING:
    from psycopg.abc import PQGen

    # `psycopg.pq.PGresult` is a variable swapped at import time, so the protocol is the type.
    from psycopg.pq.abc import PGresult

# A public address that is only ever connected to on a connectionless socket, so no packet is sent.
# Any global unicast v6 address would do — this one is a root nameserver.
_IPV6_ROUTE_PROBE_ADDRESS = "2001:500:2f::f"


@lru_cache(maxsize=1)
def has_ipv6_route() -> bool:
    """Whether this host can route to the public IPv6 internet.

    A UDP `connect` picks a source address from the routing table without sending anything, so this
    costs a syscall and no network round trip. Cached: a pod's routing table does not change under
    it, and this sits in front of every outbound database connection.
    """
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
            probe.connect((_IPV6_ROUTE_PROBE_ADDRESS, 53))
        return True
    except OSError:
        return False


def prefer_routable_addresses(addresses: list[str]) -> list[str]:
    """Drop addresses in a family this host cannot route to, unless that would leave nothing.

    A dual-stack hostname resolves IPv6-first by RFC 6724, so on an IPv4-only host every v6 address
    fails with ENETUNREACH. Keeping them costs more than latency: psycopg reports only the LAST
    attempt's error, so a trailing unroutable address masks the real, actionable error raised by an
    address that did reach the server — and a caller that decides what to do next by reading that
    message (see the libpq `options` fallback in the postgres source) then decides on the wrong one.

    A v6-only host keeps its addresses: unroutable beats nothing to connect to.
    """
    if has_ipv6_route():
        return addresses

    def _is_ipv6(address: str) -> bool:
        try:
            return ipaddress.ip_address(address.strip("[]")).version == 6
        except ValueError:
            return False

    routable = [a for a in addresses if not _is_ipv6(a)]
    return routable or addresses


# The resolver answers with one of these when the lookup itself failed, rather than reaching a
# verdict on the name: the resolver was unreachable or timed out (EAI_AGAIN), or the lookup could
# not complete locally (EAI_SYSTEM, EAI_MEMORY). A caller that refuses the host on one of these
# blames the customer for a failure on our side, so they stay retryable. Every other code is an
# answer about the name itself.
_TEMPORARY_RESOLUTION_ERRNOS = frozenset({socket.EAI_AGAIN, socket.EAI_SYSTEM, socket.EAI_MEMORY})


def is_temporary_resolution_failure(error: BaseException) -> bool:
    """Whether a failed lookup is the resolver failing, rather than an answer about the name."""
    return isinstance(error, socket.gaierror) and error.errno in _TEMPORARY_RESOLUTION_ERRNOS


# The bounded lookup's own transient failures. A classifier that matches on the message reuses
# these strings, so a reword here cannot silently drop the classification.
HOST_RESOLUTION_TIMEOUT_ERROR = "Timed out resolving database host name"
TEMPORARY_HOST_RESOLUTION_ERROR = "Temporary failure resolving database host name"


def is_resolvable_hostname(host: str) -> bool:
    """Whether `host` is a name a resolver would look up: not empty, not a Unix socket path, not an IP literal."""
    if not host or host.startswith("/"):
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return True
    return False


def resolve_psycopg_hostaddr_with_timeout(
    host: str,
    port: int,
    timeout: float,
    *,
    fail_on_resolution_error: bool = False,
    abort_check: Callable[[], None] | None = None,
    raise_on_temporary_failure: bool = False,
) -> list[str] | None:
    """Resolve a hostname before psycopg's unbounded Python-side DNS lookup.

    `raise_on_temporary_failure` turns a resolver failure that is not an answer about the name
    (see `is_temporary_resolution_failure`) into a retryable `psycopg.OperationalError` instead of
    `None`, for callers that treat `None` as a name that does not exist.
    """
    if not is_resolvable_hostname(host):
        return None

    addrinfo: list[Any] = []
    lookup_error: list[BaseException] = []

    def _lookup() -> None:
        try:
            addrinfo.extend(socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP, type=socket.SOCK_STREAM))
        except BaseException as error:  # noqa: BLE001 — re-raised on the calling thread below
            lookup_error.append(error)

    # A daemon lets the caller abandon a stalled OS resolver without pinning the query worker.
    thread = threading.Thread(target=_lookup, daemon=True)
    thread.start()
    deadline = monotonic() + timeout
    while thread.is_alive():
        if abort_check is not None:
            abort_check()
        remaining_seconds = deadline - monotonic()
        if remaining_seconds <= 0:
            raise psycopg.OperationalError(f"{HOST_RESOLUTION_TIMEOUT_ERROR} after {timeout}s")
        thread.join(min(remaining_seconds, 1.0 if abort_check is not None else remaining_seconds))
    if abort_check is not None:
        abort_check()
    if lookup_error:
        if raise_on_temporary_failure and is_temporary_resolution_failure(lookup_error[0]):
            raise psycopg.OperationalError(TEMPORARY_HOST_RESOLUTION_ERROR) from lookup_error[0]
        if isinstance(lookup_error[0], OSError):
            if fail_on_resolution_error:
                raise psycopg.OperationalError("Could not resolve database host name") from lookup_error[0]
            return None
        raise lookup_error[0]
    if not addrinfo:
        if fail_on_resolution_error:
            raise psycopg.OperationalError("Could not resolve database host name")
        return None

    seen: set[str] = set()
    addresses: list[str] = []
    for info in addrinfo:
        address = str(info[4][0])
        if address not in seen:
            seen.add(address)
            addresses.append(address)
    return prefer_routable_addresses(addresses)


# The warehouse sources match error text to decide what retries. Keep these messages stable.
BINARY_RESULT_ERROR = "the database server sent a binary-format result that PostHog did not request"
UNEXPECTED_FETCH_RESULT_ERROR = "the database server sent a FETCH result that does not match its cursor description"


class BinaryResultRefusedError(psycopg.errors.ProtocolViolation):
    """The server sent a binary-format result. It does so again on every retry.

    Retry policies that match on class name use this type: psycopg also raises a plain
    `ProtocolViolation` for transient failures, such as a pooler dropping the connection.
    """


class UnexpectedFetchResultError(BinaryResultRefusedError):
    """A FETCH result has a different column count from the DESCRIBE of its server cursor.

    It subclasses the binary-result refusal, so the `isinstance` checks that treat that refusal as
    permanent, such as the CDC error classifier, treat this one the same way.
    """


def find_refused_result(error: BaseException) -> BinaryResultRefusedError | None:
    """Return the refused result in the cause or context chain of `error`, or `None` when there is none.

    Cleanup after a refusal, such as a rollback or a cursor close, can fail with its own error. That error then
    holds the refusal only as its cause or context.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, BinaryResultRefusedError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def raise_refused_result(error: BaseException) -> None:
    """Raise the refused result in the chain of `error`, when there is one.

    Call it before a retry on the same server, which would only get the same refusal again.
    """
    refused = find_refused_result(error)
    if refused is not None:
        raise refused


def _reject_binary_result_formats(result: PGresult | None) -> None:
    if result is None:
        return
    # `fformat` returns 0 for text. Any other value is a binary format code.
    # psycopg picks its COPY formatter from the overall format of the result alone.
    if result.binary_tuples or any(result.fformat(field) for field in range(result.nfields)):
        raise BinaryResultRefusedError(BINARY_RESULT_ERROR)


class RefuseBinaryResultsMixin:
    """Refuse binary-format result columns on connections to user-controlled database servers.

    PostHog requests text results only, so a binary format code in RowDescription comes from the
    server alone. The check runs before psycopg parses a row, so no row reaches the C binary loaders.

    The mixin overrides two private psycopg methods. `pyproject.toml` pins psycopg, and the wire
    tests in `posthog/test/test_psycopg_helpers.py` fail if an upgrade moves either one:

    - `_select_current_result` binds the loaders of a buffered result. It serves execute,
      executemany, pipelines, COPY (so `COPY ... (FORMAT BINARY)` is refused), and the DESCRIBE of
      a server cursor. The check runs first, so a refused result is never selected.
    - `_stream_fetchone_gen` stores one `stream()` chunk and binds its loaders. The check runs
      before `stream()` parses the first row. A later fetch on the cursor still fails, because
      `_check_result_for_fetch` accepts only a complete result.

    A server cursor binds its loaders once, at the DESCRIBE, and each FETCH reuses them.
    `UserServerServerCursor` checks that each FETCH matches the DESCRIBE.
    """

    _results: list[PGresult]

    def _select_current_result(self, i: int, format: Format | None = None) -> None:
        _reject_binary_result_formats(self._results[i])
        super()._select_current_result(i, format=format)  # type: ignore[misc]

    def _stream_fetchone_gen(self, first: bool) -> PQGen[PGresult | None]:
        result = yield from super()._stream_fetchone_gen(first)  # type: ignore[misc]
        if first:
            _reject_binary_result_formats(result)
        return result


class UserServerCursor(RefuseBinaryResultsMixin, psycopg.Cursor):
    """Cursor for a connection to a database server that a user controls."""


class UserServerAsyncCursor(RefuseBinaryResultsMixin, psycopg.AsyncCursor):
    """Async cursor for a connection to a database server that a user controls."""


class UserServerAsyncClientCursor(RefuseBinaryResultsMixin, psycopg.AsyncClientCursor):
    """Async client-side binding cursor for a connection to a database server that a user controls."""


class UserServerServerCursor(RefuseBinaryResultsMixin, psycopg.ServerCursor):
    """Server cursor for a connection to a database server that a user controls.

    psycopg decodes each FETCH with the loaders bound at the DESCRIBE, but it takes the column count
    from the FETCH result. A server that sends more columns than it described makes the C row loader
    read past the end of its loader list. `_fetch_gen` is a copy of psycopg's own that refuses such a
    FETCH, and a binary-format one, before it loads a row. The wire tests in
    `posthog/test/test_psycopg_helpers.py` fail if a psycopg upgrade changes the original.
    """

    def _fetch_gen(self, num: int | None) -> PQGen[list[TupleRow]]:
        if self.closed:
            raise psycopg.InterfaceError("the cursor is closed")
        if not self._described:
            yield from self._start_query()
            yield from self._describe_gen()

        query = sql.SQL("FETCH FORWARD {} FROM {}").format(
            sql.SQL("ALL") if num is None else sql.Literal(num),
            sql.Identifier(self._name),
        )
        result = yield from self._conn._exec_command(query, result_format=self._format)
        assert result is not None

        _reject_binary_result_formats(result)
        if self.pgresult is None or result.nfields != self.pgresult.nfields:
            raise UnexpectedFetchResultError(UNEXPECTED_FETCH_RESULT_ERROR)

        self.pgresult = result
        self._tx.set_pgresult(result, set_loaders=False)
        return self._tx.load_rows(0, result.ntuples, self._make_row)

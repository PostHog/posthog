"""Messages between the Flight process, the forkserver and its children.

A frame is a 4-byte big-endian length and that many bytes. A message is two frames: a JSON object header,
then a body of raw bytes, which can be empty.
"""

import json
import struct
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from products.warehouse_sources.backend.facade.connector_gateway import MAX_RESPONSE_BYTES

_LENGTH = struct.Struct(">I")
MAX_HEADER_BYTES = 64 * 1024
MAX_BODY_BYTES = MAX_RESPONSE_BYTES + 1024 * 1024

# The header keys and values of the protocol. The Flight process sends `run` or `describe`. For `run`, the
# forkserver sends `forked` when the child starts, then `exit` with an `ExitReason`. The body of `exit` is the
# child's encoded `ActionResponse`, or empty when the child did not send one.
OP_RUN = "run"
OP_DESCRIBE = "describe"
EVENT_FORKED = "forked"
EVENT_EXIT = "exit"


class ExitReason(StrEnum):
    OK = "ok"
    TIMEOUT = "timeout"
    CHILD_CRASHED = "child_crashed"
    RESOURCE_LIMIT = "resource_limit"
    CANCELLED = "cancelled"
    # The forkserver did not start a child for these two.
    DRAINING = "draining"
    FORK_FAILED = "fork_failed"


CHILD_EXIT_REASONS = frozenset(
    {ExitReason.OK, ExitReason.TIMEOUT, ExitReason.CHILD_CRASHED, ExitReason.RESOURCE_LIMIT, ExitReason.CANCELLED}
)


class FramingError(ValueError):
    pass


@dataclass(frozen=True, kw_only=True, slots=True)
class Message:
    header: dict[str, Any]
    body: bytes = b""


def encode_message(header: dict[str, Any], body: bytes = b"") -> bytes:
    data = json.dumps(header).encode()
    return _LENGTH.pack(len(data)) + data + _LENGTH.pack(len(body)) + body


class MessageReader:
    """Collects bytes from a stream and returns each message once all of it has arrived."""

    def __init__(self, *, max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self._buffer = bytearray()
        self._header: dict[str, Any] | None = None
        self._max_body_bytes = max_body_bytes

    def feed(self, data: bytes) -> None:
        self._buffer += data

    def next_message(self) -> Message | None:
        if self._header is None:
            frame = self._take_frame(MAX_HEADER_BYTES)
            if frame is None:
                return None
            header = json.loads(frame)
            if not isinstance(header, dict):
                raise FramingError("a message header must be a JSON object")
            self._header = header
        body = self._take_frame(self._max_body_bytes)
        if body is None:
            return None
        message = Message(header=self._header, body=body)
        self._header = None
        return message

    def _take_frame(self, limit: int) -> bytes | None:
        if len(self._buffer) < _LENGTH.size:
            return None
        (length,) = _LENGTH.unpack_from(self._buffer)
        if length > limit:
            raise FramingError(f"a frame of {length} bytes is over the limit of {limit}")
        end = _LENGTH.size + length
        if len(self._buffer) < end:
            return None
        frame = bytes(self._buffer[_LENGTH.size : end])
        del self._buffer[:end]
        return frame

import struct

import pytest

from ..framing import FramingError, MessageReader, encode_message


def _header_frame(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data + struct.pack(">I", 0)


@pytest.mark.parametrize(
    "data",
    [
        _header_frame(b"[" * 20_000 + b"]" * 20_000),
        _header_frame(b"[1, 2]"),
        _header_frame(b"not json"),
        encode_message({"event": "exit"}, b"x" * 11),
    ],
    ids=["deeply nested header", "header not an object", "header not JSON", "body over the limit"],
)
def test_reader_refuses_a_bad_message_with_a_framing_error(data: bytes) -> None:
    reader = MessageReader(max_body_bytes=10)
    reader.feed(data)

    with pytest.raises(FramingError):
        reader.next_message()

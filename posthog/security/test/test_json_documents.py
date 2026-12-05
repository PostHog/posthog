import time
import socket
import threading
import contextlib
from collections.abc import Iterator

import pytest
from unittest.mock import patch

import requests

from posthog.security.json_documents import JSONDocumentFetchError, fetch_json_document

DRIP_INTERVAL_SECONDS = 0.02
FETCH_TIMEOUT_SECONDS = 0.25
SERVER_LIFETIME_SECONDS = 5


@contextlib.contextmanager
def _dripping_server(head: bytes) -> Iterator[str]:
    """Serves `head`, then one byte at a time, each well inside the read timeout, until the test ends."""
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve() -> None:
        conn, _ = listener.accept()
        with conn, contextlib.suppress(OSError):
            conn.recv(65536)
            conn.sendall(head)
            give_up_at = time.monotonic() + SERVER_LIFETIME_SECONDS
            # The pace is the behavior under test: each byte resets a read timeout, and only a total deadline ends it.
            while not stop.wait(DRIP_INTERVAL_SECONDS) and time.monotonic() < give_up_at:
                conn.sendall(b"x")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/document.json"
    finally:
        stop.set()
        thread.join()
        listener.close()


class TestFetchDeadline:
    @pytest.mark.parametrize(
        "head",
        [
            pytest.param(b"HTTP/1.1 200 OK\r\nX-Slow: ", id="headers"),
            pytest.param(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n", id="body"),
        ],
    )
    def test_a_server_that_sends_one_byte_at_a_time_hits_the_total_deadline(self, head: bytes) -> None:
        with (
            _dripping_server(head) as url,
            patch("posthog.security.json_documents.https_document_url_error", return_value=None),
            patch(
                "posthog.security.json_documents.pinned_session",
                side_effect=lambda _url: contextlib.nullcontext(requests.Session()),
            ),
        ):
            started = time.monotonic()
            with pytest.raises(JSONDocumentFetchError, match="total time limit"):
                fetch_json_document(
                    url,
                    what="The document",
                    max_size=1_000_000,
                    timeout_seconds=FETCH_TIMEOUT_SECONDS,
                    user_agent="test",
                )

        assert time.monotonic() - started < SERVER_LIFETIME_SECONDS / 2

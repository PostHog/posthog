import io
import time
import socket
import threading
import contextlib
from collections.abc import Iterator

import pytest
from unittest.mock import patch

import urllib3
import requests
from requests.adapters import HTTPAdapter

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
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        stop.set()
        thread.join()
        listener.close()


def _session(proxy: str | None) -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    if proxy:
        session.proxies = {"http": proxy}
    return session


class TestFetchDeadline:
    @pytest.mark.parametrize(
        "head",
        [
            pytest.param(b"HTTP/1.1 200 OK\r\nX-Slow: ", id="headers"),
            pytest.param(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n", id="body"),
            pytest.param(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\nX-Trailer: ",
                id="chunk_trailer",
            ),
        ],
    )
    @pytest.mark.parametrize("through_proxy", [False, True], ids=["direct", "through_proxy"])
    def test_a_server_that_sends_one_byte_at_a_time_hits_the_total_deadline(
        self, head: bytes, through_proxy: bool
    ) -> None:
        with _dripping_server(head) as server:
            # Through a proxy, the dripping server stands in for the proxy that relays the document's slow bytes.
            url = "http://document.example.com/document.json" if through_proxy else f"{server}/document.json"
            session = _session(server if through_proxy else None)
            with (
                patch("posthog.security.json_documents.https_document_url_error", return_value=None),
                patch(
                    "posthog.security.json_documents.pinned_session",
                    side_effect=lambda _url: contextlib.nullcontext(session),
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


class _RecordingAdapter(HTTPAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[requests.PreparedRequest] = []

    def send(self, request: requests.PreparedRequest, *args: object, **kwargs: object) -> requests.Response:
        self.sent.append(request)
        raw = urllib3.HTTPResponse(body=io.BytesIO(b"{}"), status=200, preload_content=False)
        return self.build_response(request, raw)


def test_a_netrc_login_is_not_sent_to_the_document_host(tmp_path, monkeypatch) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text("default login someone password not-a-real-password\n")
    monkeypatch.setenv("NETRC", str(netrc))
    adapter = _RecordingAdapter()
    session = requests.Session()
    session.mount("https://", adapter)

    with patch(
        "posthog.security.json_documents.pinned_session",
        side_effect=lambda _url: contextlib.nullcontext(session),
    ):
        fetch_json_document(
            "https://document.example.com/document.json",
            what="The document",
            max_size=1_000,
            timeout_seconds=FETCH_TIMEOUT_SECONDS,
            user_agent="test",
        )

    assert "Authorization" not in adapter.sent[0].headers

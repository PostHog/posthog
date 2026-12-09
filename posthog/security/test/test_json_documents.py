import io
import ssl
import time
import socket
import datetime
import ipaddress
import threading
import contextlib
from collections.abc import Iterator

import pytest
from unittest.mock import patch

import urllib3
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from requests.adapters import HTTPAdapter

from posthog.security.json_documents import JSONDocumentFetchError, fetch_json_document

DRIP_INTERVAL_SECONDS = 0.02
FETCH_TIMEOUT_SECONDS = 0.25
SERVER_LIFETIME_SECONDS = 5
DOCUMENT_HOST = "document.example.com"


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    """A self-signed certificate for the document host and 127.0.0.1, as (certificate path, key path)."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, DOCUMENT_HOST)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(DOCUMENT_HOST), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    directory = tmp_path_factory.mktemp("tls")
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return str(cert_path), str(key_path)


@contextlib.contextmanager
def _dripping_server(head: bytes, certificate: tuple[str, str], *, as_proxy: bool) -> Iterator[int]:
    """Serves `head` over TLS, then one byte at a time, each well inside the read timeout, until the test ends.

    As a proxy, it first accepts a CONNECT and then plays the document host through the tunnel, the way the
    egress proxy relays a slow server.
    """
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*certificate)
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve() -> None:
        conn, _ = listener.accept()
        with contextlib.suppress(OSError):
            if as_proxy:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            with tls.wrap_socket(conn, server_side=True) as tls_conn:
                tls_conn.recv(65536)
                tls_conn.sendall(head)
                give_up_at = time.monotonic() + SERVER_LIFETIME_SECONDS
                # The pace is the behavior under test: each byte resets a read timeout, and only a total deadline
                # ends it.
                while not stop.wait(DRIP_INTERVAL_SECONDS) and time.monotonic() < give_up_at:
                    tls_conn.sendall(b"x")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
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
            pytest.param(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\nX-Trailer: ",
                id="chunk_trailer",
            ),
        ],
    )
    @pytest.mark.parametrize("through_proxy", [False, True], ids=["direct", "through_proxy"])
    def test_a_server_that_sends_one_byte_at_a_time_hits_the_total_deadline(
        self, head: bytes, through_proxy: bool, certificate: tuple[str, str]
    ) -> None:
        with _dripping_server(head, certificate, as_proxy=through_proxy) as port:
            session = requests.Session()
            session.trust_env = False
            session.verify = certificate[0]
            if through_proxy:
                session.proxies = {"https": f"http://127.0.0.1:{port}"}
                url = f"https://{DOCUMENT_HOST}/document.json"
            else:
                url = f"https://127.0.0.1:{port}/document.json"
            with patch(
                "posthog.security.json_documents.pinned_session",
                side_effect=lambda _url: contextlib.nullcontext(session),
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


@contextlib.contextmanager
def _slow_https_proxy(certificate: tuple[str, str]) -> Iterator[int]:
    """A proxy reached over TLS that answers the CONNECT one byte at a time, each well inside the read timeout."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*certificate)
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve() -> None:
        conn, _ = listener.accept()
        with contextlib.suppress(OSError), tls.wrap_socket(conn, server_side=True) as tls_conn:
            tls_conn.recv(65536)
            tls_conn.sendall(b"HTTP/1.1 200 Connection established\r\nX-Slow: ")
            give_up_at = time.monotonic() + SERVER_LIFETIME_SECONDS
            while not stop.wait(DRIP_INTERVAL_SECONDS) and time.monotonic() < give_up_at:
                tls_conn.sendall(b"x")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        thread.join()
        listener.close()


def test_the_total_deadline_ends_a_slow_connect_from_an_https_proxy(certificate: tuple[str, str]) -> None:
    with _slow_https_proxy(certificate) as port:
        session = requests.Session()
        session.trust_env = False
        session.verify = certificate[0]
        session.proxies = {"https": f"https://127.0.0.1:{port}"}
        with patch(
            "posthog.security.json_documents.pinned_session",
            side_effect=lambda _url: contextlib.nullcontext(session),
        ):
            started = time.monotonic()
            with pytest.raises(JSONDocumentFetchError, match="total time limit"):
                fetch_json_document(
                    f"https://{DOCUMENT_HOST}/document.json",
                    what="The document",
                    max_size=1_000_000,
                    timeout_seconds=FETCH_TIMEOUT_SECONDS,
                    user_agent="test",
                )

    assert time.monotonic() - started < SERVER_LIFETIME_SECONDS / 2


@contextlib.contextmanager
def _answering_server(answer: bytes, certificate: tuple[str, str]) -> Iterator[int]:
    """Answers one request over TLS with `answer`, then closes the connection."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*certificate)
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        conn, _ = listener.accept()
        with contextlib.suppress(OSError), tls.wrap_socket(conn, server_side=True) as tls_conn:
            tls_conn.recv(65536)
            tls_conn.sendall(answer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        thread.join()
        listener.close()


@pytest.mark.parametrize(
    "answer,error",
    [
        pytest.param(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n"
            + b"".join(b"Set-Cookie: c%d=%s\r\n" % (number, b"x" * 1000) for number in range(50))
            + b"\r\n{}",
            None,
            id="cookies",
        ),
        pytest.param(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
            + b"".join(b"Content-Type: application/json; p%d=%s\r\n" % (number, b"x" * 1000) for number in range(50))
            + b"\r\n{}",
            None,
            id="many_conflicting_content_types",
        ),
        pytest.param(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: application/json\r\n"
            + b"Content-Type: application/json\r\n\r\n{}",
            None,
            id="repeated_identical_content_type",
        ),
        pytest.param(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-ffffffffffffffffffffffffffffffff\r\n",
            JSONDocumentFetchError,
            id="chunk_length_out_of_range",
        ),
    ],
)
def test_a_hostile_answer_is_refused_or_read_without_side_effects(
    answer: bytes, error: type[Exception] | None, certificate: tuple[str, str]
) -> None:
    with _answering_server(answer, certificate) as port:
        session = requests.Session()
        session.trust_env = False
        session.verify = certificate[0]
        with patch(
            "posthog.security.json_documents.pinned_session",
            side_effect=lambda _url: contextlib.nullcontext(session),
        ):
            with pytest.raises(error) if error else contextlib.nullcontext():
                _, response = fetch_json_document(
                    f"https://127.0.0.1:{port}/document.json",
                    what="The document",
                    max_size=1_000,
                    timeout_seconds=FETCH_TIMEOUT_SECONDS,
                    user_agent="test",
                )
                assert response.headers.get("Content-Type") in (None, "application/json")

    assert not session.cookies


class _RecordingAdapter(HTTPAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[requests.PreparedRequest] = []

    def send(self, request: requests.PreparedRequest, *args: object, **kwargs: object) -> requests.Response:
        self.sent.append(request)
        raw = urllib3.HTTPResponse(body=io.BytesIO(b"{}"), status=200, preload_content=False)
        return self.build_response(request, raw)


class _RedirectingAdapter(HTTPAdapter):
    def send(self, request: requests.PreparedRequest, *args: object, **kwargs: object) -> requests.Response:
        raw = urllib3.HTTPResponse(
            body=io.BytesIO(b""),
            status=302,
            headers={"Location": "https://elsewhere.example.com/"},
            preload_content=False,
        )
        return self.build_response(request, raw)


def test_a_refused_redirect_reports_its_status() -> None:
    session = requests.Session()
    session.mount("https://", _RedirectingAdapter())

    with patch(
        "posthog.security.json_documents.pinned_session",
        side_effect=lambda _url: contextlib.nullcontext(session),
    ):
        with pytest.raises(JSONDocumentFetchError, match="redirect") as raised:
            fetch_json_document(
                "https://document.example.com/document.json",
                what="The document",
                max_size=1_000,
                timeout_seconds=FETCH_TIMEOUT_SECONDS,
                user_agent="test",
            )

    assert raised.value.status_code == 302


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

import pytest

from posthog.settings import data_warehouse

WRITER_URL = "postgres://writer.example.com/queue"
READER_URL = "postgres://reader.example.com/queue"


@pytest.mark.parametrize(
    "reader_url,expected",
    [
        (None, WRITER_URL),
        ("", WRITER_URL),
        (READER_URL, READER_URL),
    ],
)
def test_reader_database_url_falls_back_to_writer(reader_url: str | None, expected: str) -> None:
    assert data_warehouse._resolve_reader_database_url(reader_url, WRITER_URL) == expected

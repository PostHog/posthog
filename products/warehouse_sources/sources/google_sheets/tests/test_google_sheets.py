import datetime
from collections.abc import Iterable
from typing import Any, cast
from urllib.parse import urlencode

import pytest
from unittest import mock

import gspread
import requests
from google.auth import exceptions as google_auth_exceptions

from products.warehouse_sources.sources.google_sheets._config import GoogleSheetsSourceConfig
from products.warehouse_sources.sources.google_sheets.google_sheets import (
    _REQUEST_TIMEOUT_SECONDS,
    GOOGLE_SHEETS_API_VERSION_V4,
    GoogleSheetsRowsMovedError,
    GoogleSheetsServiceAccountKeyInvalidError,
    _assert_unique_normalized_column_names,
    _get_worksheet,
    _retry_on_transient_api_error,
    discover_worksheet_schemas,
    get_schemas,
    google_sheets_client,
    google_sheets_source,
)
from products.warehouse_sources.sources.google_sheets.source import GoogleSheetsSource
from products.warehouse_sources.sources.sdk import SCHEMA_RESOURCE_ID_METADATA_KEY
from products.warehouse_sources.sources.sdk.testing import CredentialsServiceFailure


def _api_error(
    status_code: int, message: str = "transient", status: str = "UNAVAILABLE"
) -> gspread.exceptions.APIError:
    mock_response = mock.MagicMock()
    mock_response.json.return_value = {"error": {"code": status_code, "message": message, "status": status}}
    return gspread.exceptions.APIError(mock_response)


def test_get_worksheet_backoff():
    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client"
        ) as mock_google_sheets_client,
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"),
    ):
        mock_spreadsheet = mock.MagicMock()
        mock_get_worksheet_by_id = mock.MagicMock()

        mock_response = mock.MagicMock()
        mock_response.json.return_value = {
            "error": {
                "code": 429,
                "message": "Rate limit exceeded",
                "status": "RESOURCE_EXHAUSTED",
            }
        }

        mock_get_worksheet_by_id.side_effect = gspread.exceptions.APIError(mock_response)

        instance = mock_google_sheets_client.return_value
        instance.open_by_url.return_value = mock_spreadsheet
        mock_spreadsheet.get_worksheet_by_id = mock_get_worksheet_by_id

        with pytest.raises(gspread.exceptions.APIError):
            _get_worksheet("url", 1)

        assert mock_get_worksheet_by_id.call_count == 10


@pytest.mark.parametrize("status_code", [409, 429, 500, 502, 503, 504])
def test_get_worksheet_retries_transient_api_errors(status_code):
    """Transient API errors (quota 429s and 5xx server errors like
    "[500]: Internal error encountered.") should be retried with backoff, not
    re-raised on the first occurrence."""
    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client"
        ) as mock_google_sheets_client,
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"),
    ):
        mock_spreadsheet = mock.MagicMock()
        mock_get_worksheet_by_id = mock.MagicMock()

        mock_response = mock.MagicMock()
        mock_response.json.return_value = {
            "error": {
                "code": status_code,
                "message": "Internal error encountered.",
                "status": "INTERNAL",
            }
        }

        mock_get_worksheet_by_id.side_effect = gspread.exceptions.APIError(mock_response)

        instance = mock_google_sheets_client.return_value
        instance.open_by_url.return_value = mock_spreadsheet
        mock_spreadsheet.get_worksheet_by_id = mock_get_worksheet_by_id

        # Use a unique worksheet id per status code to avoid the module-level TTLCache
        with pytest.raises(gspread.exceptions.APIError):
            _get_worksheet("transient-url", status_code)

        assert mock_get_worksheet_by_id.call_count == 10


@pytest.mark.parametrize("status_code", [409, 429, 500, 502, 503, 504])
def test_get_schemas_retries_transient_api_errors(status_code):
    """Schema discovery (`open_by_url`/`worksheets`) hits the Sheets API just like
    `_get_worksheet`, so a transient quota 429 or 5xx server error (e.g.
    "[500]: Internal error encountered.") must be retried with backoff rather than
    failing the whole sync on the first occurrence."""
    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client"
        ) as mock_google_sheets_client,
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"),
    ):
        mock_response = mock.MagicMock()
        mock_response.json.return_value = {
            "error": {"code": status_code, "message": "Internal error encountered.", "status": "INTERNAL"}
        }

        instance = mock_google_sheets_client.return_value
        instance.open_by_url.side_effect = gspread.exceptions.APIError(mock_response)

        config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

        with pytest.raises(gspread.exceptions.APIError):
            get_schemas(config)

        assert instance.open_by_url.call_count == 10


def test_get_schemas_does_not_retry_non_transient_api_error():
    """A non-transient API error (e.g. 400) raised during schema discovery should be
    raised immediately without burning through the retry budget."""
    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client"
        ) as mock_google_sheets_client,
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"),
    ):
        mock_response = mock.MagicMock()
        mock_response.json.return_value = {
            "error": {"code": 400, "message": "Bad request", "status": "INVALID_ARGUMENT"}
        }

        instance = mock_google_sheets_client.return_value
        instance.open_by_url.side_effect = gspread.exceptions.APIError(mock_response)

        config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

        with pytest.raises(gspread.exceptions.APIError):
            get_schemas(config)

        assert instance.open_by_url.call_count == 1


def test_get_worksheet_does_not_retry_non_transient_api_error():
    """A non-transient API error (e.g. 400) should be raised immediately without
    burning through the retry budget."""
    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client"
        ) as mock_google_sheets_client,
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"),
    ):
        mock_spreadsheet = mock.MagicMock()
        mock_get_worksheet_by_id = mock.MagicMock()

        mock_response = mock.MagicMock()
        mock_response.json.return_value = {
            "error": {"code": 400, "message": "Bad request", "status": "INVALID_ARGUMENT"}
        }

        mock_get_worksheet_by_id.side_effect = gspread.exceptions.APIError(mock_response)

        instance = mock_google_sheets_client.return_value
        instance.open_by_url.return_value = mock_spreadsheet
        mock_spreadsheet.get_worksheet_by_id = mock_get_worksheet_by_id

        with pytest.raises(gspread.exceptions.APIError):
            _get_worksheet("non-transient-url", 400)

        assert mock_get_worksheet_by_id.call_count == 1


@pytest.mark.parametrize(
    "call_site",
    [
        pytest.param(
            lambda: get_schemas(
                GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
            ),
            id="get_schemas",
        ),
        # Use a unique url/id to avoid the module-level TTLCache returning a prior result
        pytest.param(lambda: _get_worksheet("permission-error-url", 999), id="_get_worksheet"),
    ],
)
def test_reraises_permission_error_with_message(call_site):
    with mock.patch(
        "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client"
    ) as mock_google_sheets_client:
        instance = mock_google_sheets_client.return_value
        instance.open_by_url.side_effect = PermissionError()

        with pytest.raises(PermissionError) as exc_info:
            call_site()

        assert "Spreadsheet access denied" in str(exc_info.value)


@pytest.mark.parametrize("status_code", [409, 429, 500, 502, 503, 504])
def test_retry_on_transient_api_error_retries_then_exhausts(status_code):
    """The shared retry helper must retry transient API errors (quota 429s, 5xx
    server errors like "[503]: The service is currently unavailable.", and 409
    concurrency conflicts) with backoff."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        fn = mock.MagicMock(side_effect=_api_error(status_code))

        with pytest.raises(gspread.exceptions.APIError):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 10


def _api_error_with_status(
    status_code: int, body: dict[str, Any] | None, text: str = ""
) -> gspread.exceptions.APIError:
    """Build an APIError whose HTTP status and body can differ. When `body` is None the
    JSON body is unparseable, mirroring a transient 5xx returned by a gateway/proxy with a
    non-JSON payload — gspread then falls back to `code == -1`."""
    mock_response = mock.MagicMock()
    mock_response.status_code = status_code
    if body is None:
        mock_response.json.side_effect = ValueError("no json")
        mock_response.text = text
    else:
        mock_response.json.return_value = body
    return gspread.exceptions.APIError(mock_response)


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_retry_on_transient_api_error_retries_5xx_with_non_json_body(status_code):
    """A transient 5xx/429 can arrive with a non-JSON body (e.g. a gateway/proxy error
    page), in which case gspread sets `code` to -1. The retry decision must fall back to
    the HTTP status so the genuinely transient error is still retried rather than failing
    the sync on the first attempt."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        error = _api_error_with_status(status_code, body=None, text="upstream connect error")
        assert error.code == -1  # gspread couldn't parse a code out of the body
        fn = mock.MagicMock(side_effect=error)

        with pytest.raises(gspread.exceptions.APIError):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 10


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_retry_on_transient_api_error_retries_when_code_is_string(status_code):
    """Some error envelopes carry the code as a string, so `e.code` is e.g. "500" and a
    direct membership test against the integer set misses it. The retry decision must still
    recognise the transient status via the HTTP status code."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        body = {"error": {"code": str(status_code), "message": "Internal error encountered.", "status": "INTERNAL"}}
        error = _api_error_with_status(status_code, body=body)
        fn = mock.MagicMock(side_effect=error)

        with pytest.raises(gspread.exceptions.APIError):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 10


def test_retry_on_transient_api_error_does_not_retry_4xx_with_non_json_body():
    """A non-transient 4xx with an unparseable body must still be raised immediately — the
    HTTP-status fallback should only retry the transient codes, not everything."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        error = _api_error_with_status(400, body=None, text="Bad Request")
        fn = mock.MagicMock(side_effect=error)

        with pytest.raises(gspread.exceptions.APIError):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 1


def test_retry_on_transient_api_error_does_not_retry_non_transient():
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        fn = mock.MagicMock(side_effect=_api_error(400, status="INVALID_ARGUMENT"))

        with pytest.raises(gspread.exceptions.APIError):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError("Connection aborted."),
        requests.exceptions.ReadTimeout("Read timed out. (read timeout=120.0)"),
        requests.exceptions.ChunkedEncodingError("Connection broken: ConnectionResetError(104, ...)"),
        # google-auth wraps a read timeout fetching our own service-account token the same way,
        # as a `TransportError` rather than a raw `requests` exception.
        google_auth_exceptions.TransportError(
            "HTTPSConnectionPool(host='oauth2.googleapis.com', port=443): Read timed out. (read timeout=30.0)"
        ),
    ],
)
def test_retry_on_transient_api_error_bubbles_network_error_after_max_retries(error):
    """A persistent network error exhausts the inline budget and re-raises so it stays retryable
    at the activity level (Temporal), rather than being swallowed."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        fn = mock.MagicMock(side_effect=error)

        with pytest.raises(type(error)):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 10


def test_retry_on_transient_api_error_does_not_retry_persistent_refresh_error():
    """A genuine credential problem (e.g. a rotated/invalid service-account key) surfaces as a
    `RefreshError` with the OAuth JSON error body, not Google's frontend-outage HTML page. It must
    fail immediately rather than spending the whole retry budget on something that can't recover."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        error = google_auth_exceptions.RefreshError("invalid_grant: Invalid JWT Signature.", retryable=False)
        fn = mock.MagicMock(side_effect=error)

        with pytest.raises(google_auth_exceptions.RefreshError):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 1


def _chained(outer: BaseException, *causes: BaseException) -> BaseException:
    """Chain `causes` under `outer` the way google-auth's `raise ... from` does."""
    current = outer
    for cause in causes:
        current.__cause__ = cause
        current = cause
    return outer


_TOKEN_READ_TIMEOUT = "HTTPSConnectionPool(host='oauth2.googleapis.com', port=443): Read timed out. (read timeout=120)"


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            google_auth_exceptions.RefreshError("<title>Error 502 (Server Error)!!1</title>"),
            id="refresh_error_frontend_502_page",
        ),
        pytest.param(
            _chained(
                google_auth_exceptions.TransportError(_TOKEN_READ_TIMEOUT),
                requests.exceptions.ReadTimeout(_TOKEN_READ_TIMEOUT),
            ),
            id="transport_error_from_read_timeout",
        ),
        pytest.param(
            _chained(
                google_auth_exceptions.TransportError("Connection aborted."),
                requests.exceptions.ConnectionError("Connection aborted."),
            ),
            id="transport_error_from_connection_error",
        ),
        pytest.param(
            _chained(
                google_auth_exceptions.TransportError("Connect timed out."),
                requests.exceptions.ConnectTimeout("Connect timed out."),
            ),
            id="transport_error_from_connect_timeout",
        ),
        pytest.param(
            _chained(
                google_auth_exceptions.TransportError("Connection broken."),
                requests.exceptions.ChunkedEncodingError("Connection broken."),
            ),
            id="transport_error_from_chunked_encoding_error",
        ),
        pytest.param(
            _chained(
                google_auth_exceptions.RefreshError(_TOKEN_READ_TIMEOUT),
                google_auth_exceptions.TransportError(_TOKEN_READ_TIMEOUT),
                requests.exceptions.ReadTimeout(_TOKEN_READ_TIMEOUT),
            ),
            id="refresh_error_from_transport_error_from_read_timeout",
        ),
    ],
)
def test_retry_on_transient_api_error_retries_transient_token_refresh_error(error):
    """A token refresh that fails on Google's frontend outage page or on a network blip (a timeout
    or dropped connection while google-auth talks to the token endpoint) is transient. It must be
    retried inline and re-raised only once the budget is spent, so Temporal retries the activity."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        fn = mock.MagicMock(side_effect=error)

        with pytest.raises(type(error)):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 10


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            google_auth_exceptions.RefreshError("invalid_grant: Invalid JWT Signature.", retryable=False),
            id="refresh_error_invalid_grant",
        ),
        pytest.param(
            _chained(
                google_auth_exceptions.RefreshError("invalid_grant: Invalid JWT Signature."),
                ValueError("bad key"),
            ),
            id="refresh_error_from_non_network_cause",
        ),
        pytest.param(
            _chained(
                google_auth_exceptions.RefreshError("invalid_grant: account not found"),
                requests.exceptions.InvalidURL("bad token uri"),
            ),
            id="refresh_error_from_non_transient_requests_error",
        ),
    ],
)
def test_retry_on_transient_api_error_does_not_retry_non_transient_token_refresh_error(error):
    """A `RefreshError` that is neither a Google frontend outage nor wrapping a network blip (e.g. a
    rotated or invalid service-account key) can't recover, so it must fail on the first attempt."""
    with mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"):
        fn = mock.MagicMock(side_effect=error)

        with pytest.raises(type(error)):
            _retry_on_transient_api_error(fn)

        assert fn.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(google_auth_exceptions.TransportError(_TOKEN_READ_TIMEOUT), id="token_refresh_read_timeout"),
        pytest.param(requests.exceptions.ReadTimeout(_TOKEN_READ_TIMEOUT), id="bare_read_timeout"),
        pytest.param(
            google_auth_exceptions.RefreshError("<title>Error 503 (Server Error)!!1</title>"),
            id="refresh_error_frontend_503_page",
        ),
    ],
)
def test_exhausted_transient_token_refresh_error_matches_a_retryable_key(error):
    """Once the inline retries are spent, the re-raised error must match `get_retryable_errors()`
    so discovery and syncs raise it as non-reportable instead of minting an error tracking issue."""
    retryable_errors = GoogleSheetsSource().get_retryable_errors()

    assert any(key in str(error) for key in retryable_errors)


def test_google_sheets_source_retries_transient_error_on_data_reads():
    """A transient 5xx on the cell-reading calls (`get_all_values`/`get`) must be retried,
    not surfaced on the first occurrence. These reads issue their own Sheets API requests
    separate from worksheet acquisition, so they need the same backoff — otherwise a
    "[503]: The service is currently unavailable." blip fails the sync."""
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

    mock_worksheet = mock.MagicMock()
    # First header read hits a transient 503, then succeeds on retry.
    mock_worksheet.get_all_values.side_effect = [_api_error(503), [["id"]]]
    # The data read also hits a transient 503 once before returning the grid.
    mock_worksheet.get.side_effect = [_api_error(503), [["id"], ["1"]]]

    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.get_schemas",
            return_value=[("sheet1", 123)],
        ),
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets._get_worksheet",
            return_value=mock_worksheet,
        ),
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time"),
    ):
        response = google_sheets_source(
            config, "sheet1", db_incremental_field_last_value=None, api_version=GOOGLE_SHEETS_API_VERSION_V4
        )
        list(cast(Iterable[Any], response.items()))

    assert mock_worksheet.get_all_values.call_count == 2
    assert mock_worksheet.get.call_count == 2


def _read_sheet(
    header_row: list[str],
    data_rows: list[list[str]],
    locale: str = "en_US",
    first_column_formats: list[tuple[str, float | None]] | None = None,
    time_zone: str = "Etc/UTC",
    date_read_error: gspread.exceptions.APIError | None = None,
    moved_date_reads: int = 0,
) -> list[Any]:
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

    # Shaped like a `spreadsheets.get` response: the first row is the header, which has no format.
    def date_read(texts: list[str]) -> dict[str, Any]:
        row_data: list[dict[str, Any]] = [{"values": [{"formattedValue": header_row[0]}]}]
        for (number_format_type, serial), text in zip(first_column_formats or [], texts):
            cell: dict[str, Any] = {"effectiveFormat": {"numberFormat": {"type": number_format_type}}}
            if text:
                cell["formattedValue"] = text
            if serial is not None:
                cell["effectiveValue"] = {"numberValue": serial}
            row_data.append({"values": [cell]})
        return {"sheets": [{"data": [{"rowData": row_data}]}]}

    texts = [row[0] for row in data_rows]
    # The first `moved_date_reads` date reads see a row inserted above the data.
    date_reads = [date_read(["inserted", *texts[:-1]])] * moved_date_reads

    mock_worksheet = mock.MagicMock()
    mock_worksheet.spreadsheet.locale = locale
    mock_worksheet.spreadsheet.timezone = time_zone
    mock_worksheet.spreadsheet.fetch_sheet_metadata.side_effect = date_read_error or (
        lambda params: date_reads.pop(0) if date_reads else date_read(texts)
    )
    mock_worksheet.get_all_values.return_value = [header_row]
    mock_worksheet.get.return_value = [header_row, *data_rows]

    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.get_schemas",
            return_value=[("sheet1", 123)],
        ),
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets._get_worksheet",
            return_value=mock_worksheet,
        ),
    ):
        response = google_sheets_source(
            config, "sheet1", db_incremental_field_last_value=None, api_version=GOOGLE_SHEETS_API_VERSION_V4
        )
        return list(cast(Iterable[Any], response.items()))


def test_google_sheets_source_keeps_cell_text_in_a_column_mixing_numbers_and_text():
    tables = _read_sheet(
        ["id", "code"],
        [["1", "spring sale"], ["2", "1,200"], ["3", ""], ["4", "42"]],
    )

    assert tables[0].to_pylist() == [
        {"id": 1, "code": "spring sale"},
        {"id": 2, "code": "1,200"},
        {"id": 3, "code": None},
        {"id": 4, "code": "42"},
    ]


_DOT_GROUPED_DECIMAL_COMMA_LOCALES = ["de_DE", "es_ES", "it_IT", "nl_NL", "pt_BR", "tr_TR", "id_ID"]
_SPACE_GROUPED_DECIMAL_COMMA_LOCALES = ["fr_FR", "pl_PL", "ru_RU", "cs_CZ", "sv_SE", "pt_PT", "uk_UA", "nb_NO"]
_SPACES = {"space": " ", "no_break_space": " ", "narrow_no_break_space": " "}
_ONE_LOCALE_PER_PATH = ["de_DE", "fr_FR", "en_US"]


@pytest.mark.parametrize(
    "locale,cells,expected",
    [
        *(
            pytest.param(
                locale,
                ["0,5", "1.200", "1.234,5", "-1.234,5", "1.234.567,89", ""],
                [0.5, 1200, 1234.5, -1234.5, 1234567.89, None],
                id=f"decimal_comma_dot_grouped_{locale}",
            )
            for locale in _DOT_GROUPED_DECIMAL_COMMA_LOCALES
        ),
        *(
            pytest.param(
                locale,
                ["0,5", f"1{space}234,5", f"-12{space}345", f"1{space}234{space}567,89"],
                [0.5, 1234.5, -12345, 1234567.89],
                id=f"decimal_comma_space_grouped_{locale}_{space_name}",
            )
            for locale in _SPACE_GROUPED_DECIMAL_COMMA_LOCALES
            for space_name, space in _SPACES.items()
        ),
        pytest.param("de_DE", ["1.5", "2,5"], ["1.5", "2,5"], id="ambiguous_text_keeps_the_column_as_text"),
        pytest.param("fr_FR", ["12 34", "0,5"], ["12 34", "0,5"], id="misplaced_group_space_keeps_the_column_as_text"),
        pytest.param("de_DE", ["15.01.2024"], ["15.01.2024"], id="date_like_text_stays_text"),
        pytest.param("de_DE", ["50 %", "1.234,50 €"], ["50 %", "1.234,50 €"], id="percent_and_currency_stay_text"),
        pytest.param(
            "fr_FR", ["50 %", "1 234,50 €"], ["50 %", "1 234,50 €"], id="space_grouped_percent_and_currency_stay_text"
        ),
        pytest.param(
            "de_DE",
            ["1.5E+30", "1.000000000E+999999999", "1.234.567.890.123.456.789.012.345.678"],
            ["1.5E+30", "1.000000000E+999999999", "1.234.567.890.123.456.789.012.345.678"],
            id="grouped_text_beyond_decimal_precision_stays_text",
        ),
        pytest.param("fr_FR", ["1 5E+30"], ["1 5E+30"], id="space_grouped_text_beyond_decimal_precision_stays_text"),
        *(
            pytest.param(locale, ["1_000", "12_34"], ["1_000", "12_34"], id=f"underscores_stay_text_{locale}")
            for locale in _ONE_LOCALE_PER_PATH
        ),
        *(
            pytest.param(locale, ["sNaN"], ["sNaN"], id=f"signaling_nan_stays_text_{locale}")
            for locale in _ONE_LOCALE_PER_PATH
        ),
        # The pipeline stores a float that is not finite as null.
        *(
            pytest.param(
                locale,
                ["inf", "-inf", "Infinity", "NaN"],
                [None, None, None, None],
                id=f"non_finite_text_imports_as_null_{locale}",
            )
            for locale in _ONE_LOCALE_PER_PATH
        ),
        *(
            pytest.param(locale, ["1E+20", "1e400"], [1e20, None], id=f"exponent_parses_as_float_{locale}")
            for locale in _ONE_LOCALE_PER_PATH
        ),
        pytest.param("de_DE", ["2,5E-3"], [0.0025], id="exponent_with_decimal_comma"),
        pytest.param("en_US", ["1,200", "1.5"], [1200, 1.5], id="decimal_point_drops_group_commas"),
        pytest.param("xx_UNKNOWN", ["1,200"], [1200], id="unknown_locale_parses_as_decimal_point"),
    ],
)
def test_google_sheets_source_parses_cell_text_in_the_spreadsheet_locale(locale, cells, expected):
    tables = _read_sheet(["value"], [[cell] for cell in cells], locale=locale)

    assert tables[0].column("value").to_pylist() == expected


_SERIAL_2026_10_13 = 46308
_SERIAL_2026_03_01 = 46082


@pytest.mark.parametrize(
    "cells,formats,time_zone,expected",
    [
        pytest.param(
            ["13-10", ""],
            [("DATE", _SERIAL_2026_10_13), ("DATE", None)],
            "Europe/Berlin",
            [datetime.date(2026, 10, 13), None],
            id="date_keeps_the_year_its_format_hides",
        ),
        pytest.param(
            ["01.03. 13:30"],
            [("DATE_TIME", _SERIAL_2026_03_01 + 13.5 / 24)],
            "Etc/UTC",
            [datetime.datetime(2026, 3, 1, 13, 30, tzinfo=datetime.UTC)],
            id="date_time",
        ),
        pytest.param(
            ["01.03. 13:30"],
            [("DATE_TIME", _SERIAL_2026_03_01 + 13.5 / 24)],
            "Europe/Berlin",
            [datetime.datetime(2026, 3, 1, 12, 30, tzinfo=datetime.UTC)],
            id="date_time_in_the_spreadsheet_time_zone",
        ),
        pytest.param(
            ["01.03. 13:30"],
            [("DATE_TIME", _SERIAL_2026_03_01 + 13.5 / 24)],
            "GMT-07:00",
            [datetime.datetime(2026, 3, 1, 20, 30, tzinfo=datetime.UTC)],
            id="date_time_in_a_gmt_offset_time_zone",
        ),
        pytest.param(
            ["01.03. 13:30"],
            [("DATE_TIME", _SERIAL_2026_03_01 + 13.5 / 24)],
            "GMT+25:00",
            [datetime.datetime(2026, 3, 1, 13, 30, tzinfo=datetime.UTC)],
            id="date_time_in_an_out_of_range_gmt_offset_reads_as_utc",
        ),
        pytest.param(
            ["13-10", "TBD"],
            [("DATE", _SERIAL_2026_10_13), ("DATE", None)],
            "Etc/UTC",
            ["13-10", "TBD"],
            id="date_column_with_text_keeps_display_text",
        ),
        pytest.param(
            ["13-10", "13-10 08:00"],
            [("DATE", _SERIAL_2026_10_13), ("DATE_TIME", _SERIAL_2026_10_13 + 1 / 3)],
            "Europe/Berlin",
            [
                datetime.datetime(2026, 10, 12, 22, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 10, 13, 6, 0, tzinfo=datetime.UTC),
            ],
            id="date_in_a_date_time_column_reads_as_midnight",
        ),
        pytest.param(
            ["50%", "12:30"],
            [("PERCENT", 0.5), ("TIME", 0.5208)],
            "Etc/UTC",
            ["50%", "12:30"],
            id="other_formats_stay_text",
        ),
    ],
)
def test_google_sheets_source_reads_date_cells_as_the_date_they_hold(cells, formats, time_zone, expected):
    tables = _read_sheet(
        ["value"], [[cell] for cell in cells], locale="de_DE", first_column_formats=formats, time_zone=time_zone
    )

    assert tables[0].column("value").to_pylist() == expected


@pytest.mark.parametrize(
    "read_sheet_kwargs,max_grid_cells",
    [
        pytest.param(
            {"date_read_error": _api_error(400, "Request payload size exceeds the limit", "INVALID_ARGUMENT")},
            200_000,
            id="date_read_fails",
        ),
        pytest.param({}, 2, id="grid_too_large_for_the_date_read"),
    ],
)
def test_google_sheets_source_keeps_display_text_when_the_date_read_is_unusable(read_sheet_kwargs, max_grid_cells):
    with mock.patch(
        "products.warehouse_sources.sources.google_sheets.google_sheets._DATE_CELLS_MAX_GRID_CELLS", max_grid_cells
    ):
        tables = _read_sheet(
            ["value"],
            [["13-10"], ["14-10"]],
            first_column_formats=[("DATE", _SERIAL_2026_10_13), ("DATE", _SERIAL_2026_10_13 + 1)],
            **read_sheet_kwargs,
        )

    assert tables[0].column("value").to_pylist() == ["13-10", "14-10"]


def test_google_sheets_source_reads_the_worksheet_again_when_rows_move_during_the_read():
    tables = _read_sheet(
        ["value"],
        [["13-10"], ["14-10"]],
        first_column_formats=[("DATE", _SERIAL_2026_10_13), ("DATE", _SERIAL_2026_10_13 + 1)],
        moved_date_reads=1,
    )

    assert tables[0].column("value").to_pylist() == [datetime.date(2026, 10, 13), datetime.date(2026, 10, 14)]


@pytest.mark.parametrize(
    "read_sheet_kwargs,expected_error",
    [
        pytest.param({"date_read_error": _api_error(503)}, gspread.exceptions.APIError, id="transient_api_errors"),
        pytest.param({"moved_date_reads": 3}, GoogleSheetsRowsMovedError, id="rows_keep_moving"),
    ],
)
def test_google_sheets_source_fails_the_sync_when_the_date_read_stays_unreliable(read_sheet_kwargs, expected_error):
    with pytest.raises(expected_error) as exc_info:
        _read_sheet(
            ["value"],
            [["13-10"], ["14-10"]],
            first_column_formats=[("DATE", _SERIAL_2026_10_13), ("DATE", _SERIAL_2026_10_13 + 1)],
            **read_sheet_kwargs,
        )

    retryable_errors = GoogleSheetsSource().get_retryable_errors()
    assert any(key in str(exc_info.value) for key in retryable_errors)


@pytest.mark.parametrize(
    "header_row,expected_columns",
    [
        pytest.param(["id", "", "name"], ["id", "column_2", "name"], id="blank_header_between_named"),
        pytest.param(["id", "name", "   "], ["id", "name", "column_3"], id="whitespace_only_header"),
        # Google pads every row out to the width of the widest one, so a stray value to the right of
        # the header row can invent several unnamed columns at once.
        pytest.param(["id", "", ""], ["id", "column_2", "column_3"], id="several_blank_headers"),
        # A generated name must not steal a name a real header already uses.
        pytest.param(["", "column_1"], ["_column_1", "column_1"], id="generated_name_avoids_real_header"),
    ],
)
def test_google_sheets_source_names_columns_with_blank_headers(header_row, expected_columns):
    """A header cell with nothing in it used to produce a column named "", which the naming
    convention rejected with an empty error message — the sync failed permanently and the user was
    told only "Application error". Every column must come out with a usable name instead."""
    tables = _read_sheet(header_row, [["1"] * len(header_row)])

    # Sorted because the pipeline decides the column order in the arrow table, not the source.
    assert sorted(tables[0].column_names) == sorted(expected_columns)
    assert tables[0].num_rows == 1


def test_google_sheets_source_rejects_duplicate_named_headers():
    """Two columns under the same name would silently collapse into one, so the sync must fail with
    a message the framework knows is permanent. This check used to be gspread's, and is now ours."""
    with pytest.raises(Exception) as exc_info:
        _read_sheet(["id", "name", "name"], [["1", "a", "b"]])

    non_retryable_errors = GoogleSheetsSource().get_non_retryable_errors()
    assert any(key in str(exc_info.value) for key in non_retryable_errors)


@pytest.mark.parametrize("status_code", [409, 429, 500, 502, 503, 504])
def test_error_string_matches_a_retryable_key(status_code):
    """`_retry_on_transient_api_error` already retries these status codes in-process before
    re-raising; the framework then logs at `warning` instead of `exception` only if the re-raised
    error matches one of `get_retryable_errors()`'s keys. If a code drops out of this set, the
    transient error starts polluting error tracking again even though Temporal still retries it."""
    error = _api_error(status_code, "The service is currently unavailable.")
    retryable_errors = GoogleSheetsSource().get_retryable_errors()

    assert any(key in str(error) for key in retryable_errors)


@pytest.mark.parametrize(
    "call_site",
    [
        pytest.param(
            lambda: get_schemas(
                GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
            ),
            id="get_schemas",
        ),
        # Use a unique url/id to avoid the module-level TTLCache returning a prior result
        pytest.param(lambda: _get_worksheet("not-found-url", 998), id="_get_worksheet"),
    ],
)
def test_reraises_spreadsheet_not_found_with_non_retryable_message(call_site):
    """gspread converts the Sheets API 404 (deleted/moved/unshared sheet) into
    `SpreadsheetNotFound`, whose `str()` is only `<Response [404]>` — so the non-retryable matcher
    (substring over `str(e)`) never fires and a permanent failure is retried forever. We must
    re-raise it with a stable message that matches one of the source's non-retryable keys."""
    with mock.patch(
        "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client"
    ) as mock_google_sheets_client:
        instance = mock_google_sheets_client.return_value
        instance.open_by_url.side_effect = gspread.exceptions.SpreadsheetNotFound(mock.MagicMock())

        with pytest.raises(gspread.exceptions.SpreadsheetNotFound) as exc_info:
            call_site()

    error_msg = str(exc_info.value)
    non_retryable_errors = GoogleSheetsSource().get_non_retryable_errors()
    assert any(key in error_msg for key in non_retryable_errors), (
        f"Re-raised SpreadsheetNotFound {error_msg!r} did not match any non-retryable pattern"
    )


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(["Task ID", "task_id"], id="case_and_punctuation"),
        pytest.param(["task_id", "task-id"], id="punctuation_only"),
        pytest.param(["Name", "name"], id="case_only"),
        pytest.param(["id", "customer name", "Customer Name"], id="collision_among_distinct"),
        # Normalization drops everything outside a-z and 0-9, so headers written entirely in another
        # script all reduce to the same name however different they look.
        pytest.param(["Дата", "Клиент"], id="distinct_non_latin_headers"),
    ],
)
def test_assert_unique_normalized_column_names_raises_on_normalized_collision(headers):
    """Headers that differ only by case/punctuation collapse to one column name and would otherwise
    fail with an opaque error deep in table creation. The raised message must also match one of the
    source's non-retryable keys, or the deterministic failure gets retried forever."""
    with pytest.raises(Exception) as exc_info:
        _assert_unique_normalized_column_names(headers)

    non_retryable_errors = GoogleSheetsSource().get_non_retryable_errors()
    assert any(key in str(exc_info.value) for key in non_retryable_errors)


def _sheets_client_listing(*worksheets: mock.MagicMock) -> mock.MagicMock:
    client = mock.MagicMock()
    client.open_by_url.return_value.worksheets.return_value = list(worksheets)
    return client


def _worksheet_handle(title: str, worksheet_id: int) -> mock.MagicMock:
    handle = mock.MagicMock()
    handle.title = title
    handle.id = worksheet_id
    return handle


@pytest.mark.parametrize(
    "locale, ids, last_id, expected",
    [
        pytest.param("en_US", ["2", "3", "4"], 2, [3, 4], id="formatted-row-formula"),
        pytest.param("fr_FR", ["1\u202f001", "1\u202f002", "1\u202f003"], 1001, [1002, 1003], id="grouped-ids"),
        pytest.param("de_DE", ["1,5", "2,5", "3,5"], 1.5, [2.5, 3.5], id="decimal-comma"),
        pytest.param(
            "en_US",
            ["9007199254740992", "9007199254740993", "9007199254740994"],
            9007199254740992,
            [9007199254740993, 9007199254740994],
            id="exact-large-integer",
        ),
    ],
)
def test_formatted_numeric_ids_are_discovered_and_read_incrementally(locale, ids, last_id, expected):
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
    worksheet = _worksheet_handle("sheet1", 123)
    client = _sheets_client_listing(worksheet)
    spreadsheet = client.open_by_url.return_value
    spreadsheet.locale = locale
    worksheet.spreadsheet = spreadsheet
    spreadsheet.timezone = "Etc/UTC"
    spreadsheet.fetch_sheet_metadata.return_value = {"sheets": []}
    headers = ["label", "id"]
    grid = [headers, *[["entry", value] for value in ids]]
    # FORMATTED_VALUE is the default for values:batchGet, including formula results such as =ROW().
    spreadsheet.values_batch_get.return_value = {"valueRanges": [{"values": grid[:2]}]}
    worksheet.get_all_values.return_value = [headers]
    worksheet.get.return_value = grid

    module = "products.warehouse_sources.sources.google_sheets.google_sheets"
    with (
        mock.patch(f"{module}.google_sheets_client", return_value=client),
        mock.patch(f"{module}._get_worksheet", return_value=worksheet),
    ):
        schemas = discover_worksheet_schemas(config)
        response = google_sheets_source(
            config,
            schemas[0].worksheet.name,
            db_incremental_field_last_value=last_id,
            api_version=GOOGLE_SHEETS_API_VERSION_V4,
            should_use_incremental_field=True,
            worksheet_id=schemas[0].worksheet.worksheet_id,
        )
        tables = list(cast(Iterable[Any], response.items()))

    assert len(schemas[0].incremental_fields) == 1
    assert schemas[0].incremental_fields[0]["field"] == "id"
    assert response.primary_keys == ["id"]
    assert tables[0].column("id").to_pylist() == expected


@pytest.mark.parametrize(
    "rows",
    [
        [["id"], [""]],
        [["id"], ["not numeric"]],
        [["id"], ["=ROW()"]],
        [["id"], ["NaN"]],
        [["id"], ["Infinity"]],
        [["id"], [True]],
        [["label", "id"], ["only label"]],
        [["id", "id"], [2, 3]],
        [["ID"], ["2"]],
    ],
)
def test_discovery_does_not_offer_an_invalid_numeric_id(rows):
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
    worksheet = _worksheet_handle("sheet1", 123)
    client = _sheets_client_listing(worksheet)
    spreadsheet = client.open_by_url.return_value
    spreadsheet.locale = "en_US"
    spreadsheet.values_batch_get.return_value = {"valueRanges": [{"values": rows}]}

    with mock.patch(
        "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client", return_value=client
    ):
        schemas = discover_worksheet_schemas(config)

    assert schemas[0].incremental_fields == []


def test_discover_worksheet_schemas_skips_unparseable_range():
    """Google rejects the unbounded "1:2" row range with a 400 'Unable to parse range' for some
    worksheets (e.g. empty sheets). That deterministic error must not break schema discovery — the
    worksheet should just report no incremental fields so the rest of the spreadsheet still syncs."""
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

    handle = _worksheet_handle("csm_followups", 123)
    unparseable = _api_error(400, "Unable to parse range: 'csm_followups'!1:2", "INVALID_ARGUMENT")
    handle.get_all_values.side_effect = unparseable
    readable = _worksheet_handle("budget", 124)
    readable.get_all_values.return_value = [["id"], ["1"]]
    client = _sheets_client_listing(handle, readable)
    client.open_by_url.return_value.locale = "en_US"
    client.open_by_url.return_value.values_batch_get.side_effect = unparseable

    with mock.patch(
        "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client",
        return_value=client,
    ):
        schemas = discover_worksheet_schemas(config)

    assert [len(schema.incremental_fields) for schema in schemas] == [0, 1]


def test_google_sheets_source_skips_unparseable_header_range():
    """Google rejects the unbounded "1:1" header-row range with the same deterministic 400 'Unable
    to parse range' handled in `get_schema_incremental_fields` above (e.g. an empty sheet, or a
    sheet resized to have no columns). The sync must treat this as a worksheet with no header row
    instead of failing outright."""
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

    mock_worksheet = mock.MagicMock()
    mock_worksheet.get_all_values.side_effect = _api_error(
        400, "Unable to parse range: 'empty_sheet'!1:1", "INVALID_ARGUMENT"
    )
    mock_worksheet.get.return_value = [[]]

    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.get_schemas",
            return_value=[("empty_sheet", 123)],
        ),
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets._get_worksheet",
            return_value=mock_worksheet,
        ),
    ):
        response = google_sheets_source(
            config, "empty_sheet", db_incremental_field_last_value=None, api_version=GOOGLE_SHEETS_API_VERSION_V4
        )
        tables = list(cast(Iterable[Any], response.items()))

    assert response.primary_keys is None
    assert tables[0].num_rows == 0


def test_google_sheets_source_skips_unparseable_invalid_range_on_data_read():
    """The full-grid read in `get_rows` has no explicit A1 range (it asks for the whole sheet by
    name), so the same deterministic 400 handled above for the header/incremental-field reads
    surfaces as 'Invalid range: <title>' instead of 'Unable to parse range'. This call had no
    handling for it at all, so a zero-dimension worksheet crashed the sync outright instead of
    syncing as an empty table."""
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

    mock_worksheet = mock.MagicMock()
    mock_worksheet.get_all_values.return_value = [[]]
    mock_worksheet.get.side_effect = _api_error(400, "Invalid range: 'empty_sheet'", "INVALID_ARGUMENT")

    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.get_schemas",
            return_value=[("empty_sheet", 123)],
        ),
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets._get_worksheet",
            return_value=mock_worksheet,
        ),
    ):
        response = google_sheets_source(
            config, "empty_sheet", db_incremental_field_last_value=None, api_version=GOOGLE_SHEETS_API_VERSION_V4
        )
        tables = list(cast(Iterable[Any], response.items()))

    assert tables[0].num_rows == 0


def test_discover_worksheet_schemas_reraises_other_api_errors_after_a_short_retry_budget():
    """Only the deterministic 'Unable to parse range' 400 is swallowed. Transient 5xx errors are
    retried and must still propagate rather than schema discovery silently reporting no incremental
    fields. Discovery runs inside a web request, so it uses a short retry budget, not the sync one."""
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

    handle = _worksheet_handle("sheet1", 123)
    client = _sheets_client_listing(handle)
    batch_get = client.open_by_url.return_value.values_batch_get
    batch_get.side_effect = _api_error(500, "Internal error encountered.", "INTERNAL")

    with (
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.time") as mock_time,
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client",
            return_value=client,
        ),
        pytest.raises(gspread.exceptions.APIError),
    ):
        discover_worksheet_schemas(config)

    assert batch_get.call_count == 3
    assert sum(call.args[0] for call in mock_time.sleep.call_args_list) < 10


def test_google_sheets_client_sets_request_timeout():
    """Every gspread client must be built with a bounded (connect, read) timeout. gspread defaults
    to no timeout, so a stalled Sheets API read blocks the threaded sync activity until Temporal's
    start_to_close_timeout cancels the thread mid-read — which surfaces as a noisy CancelledError
    rather than a fast, retryable timeout."""
    with (
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.service_account"),
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.AuthorizedSession"),
        mock.patch("products.warehouse_sources.sources.google_sheets.google_sheets.make_tracked_adapter"),
    ):
        client = google_sheets_client()

    assert client.http_client.timeout == _REQUEST_TIMEOUT_SECONDS
    assert client.http_client.timeout is not None


@pytest.mark.parametrize(
    "api_message,expected_fragment",
    [
        # The reported case: an uploaded .xlsx the Sheets API refuses to open.
        (
            "This operation is not supported for this document. The document must not be an Office file.",
            "Save as Google Sheets",
        ),
        # Any other 400 from the Sheets API falls back to a clean, actionable message.
        ("Some other bad request", "shared with our service account"),
    ],
)
def test_validate_credentials_maps_api_error_to_friendly_message(api_message, expected_fragment):
    with mock.patch("products.warehouse_sources.sources.google_sheets.source.google_sheets_client") as mock_client:
        mock_client.return_value.open_by_url.side_effect = _api_error(
            400, message=api_message, status="INVALID_ARGUMENT"
        )
        config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
        is_valid, error_message = GoogleSheetsSource().validate_credentials(config, team_id=1)

    assert is_valid is False
    assert expected_fragment in (error_message or "")
    # The raw gspread "APIError: [400]: ..." dump must not reach the user.
    assert "APIError" not in (error_message or "")


def test_validate_credentials_rejects_non_sheets_url_with_actionable_message():
    with mock.patch("products.warehouse_sources.sources.google_sheets.source.google_sheets_client") as mock_client:
        # gspread raises this (with an empty str()) when the value has no spreadsheet key.
        mock_client.return_value.open_by_url.side_effect = gspread.exceptions.NoValidUrlKeyFound()
        config = GoogleSheetsSourceConfig(spreadsheet_url="https://example.com/not-a-sheet")
        is_valid, error_message = GoogleSheetsSource().validate_credentials(config, team_id=1)

    assert is_valid is False
    # The empty str() would otherwise surface as a bare "Invalid credentials"; point at the URL.
    assert "Google Sheets URL" in (error_message or "")


@pytest.mark.parametrize(
    "open_error",
    [
        PermissionError(),
        # An unshared sheet 404s just like a deleted one, so this branch must offer sharing too.
        gspread.exceptions.SpreadsheetNotFound(mock.MagicMock()),
    ],
)
def test_validate_credentials_unshared_sheet_names_service_account(settings, open_error):
    settings.GOOGLE_SHEETS_SERVICE_ACCOUNT_CLIENT_EMAIL = "svc@posthog.iam.gserviceaccount.com"
    with mock.patch("products.warehouse_sources.sources.google_sheets.source.google_sheets_client") as mock_client:
        mock_client.return_value.open_by_url.side_effect = open_error
        config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
        is_valid, error_message = GoogleSheetsSource().validate_credentials(config, team_id=1)

    assert is_valid is False
    # The user needs the exact address to share the sheet with — not just a docs link.
    assert "svc@posthog.iam.gserviceaccount.com" in (error_message or "")


@pytest.mark.parametrize(
    "auth_error,expect_retry_hint",
    [
        # Transient Google-side blip (token endpoint 5xx) — google-auth flags it retryable.
        (google_auth_exceptions.RefreshError("A server error occurred.", retryable=True), True),
        (google_auth_exceptions.TransportError("connection reset", retryable=True), True),
        # Persistent problem with our own service-account key (e.g. invalid_grant) — not retryable,
        # so the copy must not tell the user it's merely temporary.
        (google_auth_exceptions.RefreshError({"error": "invalid_grant"}, retryable=False), False),
    ],
)
def test_validate_credentials_maps_google_auth_error(auth_error, expect_retry_hint):
    with mock.patch("products.warehouse_sources.sources.google_sheets.source.google_sheets_client") as mock_client:
        mock_client.return_value.open_by_url.side_effect = auth_error
        config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
        is_valid, error_message = GoogleSheetsSource().validate_credentials(config, team_id=1)

    assert is_valid is False
    # The raw Google token-endpoint message ("A server error occurred.") must not reach the user.
    assert "A server error occurred." not in (error_message or "")
    if expect_retry_hint:
        assert "try again in a moment" in (error_message or "").lower()
    else:
        assert "try again in a moment" not in (error_message or "").lower()


@pytest.fixture
def malformed_service_account_key():
    module = "products.warehouse_sources.sources.google_sheets.google_sheets"
    with (
        mock.patch(f"{module}.credentials_service.get_secrets", side_effect=lambda keys: dict.fromkeys(keys, "x")),
        mock.patch(
            f"{module}.service_account.Credentials.from_service_account_info",
            side_effect=ValueError("No key could be detected."),
        ),
    ):
        yield


@pytest.mark.usefixtures("malformed_service_account_key")
def test_google_sheets_client_raises_non_reportable_error_for_malformed_service_account_key():
    with pytest.raises(GoogleSheetsServiceAccountKeyInvalidError) as exc_info:
        google_sheets_client()

    assert isinstance(exc_info.value, CredentialsServiceFailure)
    assert exc_info.value.reportable is False


@pytest.mark.usefixtures("malformed_service_account_key")
def test_validate_credentials_handles_malformed_service_account_key():
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
    is_valid, error_message = GoogleSheetsSource().validate_credentials(config, team_id=1)

    assert is_valid is False
    assert "isn't configured correctly on this PostHog instance" in (error_message or "")


@pytest.mark.parametrize(
    "pinned_version,expected_version",
    [
        # No pin resolves to the source default — v4, Google's current stable Sheets REST API.
        pytest.param(None, GOOGLE_SHEETS_API_VERSION_V4, id="unpinned_uses_default_v4"),
        # A legacy "v1" pin is honored verbatim so sources created before the v4 label are unaffected.
        pytest.param("v1", "v1", id="legacy_v1_pin_honored"),
        pytest.param(GOOGLE_SHEETS_API_VERSION_V4, GOOGLE_SHEETS_API_VERSION_V4, id="v4_pin_honored"),
    ],
)
def test_source_for_pipeline_threads_resolved_api_version_to_worksheet(pinned_version, expected_version):
    """The source resolves the instance's pin (falling back to the default) and threads the result
    down to `_get_worksheet`, where it keys the handle cache. Dropping the resolve or the threading
    would send the wrong version — or none — to the request layer, breaking the seam every future
    Sheets version relies on. Behaviour is unchanged today because gspread pins the v4 base URL."""
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")

    worksheet = mock.MagicMock()
    worksheet.get_all_values.return_value = [["id"]]
    worksheet.get.return_value = [["id"], ["1"]]

    inputs = mock.MagicMock()
    inputs.schema_name = "sheet1"
    inputs.should_use_incremental_field = False
    inputs.api_version = pinned_version

    with (
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets.get_schemas",
            return_value=[("sheet1", 123)],
        ),
        mock.patch(
            "products.warehouse_sources.sources.google_sheets.google_sheets._get_worksheet",
            return_value=worksheet,
        ) as mock_get_worksheet,
    ):
        response = GoogleSheetsSource().source_for_pipeline(config, inputs)
        list(cast(Iterable[Any], response.items()))

    assert mock_get_worksheet.called
    assert all(call.args[2] == expected_version for call in mock_get_worksheet.call_args_list)


@pytest.mark.parametrize(
    "stored_worksheet_id, worksheet_exists, expected_worksheet_id",
    [
        # The worksheet was renamed, so its stored name matches no title, but the stored id finds it.
        (7, True, 7),
        # The stored worksheet is gone, so a worksheet with the stored name is read instead.
        (7, False, 123),
        # A schema stored before ids were has only its name.
        (None, True, 123),
    ],
    ids=["renamed_worksheet_found_by_id", "missing_id_falls_back_to_name", "no_stored_id_uses_name"],
)
def test_google_sheets_source_resolves_the_stored_worksheet_id_before_the_name(
    stored_worksheet_id, worksheet_exists, expected_worksheet_id
):
    config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
    mock_worksheet = mock.MagicMock()
    mock_worksheet.get_all_values.return_value = [["id"]]
    mock_worksheet.get.return_value = [["id"], ["1"]]

    def get_worksheet(_url, worksheet_id, _api_version):
        if worksheet_id == 7 and not worksheet_exists:
            raise gspread.exceptions.WorksheetNotFound("id 7 not found")
        return mock_worksheet

    module = "products.warehouse_sources.sources.google_sheets.google_sheets"
    with (
        mock.patch(f"{module}.get_schemas", return_value=[("budget", 123)]),
        mock.patch(f"{module}._get_worksheet", side_effect=get_worksheet) as mock_get_worksheet,
    ):
        response = google_sheets_source(
            config,
            "budget",
            db_incremental_field_last_value=None,
            api_version=GOOGLE_SHEETS_API_VERSION_V4,
            worksheet_id=stored_worksheet_id,
        )
        list(cast(Iterable[Any], response.items()))

    assert mock_get_worksheet.call_args.args[1] == expected_worksheet_id


def test_discovery_splits_header_reads_to_keep_each_request_url_bounded():
    handles = [_worksheet_handle(f"{index:03d} " + "quarterly revenue by region " * 3, index) for index in range(300)]
    client = _sheets_client_listing(*handles)
    batch_get = client.open_by_url.return_value.values_batch_get
    batch_get.side_effect = lambda ranges: {"valueRanges": [{"values": [["text"]]} for _ in ranges]}

    with mock.patch(
        "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client",
        return_value=client,
    ):
        config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
        schemas = discover_worksheet_schemas(config)

    batches = [call.args[0] for call in batch_get.call_args_list]
    assert len(batches) > 1
    assert all(len(urlencode([("ranges", r) for r in batch])) <= 8000 for batch in batches)
    assert [schema.worksheet.worksheet_id for schema in schemas] == list(range(300))


def test_discovered_schemas_list_worksheets_once_and_carry_title_and_id():
    budget = _worksheet_handle("Budget 2025", 7)
    notes = _worksheet_handle("Notes", 8)
    client = _sheets_client_listing(budget, notes)
    batch_get = client.open_by_url.return_value.values_batch_get
    batch_get.return_value = {"valueRanges": [{"values": [["id"], [1]]}, {"values": [["text"], ["hello"]]}]}

    with mock.patch(
        "products.warehouse_sources.sources.google_sheets.google_sheets.google_sheets_client",
        return_value=client,
    ) as mock_client_factory:
        config = GoogleSheetsSourceConfig(spreadsheet_url="https://docs.google.com/spreadsheets/d/fake")
        schemas = GoogleSheetsSource().get_schemas(config, team_id=1)

    assert mock_client_factory.call_count == 1
    assert client.open_by_url.call_count == 1
    assert client.open_by_url.return_value.worksheets.call_count == 1
    assert batch_get.call_count == 1
    assert batch_get.call_args.args[0] == ["'Budget 2025'!1:2", "'Notes'!1:2"]
    assert budget.get_all_values.call_count == 0
    assert notes.get_all_values.call_count == 0
    assert [(s.name, s.label, s.schema_metadata, s.supports_incremental) for s in schemas] == [
        ("budget_2025", "Budget 2025", {SCHEMA_RESOURCE_ID_METADATA_KEY: "7"}, True),
        ("notes", "Notes", {SCHEMA_RESOURCE_ID_METADATA_KEY: "8"}, False),
    ]

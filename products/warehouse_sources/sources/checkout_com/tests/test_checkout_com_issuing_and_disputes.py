from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest
from unittest import mock

from products.warehouse_sources.sources.checkout_com._config import CheckoutComSourceConfig
from products.warehouse_sources.sources.checkout_com.checkout_com import CheckoutComResumeConfig
from products.warehouse_sources.sources.checkout_com.source import CheckoutComSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, route

ISSUING_MODULE = "products.warehouse_sources.sources.checkout_com.issuing"
DISPUTES_PAGE_SIZE_PATCH = "products.warehouse_sources.sources.checkout_com.dispute_evidence.PAGE_SIZE"
TOKEN = ScriptedResponse(json={"access_token": "token", "token_type": "Bearer", "expires_in": 3600})


def _driver() -> SourceDriver:
    return SourceDriver(
        CheckoutComSource(),
        CheckoutComSourceConfig(environment="production", client_id="ack_id", client_secret="secret"),
    )


def _script(table: Mapping[str, Sequence[ScriptedResponse]]) -> Callable[[Any], ScriptedResponse]:
    api = route(table)

    def respond(request: Any) -> ScriptedResponse:
        return TOKEN if request.path.endswith("/connect/token") else api(request)

    return respond


def _api_requests(result: Any) -> list[Any]:
    return [request for request in result.requests if not request.path.endswith("/connect/token")]


def _transaction(transaction_id: str, created_on: str) -> dict[str, Any]:
    return {
        "id": transaction_id,
        "created_on": created_on,
        "status": "cleared",
        "card": {"id": "crd_1"},
        "_links": {"self": {"href": f"https://api.checkout.com/issuing/transactions/{transaction_id}"}},
    }


def _transactions_page(*rows: dict[str, Any]) -> ScriptedResponse:
    return ScriptedResponse(json={"limit": 2, "total_count": 99, "data": list(rows)})


class TestIssuingTransactions:
    @mock.patch(f"{ISSUING_MODULE}.ISSUING_MAX_SKIP", 2)
    @mock.patch(f"{ISSUING_MODULE}.ISSUING_PAGE_LIMIT", 2)
    def test_walks_past_the_skip_cap_in_a_new_range_ending_at_the_oldest_row(self) -> None:
        result = _driver().run(
            "issuing_transactions",
            _script(
                {
                    "/issuing/transactions": [
                        _transactions_page(
                            _transaction("trx_4", "2024-03-04T10:00:00Z"),
                            _transaction("trx_3", "2024-03-03T10:00:00Z"),
                        ),
                        _transactions_page(
                            _transaction("trx_2", "2024-03-02T10:00:00Z"),
                            _transaction("trx_1b", "2024-03-01T10:00:00Z"),
                        ),
                        _transactions_page(
                            _transaction("trx_1b", "2024-03-01T10:00:00Z"),
                            _transaction("trx_1a", "2024-03-01T09:00:00Z"),
                        ),
                        _transactions_page(_transaction("trx_0", "2024-02-28T10:00:00Z")),
                    ]
                }
            ),
            incremental_field="created_on",
            should_use_incremental_field=False,
        )

        assert result.raised is None
        requests = _api_requests(result)
        assert [request.param("skip") for request in requests] == [None, "2", None, "2"]
        assert [request.param("to") for request in requests] == [
            None,
            None,
            "2024-03-01T10:00:01Z",
            "2024-03-01T10:00:01Z",
        ]
        assert [request.param("limit") for request in requests] == ["2"] * 4
        assert [row["id"] for row in result.rows] == ["trx_4", "trx_3", "trx_2", "trx_1b", "trx_1a", "trx_0"]
        assert all("_links" not in row for row in result.rows)
        assert result.response is not None
        assert result.response.sort_mode == "desc"

    @pytest.mark.parametrize(
        ("watermark", "last_page", "expected_ids"),
        [
            (None, _transactions_page(), ["trx_2", "trx_1"]),
            (
                "2024-03-01T10:00:00Z",
                _transactions_page(
                    _transaction("trx_0b", "2024-03-01T10:00:00Z"),
                    _transaction("trx_0a", "2024-03-01T10:00:00Z"),
                ),
                ["trx_2", "trx_1", "trx_0b", "trx_0a"],
            ),
        ],
    )
    @mock.patch(f"{ISSUING_MODULE}.ISSUING_MAX_SKIP", 0)
    @mock.patch(f"{ISSUING_MODULE}.ISSUING_PAGE_LIMIT", 2)
    def test_a_full_range_within_one_second_moves_past_that_second(
        self, watermark: str | None, last_page: ScriptedResponse, expected_ids: list[str]
    ) -> None:
        saturated = _transactions_page(
            _transaction("trx_2", "2024-03-01T10:00:00.900Z"),
            _transaction("trx_1", "2024-03-01T10:00:00.500Z"),
        )
        result = _driver().run(
            "issuing_transactions",
            _script({"/issuing/transactions": [saturated, saturated, last_page]}),
            incremental_field="created_on",
            should_use_incremental_field=watermark is not None,
            db_incremental_field_last_value=watermark,
        )

        assert result.raised is None
        assert [request.param("to") for request in _api_requests(result)] == [
            None,
            "2024-03-01T10:00:01Z",
            "2024-03-01T10:00:00Z",
        ]
        assert [row["id"] for row in result.rows] == expected_ids

    @pytest.mark.parametrize(
        ("should_use_incremental_field", "last_value", "expected_from"),
        [
            (True, "2024-02-01T00:00:00Z", "2024-02-01T00:00:00Z"),
            (True, None, None),
            (False, "2024-02-01T00:00:00Z", None),
        ],
    )
    def test_incremental_runs_filter_on_the_watermark(
        self, should_use_incremental_field: bool, last_value: str | None, expected_from: str | None
    ) -> None:
        result = _driver().run(
            "issuing_transactions",
            _script({"/issuing/transactions": [_transactions_page(_transaction("trx_1", "2024-03-01T10:00:00Z"))]}),
            incremental_field="created_on",
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=last_value,
        )

        assert result.raised is None
        assert [request.param("from") for request in _api_requests(result)] == [expected_from]

    @mock.patch(f"{ISSUING_MODULE}.ISSUING_MAX_SKIP", 2)
    @mock.patch(f"{ISSUING_MODULE}.ISSUING_PAGE_LIMIT", 2)
    def test_resumes_from_the_saved_range_and_stages_the_next_page_before_its_rows(self) -> None:
        result = _driver().run(
            "issuing_transactions",
            _script(
                {
                    "/issuing/transactions": [
                        _transactions_page(
                            _transaction("trx_2", "2024-03-02T10:00:00Z"),
                            _transaction("trx_1", "2024-03-01T10:00:00Z"),
                        ),
                        _transactions_page(_transaction("trx_0", "2024-02-28T10:00:00Z")),
                    ]
                }
            ),
            resume_state=CheckoutComResumeConfig(
                skip=2, issuing_range_end="2024-03-05T00:00:00Z", issuing_boundary_ids=["trx_2"]
            ),
            incremental_field="created_on",
            should_use_incremental_field=False,
        )

        assert result.raised is None
        requests = _api_requests(result)
        assert [(request.param("skip"), request.param("to")) for request in requests] == [
            ("2", "2024-03-05T00:00:00Z"),
            (None, "2024-03-01T10:00:01Z"),
        ]
        assert [row["id"] for row in result.rows] == ["trx_1", "trx_0"]
        assert result.committed_states == [
            CheckoutComResumeConfig(skip=0, issuing_range_end="2024-03-01T10:00:01Z", issuing_boundary_ids=["trx_1"])
        ]

    @mock.patch(f"{ISSUING_MODULE}.ISSUING_MAX_SKIP", 2)
    @mock.patch(f"{ISSUING_MODULE}.ISSUING_PAGE_LIMIT", 2)
    def test_a_mid_range_resume_still_drops_boundary_rows_yielded_before_it(self) -> None:
        result = _driver().run(
            "issuing_transactions",
            _script(
                {
                    "/issuing/transactions": [
                        _transactions_page(
                            _transaction("trx_4", "2024-03-01T10:00:00.500Z"),
                            _transaction("trx_3", "2024-03-01T10:00:00.200Z"),
                        ),
                        _transactions_page(
                            _transaction("trx_5", "2024-03-01T10:00:00.900Z"),
                            _transaction("trx_4", "2024-03-01T10:00:00.500Z"),
                        ),
                        _transactions_page(
                            _transaction("trx_3", "2024-03-01T10:00:00.200Z"),
                            _transaction("trx_2", "2024-03-01T09:00:00Z"),
                        ),
                        _transactions_page(_transaction("trx_2", "2024-03-01T09:00:00Z")),
                    ]
                }
            ),
            resume_state=CheckoutComResumeConfig(
                skip=2, issuing_range_end="2024-03-05T00:00:00Z", issuing_range_tail_ids=["trx_5"]
            ),
            incremental_field="created_on",
            should_use_incremental_field=False,
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["trx_4", "trx_3", "trx_2"]
        assert result.saved_states[1] == CheckoutComResumeConfig(
            skip=2,
            issuing_range_end="2024-03-01T10:00:01Z",
            issuing_boundary_ids=["trx_3", "trx_4", "trx_5"],
            issuing_range_tail_ids=["trx_4", "trx_5"],
        )


def _dispute(dispute_id: str, last_update: str) -> dict[str, Any]:
    return {
        "id": dispute_id,
        "status": "evidence_under_review",
        "last_update": last_update,
        "received_on": "2024-01-15T08:00:00Z",
    }


def _disputes_page(total_count: int, *disputes: dict[str, Any]) -> ScriptedResponse:
    return ScriptedResponse(json={"limit": 2, "skip": 0, "total_count": total_count, "data": list(disputes)})


class TestDisputeFanout:
    @mock.patch(DISPUTES_PAGE_SIZE_PATCH, 2)
    def test_evidence_walks_every_disputes_page_and_skips_disputes_without_evidence(self) -> None:
        result = _driver().run(
            "dispute_evidence",
            _script(
                {
                    "/disputes": [
                        _disputes_page(
                            3, _dispute("dsp_1", "2024-02-01T00:00:00Z"), _dispute("dsp_2", "2024-02-02T00:00:00Z")
                        ),
                        _disputes_page(3, _dispute("dsp_3", "2024-02-03T00:00:00Z")),
                    ],
                    "/disputes/dsp_1/evidence": [
                        ScriptedResponse(
                            json={
                                "invoice_or_receipt_file": "file_1",
                                "invoice_or_receipt_text": "Receipt for order 1",
                                # The parent's id wins over a same-named child field.
                                "dispute_id": "stale",
                                "_links": {"self": {"href": "https://api.checkout.com/disputes/dsp_1/evidence"}},
                            }
                        )
                    ],
                    "/disputes/dsp_2/evidence": [ScriptedResponse(status=404, json={})],
                    "/disputes/dsp_3/evidence": [ScriptedResponse(json={})],
                }
            ),
            incremental_field="dispute_last_update",
            should_use_incremental_field=False,
        )

        assert result.raised is None
        assert [(request.path, request.param("skip")) for request in _api_requests(result)] == [
            ("/disputes", "0"),
            ("/disputes/dsp_1/evidence", None),
            ("/disputes/dsp_2/evidence", None),
            ("/disputes", "2"),
            ("/disputes/dsp_3/evidence", None),
        ]
        assert result.rows == [
            {
                "invoice_or_receipt_file": "file_1",
                "invoice_or_receipt_text": "Receipt for order 1",
                "dispute_id": "dsp_1",
                "dispute_last_update": "2024-02-01T00:00:00Z",
                "dispute_received_on": "2024-01-15T08:00:00Z",
            }
        ]
        assert result.committed_states == [
            CheckoutComResumeConfig(skip=1),
            CheckoutComResumeConfig(skip=2),
            CheckoutComResumeConfig(skip=3),
        ]

    def test_a_missing_disputes_listing_fails_the_run(self) -> None:
        result = _driver().run(
            "dispute_evidence",
            _script({"/disputes": [ScriptedResponse(status=404, json={"error_type": "not_found"})]}),
            incremental_field="dispute_last_update",
            should_use_incremental_field=False,
        )

        assert result.raised is not None
        assert "404" in str(result.raised)

    def test_scheme_files_become_one_row_per_file(self) -> None:
        result = _driver().run(
            "dispute_scheme_files",
            _script(
                {
                    "/disputes": [_disputes_page(1, _dispute("dsp_1", "2024-02-01T00:00:00Z"))],
                    "/disputes/dsp_1/schemefiles": [
                        ScriptedResponse(
                            json={
                                "id": "dsp_1",
                                "files": [
                                    {"dispute_status": "evidence_required", "file": "file_a"},
                                    {"dispute_status": "lost", "file": "file_b"},
                                    {"dispute_status": "lost"},
                                ],
                            }
                        )
                    ],
                }
            ),
            incremental_field="dispute_last_update",
            should_use_incremental_field=False,
        )

        assert result.raised is None
        assert [(row["dispute_id"], row["file"], row["dispute_status"]) for row in result.rows] == [
            ("dsp_1", "file_a", "evidence_required"),
            ("dsp_1", "file_b", "lost"),
        ]

    @pytest.mark.parametrize(
        ("should_use_incremental_field", "expected_from"),
        [(True, "2024-02-01T00:00:00Z"), (False, None)],
    )
    def test_resumes_the_disputes_listing_with_the_incremental_filter(
        self, should_use_incremental_field: bool, expected_from: str | None
    ) -> None:
        result = _driver().run(
            "dispute_evidence",
            _script(
                {
                    "/disputes": [_disputes_page(260, _dispute("dsp_9", "2024-02-05T00:00:00Z"))],
                    "/disputes/dsp_9/evidence": [ScriptedResponse(status=404, json={})],
                }
            ),
            resume_state=CheckoutComResumeConfig(skip=250),
            incremental_field="dispute_last_update",
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value="2024-02-01T00:00:00Z",
        )

        assert result.raised is None
        listing = _api_requests(result)[0]
        assert (listing.param("skip"), listing.param("from")) == ("250", expected_from)

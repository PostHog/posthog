import base64
from datetime import UTC, datetime
from typing import Any

import pytest

from products.warehouse_sources.sources.hail._config import HailSourceConfig
from products.warehouse_sources.sources.hail.hail import HailResumeConfig, validate_credentials
from products.warehouse_sources.sources.hail.source import HailSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

CALL_ID = "6f1c2a9e-3b7d-4c51-9a8e-2d4f6b1e0c37"
SMS_ID = "0b6e1c4a-2f3d-4e5a-8b9c-1d2e3f4a5b6c"


def _driver() -> SourceDriver:
    return SourceDriver(HailSource(), HailSourceConfig(api_key="hail_test_key"))


def _event(event_id: str, source: str, resource_id: str, occurred_at: str) -> dict[str, Any]:
    return {
        "id": event_id,
        "source": source,
        "call_id": resource_id if source == "call" else None,
        "email_id": resource_id if source == "email" else None,
        "sms_id": resource_id if source == "sms" else None,
        "kind": "delivered",
        "payload": {"body": "Your code is 1234", "to": "+15555550100"},
        "occurred_at": occurred_at,
    }


def _page(events: list[dict[str, Any]], next_cursor: str | None = None) -> ScriptedResponse:
    return ScriptedResponse(json={"items": events, "next_cursor": next_cursor, "call_status": None})


def _decode(cursor: str | None) -> str | None:
    if cursor is None:
        return None
    return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()


class TestHailEvents:
    def test_walks_next_cursor_until_it_is_null_and_drops_the_payload(self) -> None:
        result = _driver().run(
            "hail_events",
            [
                _page([_event("e1", "call", CALL_ID, "2026-12-01T10:00:00Z")], "c2"),
                _page([_event("e2", "sms", SMS_ID, "2026-12-01T11:00:00Z")], "c3"),
                _page([]),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/v1/events"] * 3
        assert result.params("cursor") == [None, "c2", "c3"]
        assert result.params("limit") == ["1000"] * 3
        assert result.requests[0].headers["authorization"] == "Bearer hail_test_key"
        assert result.rows == [
            {
                "id": "e1",
                "source": "call",
                "call_id": CALL_ID,
                "email_id": None,
                "sms_id": None,
                "kind": "delivered",
                "occurred_at": "2026-12-01T10:00:00Z",
                "resource_id": f"call:{CALL_ID}",
            },
            {
                "id": "e2",
                "source": "sms",
                "call_id": None,
                "email_id": None,
                "sms_id": SMS_ID,
                "kind": "delivered",
                "occurred_at": "2026-12-01T11:00:00Z",
                "resource_id": f"sms:{SMS_ID}",
            },
        ]
        assert result.committed_states == [HailResumeConfig(cursor="c2"), HailResumeConfig(cursor="c3")]
        assert result.response is not None
        assert result.response.sort_mode == "asc"

    @pytest.mark.parametrize(
        "inputs,expected_first_cursor",
        [
            ({"should_use_incremental_field": False}, None),
            ({"incremental_field": "occurred_at", "db_incremental_field_last_value": None}, None),
            (
                {
                    "incremental_field": "occurred_at",
                    "db_incremental_field_last_value": datetime(2026, 12, 1, 9, 0, 0, 123456, tzinfo=UTC),
                },
                "2026-12-01T09:00:00.123456+00:00|00000000-0000-0000-0000-000000000000",
            ),
            (
                {"incremental_field": "occurred_at", "db_incremental_field_last_value": "2026-12-01T09:00:00Z"},
                "2026-12-01T09:00:00+00:00|00000000-0000-0000-0000-000000000000",
            ),
        ],
    )
    def test_an_incremental_run_starts_the_stream_at_the_watermark(
        self, inputs: dict[str, Any], expected_first_cursor: str | None
    ) -> None:
        result = _driver().run(
            "hail_events", [_page([_event("e1", "call", CALL_ID, "2026-12-01T10:00:00Z")])], **inputs
        )

        assert result.raised is None
        assert [_decode(cursor) for cursor in result.params("cursor")] == [expected_first_cursor]

    def test_a_saved_cursor_wins_over_the_watermark(self) -> None:
        result = _driver().run(
            "hail_events",
            [_page([_event("e9", "call", CALL_ID, "2026-12-02T10:00:00Z")])],
            resume_state=HailResumeConfig(cursor="saved"),
            incremental_field="occurred_at",
            db_incremental_field_last_value=datetime(2026, 12, 1, tzinfo=UTC),
        )

        assert result.raised is None
        assert result.params("cursor") == ["saved"]

    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_errors_match_a_non_retryable_message(self, status: int) -> None:
        result = _driver().run("hail_events", [ScriptedResponse(status=status, json={"detail": "nope"})])

        assert result.raised is not None
        assert any(key in str(result.raised) for key in HailSource().get_non_retryable_errors())


class TestHailValidateCredentials:
    @pytest.mark.parametrize(
        "answer,expected",
        [
            (ScriptedResponse(json={"auth_kind": "api_key", "organization_id": "o1"}), (True, None)),
            (
                ScriptedResponse(status=401, json={"detail": "invalid api key"}),
                (False, "Hail didn't accept this API key. Create a new key in the Hail console."),
            ),
            (
                ScriptedResponse(status=503, json={"detail": "unavailable"}),
                (False, "The Hail API returned an unexpected status code (503). Try again in a few minutes."),
            ),
        ],
    )
    def test_maps_the_whoami_response_to_a_message(
        self, answer: ScriptedResponse, expected: tuple[bool, str | None]
    ) -> None:
        # The tracked session retries a 5xx, so a server error answers every attempt.
        with scripted_network(always(answer) if answer.status >= 500 else [answer]) as network:
            assert validate_credentials("hail_test_key") == expected

        request = network.requests_log[0]
        assert request.url == "https://api.hail.so/v1/whoami"
        assert request.headers["authorization"] == "Bearer hail_test_key"

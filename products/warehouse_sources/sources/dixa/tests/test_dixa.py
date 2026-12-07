from datetime import UTC, date, datetime
from itertools import count
from typing import Any

import pytest
from unittest import mock

import requests

from products.warehouse_sources.sources.dixa._config import DixaSourceConfig
from products.warehouse_sources.sources.dixa.dixa import (
    EXPORT_EPOCH_MS,
    EXPORT_WINDOW_MS,
    DixaResumeConfig,
    _to_iso8601_ms,
    _to_ms,
    get_rows,
    validate_credentials,
)
from products.warehouse_sources.sources.dixa.settings import DIXA_ENDPOINTS, ENDPOINTS
from products.warehouse_sources.sources.dixa.source import DixaSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _driver() -> SourceDriver:
    return SourceDriver(DixaSource(), DixaSourceConfig(api_token="token"))


def _make_manager(resume_state: DixaResumeConfig | None = None) -> mock.MagicMock:
    manager = mock.MagicMock()
    manager.can_resume.return_value = resume_state is not None
    manager.load_state.return_value = resume_state
    return manager


def _json_response(body: Any, status_code: int = 200) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.json.return_value = body
    resp.status_code = status_code
    resp.ok = status_code < 400
    return resp


class TestToMs:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (None, None),
            (1700000000000, 1700000000000),
            (1700000000000.9, 1700000000000),
            ("1700000000000", 1700000000000),
            (datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC), 1700000000000),
            (date(2023, 11, 15), int(datetime(2023, 11, 15, tzinfo=UTC).timestamp() * 1000)),
            ("not-a-number", None),
            (True, None),
        ],
    )
    def test_to_ms_values(self, value: Any, expected: int | None) -> None:
        assert _to_ms(value) == expected


class TestValidateCredentials:
    @pytest.mark.parametrize(
        "status_code, expected_valid, expected_message",
        [
            # Transient failures must not be reported as an invalid token.
            (
                429,
                False,
                "Dixa returned an unexpected response (429) while validating the API token. Please try again.",
            ),
        ],
    )
    def test_validate_credentials_status_mapping(
        self, status_code: int, expected_valid: bool, expected_message: str | None
    ) -> None:
        with scripted_network(always(ScriptedResponse(status=status_code))) as network:
            assert validate_credentials("token") == (expected_valid, expected_message)

        assert {request.path for request in network.requests_log} == {"/v1/agents"}
        assert all(request.headers["authorization"] == "Bearer token" for request in network.requests_log)

    def test_validate_credentials_swallows_exceptions(self) -> None:
        with scripted_network(always(ConnectionResetError("boom"))) as network:
            assert validate_credentials("token") == (
                False,
                "Could not reach Dixa to validate the API token. Please try again.",
            )

        assert {request.path for request in network.requests_log} == {"/v1/agents"}

    def test_validate_credentials_disables_redirects(self) -> None:
        with scripted_network([ScriptedResponse()]) as network:
            validate_credentials("token")

        assert network.session_options[0]["allow_redirects"] is False


class TestGetRowsExport:
    @mock.patch("products.warehouse_sources.sources.dixa.dixa.time.sleep")
    @mock.patch("products.warehouse_sources.sources.dixa.dixa._now_ms")
    @mock.patch("products.warehouse_sources.sources.dixa.dixa.make_tracked_session")
    def test_does_not_sleep_before_first_window(self, mock_session, mock_now, mock_sleep):
        # Two windows: no sleep before the first request, one sleep before the second.
        mock_now.return_value = EXPORT_EPOCH_MS + EXPORT_WINDOW_MS + 1000
        mock_session.return_value.get.side_effect = [
            _json_response([{"id": "1", "updated_at": EXPORT_EPOCH_MS + 5}]),
            _json_response([{"id": "2", "updated_at": EXPORT_EPOCH_MS + EXPORT_WINDOW_MS + 5}]),
        ]

        list(get_rows("token", "conversations", mock.MagicMock(), _make_manager()))

        assert mock_session.return_value.get.call_count == 2
        assert mock_sleep.call_count == 1


class TestGetRowsMain:
    @pytest.mark.parametrize("second_page_status", [200, 400])
    def test_paginates_via_meta_next_and_absolutizes(self, second_page_status: int) -> None:
        result = _driver().run(
            "endusers",
            [
                ScriptedResponse(json={"data": [{"id": "1"}], "meta": {"next": "/v1/endusers?pageKey=abc"}}),
                ScriptedResponse(status=second_page_status, json={"data": [{"id": "2"}], "meta": {}}),
            ],
        )

        if second_page_status == 200:
            assert result.raised is None
            assert [item["id"] for item in result.rows] == ["1", "2"]
        else:
            assert isinstance(result.raised, requests.HTTPError)
            assert [item["id"] for item in result.rows] == ["1"]
        saved_url = "https://dev.dixa.io/v1/endusers?pageKey=abc"
        assert result.committed_states == [DixaResumeConfig(next_url=saved_url)]
        assert result.urls[1] == saved_url

    def test_resumes_from_saved_url(self) -> None:
        resume_url = "https://dev.dixa.io/v1/endusers?pageKey=resume"
        result = _driver().run(
            "endusers",
            [ScriptedResponse(json={"data": [], "meta": {}})],
            resume_state=DixaResumeConfig(next_url=resume_url),
        )

        assert result.raised is None
        assert result.urls == [resume_url]

    def test_meta_next_to_foreign_host_stops_pagination(self) -> None:
        # An absolute meta.next pointing off-host must not receive the token.
        result = _driver().run(
            "endusers",
            [ScriptedResponse(json={"data": [{"id": "1"}], "meta": {"next": "https://attacker.example/collect"}})],
        )

        assert result.raised is None
        assert [item["id"] for item in result.rows] == ["1"]
        assert result.paths == ["/v1/endusers"]
        assert result.saved_states == []

    def test_resume_url_on_foreign_host_falls_back_to_default(self) -> None:
        result = _driver().run(
            "endusers",
            [ScriptedResponse(json={"data": [], "meta": {}})],
            resume_state=DixaResumeConfig(next_url="https://attacker.example/collect"),
        )

        # Falls back to the default main-host URL rather than the tampered one.
        assert result.raised is None
        assert result.urls == ["https://dev.dixa.io/v1/endusers"]

    def test_session_disables_redirects(self) -> None:
        result = _driver().run("endusers", [ScriptedResponse(json={"data": [], "meta": {}})])

        assert result.raised is None
        assert result.session_options[0]["allow_redirects"] is False

    def test_custom_attributes_normalizes_timestamps_and_keeps_missing_updates(self) -> None:
        attributes = [
            {"id": "attr-1", "createdAt": "2026-07-01T08:00:00Z[GMT]", "updatedAt": "2026-07-02T08:00:00Z[GMT]"},
            {"id": "attr-2", "createdAt": "2026-07-03T08:00:00Z[GMT]"},
        ]
        result = _driver().run("custom_attributes", [ScriptedResponse(json={"data": attributes})])

        assert result.raised is None
        assert result.paths == ["/v1/custom-attributes"]
        assert result.rows == [
            {"id": "attr-1", "createdAt": "2026-07-01T08:00:00Z", "updatedAt": "2026-07-02T08:00:00Z"},
            {"id": "attr-2", "createdAt": "2026-07-03T08:00:00Z"},
        ]

    def test_conversation_flows_include_non_phone_channels(self) -> None:
        channels = {
            "WhatsApp",
            "Voicemail",
            "WidgetChat",
            "FacebookMessenger",
            "Email",
            "ContactForm",
            "Callback",
            "PstnPhone",
            "Messenger",
        }
        email_flow = {
            "id": "flow-email",
            "channel": "Email",
            "name": "Billing",
            "contactEndpointId": "billing@example.com",
        }
        phone_flow = {"id": "flow-phone", "channel": "PstnPhone", "name": "Support", "contactEndpointId": "5550100"}
        flows = {"Email": [email_flow], "PstnPhone": [phone_flow]}
        result = _driver().run(
            "conversation_flows",
            lambda request: ScriptedResponse(json={"data": flows.get(request.param("channel") or "PstnPhone", [])}),
        )

        assert result.raised is None
        assert result.paths == ["/v1/conversations/flows"] * len(channels)
        assert set(result.params("channel")) == channels
        assert sorted(result.rows, key=lambda row: row["id"]) == [email_flow, phone_flow]

    @pytest.mark.parametrize(
        "endpoint, path, body, expected_rows",
        [
            (
                "contact_endpoints",
                "/v1/contact-endpoints",
                {
                    "data": [
                        {"address": "support@example.com", "name": "Support", "_type": "EmailEndpoint"},
                        {"number": "+4500000000", "functionality": ["VoiceInbound"], "_type": "TelephonyEndpoint"},
                        {"id": "kept", "address": "sales@example.com", "_type": "EmailEndpoint"},
                    ]
                },
                [
                    {
                        "id": "support@example.com",
                        "address": "support@example.com",
                        "name": "Support",
                        "_type": "EmailEndpoint",
                    },
                    {
                        "id": "+4500000000",
                        "number": "+4500000000",
                        "functionality": ["VoiceInbound"],
                        "_type": "TelephonyEndpoint",
                    },
                    {"id": "kept", "address": "sales@example.com", "_type": "EmailEndpoint"},
                ],
            ),
            (
                "agent_presence",
                "/v1/agents/presence",
                [{"userId": "agent-1", "presenceStatus": "Working", "connectionStatus": "Online"}],
                [{"userId": "agent-1", "presenceStatus": "Working", "connectionStatus": "Online"}],
            ),
        ],
    )
    def test_rows_take_the_endpoint_response_shape(
        self, endpoint: str, path: str, body: Any, expected_rows: list[dict[str, Any]]
    ) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json=body)])

        assert result.raised is None
        assert result.paths == [path]
        assert result.rows == expected_rows


class TestDixaSourceResponse:
    @pytest.mark.parametrize("endpoint", list(ENDPOINTS))
    def test_response_metadata_per_endpoint(self, endpoint: str) -> None:
        config = DIXA_ENDPOINTS[endpoint]
        result = _driver().run(endpoint, [])
        response = result.response

        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == config.primary_key
        assert response.sort_mode == "asc"
        if config.partition_key:
            assert response.partition_mode == "datetime"
            assert response.partition_keys == [config.partition_key]
        else:
            assert response.partition_mode is None
            assert response.partition_keys is None


class TestToIso8601Ms:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (datetime(2021, 12, 1, 12, 46, 36, 581000, tzinfo=UTC), "2021-12-01T12:46:36.581Z"),
            # Dixa echoes back its own `...Z[GMT]` serialisation; it must still round-trip.
            ("2021-12-01T12:46:36.581Z[GMT]", "2021-12-01T12:46:36.581Z"),
            ("2021-12-01T12:46:36.581Z", "2021-12-01T12:46:36.581Z"),
            # Naive values are read as UTC rather than dropped.
            (datetime(2021, 12, 1, 12, 46, 36, 581000), "2021-12-01T12:46:36.581Z"),
            (None, None),
            ("not-a-timestamp", None),
            (1700000000000, None),
        ],
    )
    def test_to_iso8601_ms_values(self, value: Any, expected: str | None) -> None:
        assert _to_iso8601_ms(value) == expected


class TestActivityLog:
    def test_incremental_sends_from_datetime_and_strips_zone_id(self) -> None:
        result = _driver().run(
            "conversation_activity_log",
            [
                ScriptedResponse(
                    json={"data": [{"id": "a", "activityTimestamp": "2021-12-02T09:00:00.000Z[GMT]"}], "meta": {}}
                )
            ],
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2021, 12, 1, 12, 46, 36, 581000, tzinfo=UTC),
        )

        assert result.raised is None
        assert result.requests[0].param("fromDatetime") == "2021-12-01T12:46:36.581Z"
        # The trailing zone id would stop the column parsing as a timestamp.
        assert result.rows[0]["activityTimestamp"] == "2021-12-02T09:00:00.000Z"


class TestFanOutOverConversations:
    @mock.patch("products.warehouse_sources.sources.dixa.dixa._now_ms")
    def test_conversation_notes_joins_rows_to_the_exported_conversation(self, mock_now: mock.MagicMock) -> None:
        export_end = EXPORT_EPOCH_MS + 1000
        mock_now.side_effect = count(export_end, 1000)
        result = _driver().run(
            "conversation_notes",
            [
                ScriptedResponse(json=[{"id": 11, "updated_at": EXPORT_EPOCH_MS + 1}, {"id": 12}]),
                ScriptedResponse(json={"data": []}),
                ScriptedResponse(
                    json={
                        "data": [
                            {
                                "id": "note-1",
                                "authorId": "author-1",
                                "csid": 12,
                                "createdAt": "2026-07-01T08:00:00Z[GMT]",
                                "message": "Check order status.",
                            }
                        ]
                    }
                ),
            ],
        )

        assert result.raised is None
        assert result.requests[0].param("updated_before") == str(export_end)
        assert result.paths == ["/v1/conversation_export", "/v1/conversations/11/notes", "/v1/conversations/12/notes"]
        assert result.rows == [
            {
                "id": "note-1",
                "authorId": "author-1",
                "csid": 12,
                "createdAt": "2026-07-01T08:00:00Z",
                "message": "Check order status.",
                "conversation_id": 12,
            }
        ]

    @mock.patch("products.warehouse_sources.sources.dixa.dixa._now_ms")
    def test_injects_parent_id_and_cursor_onto_child_rows(self, mock_now: mock.MagicMock) -> None:
        mock_now.return_value = EXPORT_EPOCH_MS + 1000
        result = _driver().run(
            "conversation_messages",
            [
                ScriptedResponse(json=[{"id": 1, "updated_at": 1700000000000}, {"id": 2, "updated_at": 1700000000005}]),
                ScriptedResponse(json={"data": [{"id": "m1", "createdAt": "2021-12-01T12:46:36.581Z[GMT]"}]}),
                ScriptedResponse(json={"data": [{"id": "m2", "createdAt": "2021-12-02T12:46:36.581Z[GMT]"}]}),
            ],
        )

        assert result.raised is None
        assert [(row["id"], row["conversation_id"], row["conversation_updated_at"]) for row in result.rows] == [
            ("m1", 1, 1700000000000),
            ("m2", 2, 1700000000005),
        ]
        assert result.rows[0]["createdAt"] == "2021-12-01T12:46:36.581Z"
        assert result.urls[1:] == [
            "https://dev.dixa.io/v1/conversations/1/messages",
            "https://dev.dixa.io/v1/conversations/2/messages",
        ]

    @mock.patch("products.warehouse_sources.sources.dixa.dixa._now_ms")
    def test_incremental_bounds_the_parent_walk_to_the_watermark(self, mock_now: mock.MagicMock) -> None:
        watermark = 1700000000000
        mock_now.return_value = watermark + 1000
        result = _driver().run(
            "conversation_ratings",
            [ScriptedResponse(json=[])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=watermark,
        )

        # Only the export parent walk runs, and it starts at the child watermark.
        assert result.raised is None
        assert result.paths == ["/v1/conversation_export"]
        assert result.requests[0].param("updated_after") == str(watermark)

    @mock.patch("products.warehouse_sources.sources.dixa.dixa._now_ms")
    def test_resumes_the_parent_walk_from_saved_window(self, mock_now: mock.MagicMock) -> None:
        resume_start = 1700000000000
        mock_now.return_value = resume_start + 1000
        result = _driver().run(
            "conversation_messages",
            [ScriptedResponse(json=[])],
            resume_state=DixaResumeConfig(window_start_ms=resume_start),
        )

        assert result.raised is None
        assert result.requests[0].param("updated_after") == str(resume_start)

    @mock.patch("products.warehouse_sources.sources.dixa.dixa._now_ms")
    def test_deleted_conversation_is_skipped_not_fatal(self, mock_now: mock.MagicMock) -> None:
        mock_now.return_value = EXPORT_EPOCH_MS + 1000
        result = _driver().run(
            "conversation_messages",
            [
                ScriptedResponse(json=[{"id": 1, "updated_at": 1}, {"id": 2, "updated_at": 2}]),
                ScriptedResponse(status=404, json={"message": "The requested resource could not be found"}),
                ScriptedResponse(json={"data": [{"id": "m2"}]}),
            ],
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["m2"]


class TestFanOutOverTeams:
    def test_parent_pages_are_walked_before_the_next_page(self) -> None:
        result = _driver().run(
            "team_members",
            [
                ScriptedResponse(json={"data": [{"id": "team-a"}], "meta": {"next": "/v1/teams?pageKey=abc"}}),
                ScriptedResponse(json={"data": [{"id": "agent-1"}]}),
                ScriptedResponse(json={"data": [{"id": "team-b"}], "meta": {}}),
                ScriptedResponse(json={"data": [{"id": "agent-2"}]}),
            ],
        )

        assert result.raised is None
        assert [row["team_id"] for row in result.rows] == ["team-a", "team-b"]
        assert result.paths == ["/v1/teams", "/v1/teams/team-a/agents", "/v1/teams", "/v1/teams/team-b/agents"]
        # The parent cursor is only persisted once its page's children have been yielded.
        assert result.saved_states == [DixaResumeConfig(next_url="https://dev.dixa.io/v1/teams?pageKey=abc")]


class TestBusinessHoursSchedules:
    def test_reads_the_definition_of_each_listed_schedule(self) -> None:
        definition = {
            "id": "schedule-b",
            "name": "Weekdays",
            "timezone": "Europe/Copenhagen",
            "businessHours": [{"dayOfWeek": 1, "status": "Open", "intervals": [{"startTime": "08:00"}]}],
            "exceptions": [],
        }
        result = _driver().run(
            "business_hours_schedules",
            [
                ScriptedResponse(
                    json={"data": {"schedules": [{"id": "schedule-a", "name": "Old"}, {"id": "schedule-b"}]}}
                ),
                ScriptedResponse(status=404, json={"message": "The requested resource could not be found"}),
                ScriptedResponse(json={"data": {"schedule": definition}}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/v1/business-hours/schedules",
            "/v1/business-hours/schedules/schedule-a/definition",
            "/v1/business-hours/schedules/schedule-b/definition",
        ]
        assert result.rows == [definition]

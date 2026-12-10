from datetime import UTC, date, datetime, timedelta
from typing import Any

from unittest.mock import MagicMock, patch

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.revenuecat import revenuecat as api_client
from products.warehouse_sources.sources.revenuecat._config import RevenueCatSourceConfig
from products.warehouse_sources.sources.revenuecat.constants import REVENUECAT_API_BASE_URL
from products.warehouse_sources.sources.revenuecat.revenuecat import RevenueCatResumeConfig
from products.warehouse_sources.sources.revenuecat.source import RevenueCatSource
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)


def _api_response(items: list | None = None, *, status: int = 200, next_page: str | None = None) -> ScriptedResponse:
    body: dict[str, Any] = {}
    if items is not None:
        body["items"] = items
    body["next_page"] = next_page
    return ScriptedResponse(status=status, json=body)


def _run(
    schema_name: str, script: list[ScriptedResponse], *, resume_state: RevenueCatResumeConfig | None = None
) -> DriveResult:
    config = RevenueCatSourceConfig(secret_api_key="sk_test", project_id="proj_test")
    return SourceDriver(RevenueCatSource(), config).run(schema_name, script, resume_state=resume_state)


def _ok_json_response(payload: dict | list | None = None, status_code: int = 200) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    response.raise_for_status = MagicMock()
    return response


def _http_error_response(status_code: int) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    return response


class TestValidateCredentials:
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_returns_true_when_projects_list_succeeds(self, mock_session):
        mock_session.return_value.get.return_value = _ok_json_response({"items": []})

        success, error = api_client.validate_credentials("sk_test", project_id=None)

        assert success is True
        assert error is None
        called_url = mock_session.return_value.get.call_args.args[0]
        assert called_url == f"{REVENUECAT_API_BASE_URL}/projects"

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_follows_pagination_when_project_is_on_a_later_page(self, mock_session):
        mock_session.return_value.get.side_effect = [
            _ok_json_response({"items": [{"id": "proj_a"}], "next_page": "/v2/projects?starting_after=proj_a"}),
            _ok_json_response({"items": [{"id": "proj_b"}], "next_page": None}),
        ]

        success, error = api_client.validate_credentials("sk_test", project_id="proj_b")

        assert success is True
        assert error is None
        assert mock_session.return_value.get.call_count == 2

    @parameterized.expand(
        [
            (404, "could not find"),
            (429, "rate-limited"),
        ]
    )
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_returns_false_on_http_error(self, status_code, expected_substring, mock_session):
        mock_session.return_value.get.return_value = _http_error_response(status_code)

        success, error = api_client.validate_credentials("sk_test", project_id=None)

        assert success is False
        assert error is not None
        assert expected_substring.lower() in error.lower()
        # The status code is for error tracking, not for the person reading the source setup form.
        assert str(status_code) not in error

    @parameterized.expand(
        [
            ("one_resource_readable", [403, 200], True, None),
            ("no_resource_readable", [403] * 5, False, "denied"),
            ("project_missing", [404], False, "could not find"),
        ]
    )
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_checks_project_endpoints_when_listing_projects_is_denied(
        self, _name, endpoint_statuses, expected_success, expected_substring, mock_session
    ):
        mock_session.return_value.get.side_effect = [_http_error_response(403)] + [
            _ok_json_response({"items": []}) if status == 200 else _http_error_response(status)
            for status in endpoint_statuses
        ]

        success, error = api_client.validate_credentials("sk_test", project_id="proj_test")

        assert success is expected_success
        if expected_substring is None:
            assert error is None
        else:
            assert error is not None
            assert expected_substring in error.lower()
        probed_url = mock_session.return_value.get.call_args_list[1].args[0]
        assert probed_url.startswith(f"{REVENUECAT_API_BASE_URL}/projects/proj_test/")

    @parameterized.expand(
        [
            ("curly_quote", "sk_test\u2019"),
            ("line_break", "sk_test\nREVENUECAT_PROJECT_ID=proj_test"),
        ]
    )
    def test_rejects_key_that_cannot_be_sent_in_a_header(self, _name, api_key):
        success, error = api_client.validate_credentials(api_key, project_id="proj_test")

        assert success is False
        assert error == api_client.UNSUPPORTED_KEY_CHARACTER_MESSAGE

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_fails_open_on_invalid_json_on_projects_list(self, mock_session):
        # If `GET /projects` returns a 200 with an unparseable body, the key is
        # good but we can't run the membership check — accept rather than block.
        bad_list = _ok_json_response({"items": []})
        bad_list.json.side_effect = requests.exceptions.JSONDecodeError("boom", "", 0)
        mock_session.return_value.get.return_value = bad_list

        success, error = api_client.validate_credentials("sk_test", project_id="proj_test")

        assert success is True
        assert error is None


class TestApiSource:
    def test_follows_next_page_until_exhausted(self):
        # Two pages: first returns one row + a relative next_page, second returns one row with no
        # next_page. Yields both rows in order, follows the resolved absolute link, and stops
        # without a third request.
        next_page = "/v2/projects/proj_test/customers?starting_after=cus_1&limit=100"
        result = _run(
            "customers",
            [
                _api_response([{"id": "cus_1", "name": "first"}], next_page=next_page),
                _api_response([{"id": "cus_2", "name": "second"}], next_page=None),
            ],
        )

        assert result.rows == [{"id": "cus_1", "name": "first"}, {"id": "cus_2", "name": "second"}]
        assert len(result.requests) == 2
        # RevenueCat returns next_page as a root-relative path; it must be resolved against the API
        # host before it becomes the next request URL.
        assert (
            result.urls[1] == f"{REVENUECAT_API_BASE_URL}/projects/proj_test/customers?starting_after=cus_1&limit=100"
        )

    def test_normalizes_created_at_from_ms_to_seconds(self):
        # `created_at` arrives as a millisecond epoch — divided by 1000 so the partition layer
        # (which treats bare ints as Unix seconds) buckets rows into the correct week.
        result = _run("products", [_api_response([{"id": "p_1", "created_at": 1658399423658}], next_page=None)])

        assert result.rows == [{"id": "p_1", "created_at": 1658399423}]

    def test_resumes_from_saved_next_url(self):
        saved_url = f"{REVENUECAT_API_BASE_URL}/projects/proj_test/customers?starting_after=cus_99&limit=100"

        result = _run(
            "customers",
            [_api_response([], next_page=None)],
            resume_state=RevenueCatResumeConfig(endpoint="customers", next_url=saved_url),
        )

        assert result.urls[0] == saved_url

    def test_resumes_legacy_starting_after_cursor(self):
        # Pre-framework state stored only the cursor id; reproduce the old resumed first request
        # (`?starting_after=<id>&limit=100`) so an in-flight sync still advances.
        result = _run(
            "customers",
            [_api_response([], next_page=None)],
            resume_state=RevenueCatResumeConfig(endpoint="customers", starting_after="cus_42"),
        )

        assert result.requests[0].param("starting_after") == "cus_42"
        assert result.requests[0].param("limit") == "100"

    def test_ignores_resume_state_saved_by_a_different_endpoint(self):
        # Replaying a products cursor against customers would skip rows, so cross-endpoint state is
        # dropped and the run starts fresh.
        result = _run(
            "customers",
            [_api_response([], next_page=None)],
            resume_state=RevenueCatResumeConfig(endpoint="products", starting_after="prod_10"),
        )

        assert "starting_after" not in result.requests[0].query
        assert result.requests[0].param("limit") == "100"

    def test_auth_error_raises_without_retry(self):
        result = _run("customers", [_api_response([], status=401)])

        assert isinstance(result.raised, requests.HTTPError)
        assert len(result.requests) == 1


class TestMsToSeconds:
    def test_does_not_treat_bool_as_int(self):
        # `bool` subclasses `int` in Python, which would silently turn `True`
        # into `0` (1 // 1000). Make sure we don't fall into that trap.
        assert api_client._ms_to_seconds(True) is True
        assert api_client._ms_to_seconds(False) is False


class TestCreateWebhook:
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._find_webhook_integration")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_treats_existing_webhook_as_success_with_pending_authorization(self, mock_session, mock_find):
        mock_find.return_value = {"id": "wh_existing", "url": "https://example.com/h"}

        result = api_client.create_webhook("sk_test", project_id="proj_test", webhook_url="https://example.com/h")

        assert result.success is True
        assert result.pending_inputs == ["authorization_header"]
        mock_session.return_value.post.assert_not_called()

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._find_webhook_integration")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_updates_existing_webhook_in_place_when_authorization_header_supplied(self, mock_session, mock_find):
        # Binding the header must not delete + recreate the integration —
        # RevenueCat supports in-place updates via a POST to the integration's
        # own path, and recreating would drop deliveries in the gap. The update
        # body must carry the delivery-critical fields (existing name, our url)
        # next to the header so a replace-semantics update can't strand the
        # integration.
        mock_find.return_value = {"id": "wh_existing", "url": "https://example.com/h", "name": "My custom hook"}
        mock_session.return_value.post.return_value = _ok_json_response({"id": "wh_existing"})

        result = api_client.create_webhook(
            "sk_test",
            project_id="proj_test",
            webhook_url="https://example.com/h",
            authorization_header_value="Bearer my-secret",
        )

        assert result.success is True
        assert result.pending_inputs == []
        post_args = mock_session.return_value.post.call_args
        assert post_args.args[0] == f"{REVENUECAT_API_BASE_URL}/projects/proj_test/integrations/webhooks/wh_existing"
        assert post_args.kwargs["json"] == {
            "name": "My custom hook",
            "url": "https://example.com/h",
            "authorization_header": "Bearer my-secret",
        }

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._find_webhook_integration")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_reports_pending_authorization_header_when_not_supplied(self, mock_session, mock_find):
        mock_find.return_value = None
        mock_session.return_value.post.return_value = _ok_json_response({"id": "wh_1"})

        result = api_client.create_webhook("sk_test", project_id="proj_test", webhook_url="https://example.com/h")

        assert result.success is True
        assert result.pending_inputs == ["authorization_header"]
        body = mock_session.return_value.post.call_args.kwargs["json"]
        assert "authorization_header" not in body

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._find_webhook_integration")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_translates_403_into_permission_error(self, mock_session, mock_find):
        mock_find.return_value = None
        mock_session.return_value.post.return_value = _http_error_response(403)

        result = api_client.create_webhook("sk_test", project_id="proj_test", webhook_url="https://example.com/h")

        assert result.success is False
        assert result.error is not None
        assert "denied" in result.error.lower()
        # Webhook creation needs write scope, so this shared 403 message must not tell the user to
        # grant read access (unlike the credential-check path).
        assert "read" not in result.error.lower()
        # Naming the scope is the point: a scope-neutral 403 sends people round re-checking a key
        # that was never missing the permission they looked at.
        assert "write permission for integrations" in result.error
        assert "manual setup" in result.error

    @parameterized.expand(
        [
            # A read-only key on the manual path: the user set the header in RevenueCat.
            ("new_webhook_forbidden", None, 403, True),
            ("existing_webhook_forbidden", {"id": "wh_existing", "url": "https://example.com/h"}, 403, True),
            # Any other failure still blocks the save.
            ("new_webhook_unauthorized", None, 401, False),
            ("existing_webhook_unauthorized", {"id": "wh_existing", "url": "https://example.com/h"}, 401, False),
            ("new_webhook_server_error", None, 500, False),
        ]
    )
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._find_webhook_integration")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_binding_authorization_header(
        self, _name, existing, status_code, expected_success, mock_session, mock_find
    ):
        mock_find.return_value = existing
        mock_session.return_value.post.return_value = _http_error_response(status_code)

        result = api_client.create_webhook(
            "sk_test",
            project_id="proj_test",
            webhook_url="https://example.com/h",
            authorization_header_value="Bearer my-secret",
        )

        assert result.success is expected_success
        assert (result.error is None) is expected_success
        assert result.pending_inputs == []


class TestDeleteWebhook:
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._list_webhook_integrations")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_deletes_matching_webhook(self, mock_session, mock_list):
        mock_list.return_value = [{"id": "wh_1", "url": "https://example.com/h"}]
        mock_session.return_value.delete.return_value = _ok_json_response()

        result = api_client.delete_webhook("sk_test", project_id="proj_test", webhook_url="https://example.com/h")

        assert result.success is True
        called_url = mock_session.return_value.delete.call_args.args[0]
        assert called_url == f"{REVENUECAT_API_BASE_URL}/projects/proj_test/integrations/webhooks/wh_1"

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._list_webhook_integrations")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_returns_success_when_webhook_not_found(self, mock_session, mock_list):
        # Idempotent delete — missing webhook is treated as already gone, not
        # as a failure to surface to users.
        mock_list.return_value = []

        result = api_client.delete_webhook("sk_test", project_id="proj_test", webhook_url="https://example.com/h")

        assert result.success is True
        mock_session.return_value.delete.assert_not_called()

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._list_webhook_integrations")
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_404_on_delete_treated_as_success(self, mock_session, mock_list):
        mock_list.return_value = [{"id": "wh_1", "url": "https://example.com/h"}]
        mock_session.return_value.delete.return_value = _ok_json_response(status_code=404)

        result = api_client.delete_webhook("sk_test", project_id="proj_test", webhook_url="https://example.com/h")

        assert result.success is True


class TestGetExternalWebhookInfo:
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._list_webhook_integrations")
    def test_returns_info_for_matching_webhook(self, mock_list):
        # The integration object names its subscription field `event_types`
        # (lowercase values) — reading the webhook-delivery-payload spelling
        # (`events`) would report no subscribed events for every integration.
        mock_list.return_value = [
            {
                "id": "wh_1",
                "url": "https://example.com/h",
                "event_types": ["initial_purchase", "renewal"],
                "name": "PostHog data warehouse",
                "created_at": 1658399423658,
            }
        ]

        info = api_client.get_external_webhook_info(
            "sk_test", project_id="proj_test", webhook_url="https://example.com/h"
        )

        assert info.exists is True
        assert info.url == "https://example.com/h"
        assert info.enabled_events == ["initial_purchase", "renewal"]
        assert info.status == "enabled"
        assert info.description == "PostHog data warehouse"

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._list_webhook_integrations")
    def test_returns_not_found_when_no_match(self, mock_list):
        mock_list.return_value = [{"id": "wh_1", "url": "https://other.example.com"}]

        info = api_client.get_external_webhook_info(
            "sk_test", project_id="proj_test", webhook_url="https://example.com/h"
        )

        assert info.exists is False


class TestNormalizeProjectId:
    @parameterized.expand(
        [
            ("plain_id", "proj1a2b3c4d", "proj1a2b3c4d"),
            ("leading_and_trailing_whitespace", "  proj1a2b3c4d  ", "proj1a2b3c4d"),
            ("full_https_url", "https://app.revenuecat.com/projects/proj1a2b3c4d", "proj1a2b3c4d"),
            ("url_without_scheme", "app.revenuecat.com/projects/proj1a2b3c4d", "proj1a2b3c4d"),
            ("url_with_trailing_path", "https://app.revenuecat.com/projects/proj1a2b3c4d/overview", "proj1a2b3c4d"),
            ("url_with_query_string", "app.revenuecat.com/projects/proj1a2b3c4d?tab=settings", "proj1a2b3c4d"),
            ("url_with_fragment", "app.revenuecat.com/projects/proj1a2b3c4d#section", "proj1a2b3c4d"),
            ("bare_projects_path_fragment", "projects/proj1a2b3c4d", "proj1a2b3c4d"),
            ("trailing_slash", "proj1a2b3c4d/", "proj1a2b3c4d"),
            ("bare_id_missing_proj_prefix", "1a2b3c4d", "proj1a2b3c4d"),
            ("bare_id_from_url_missing_prefix", "app.revenuecat.com/projects/1a2b3c4d", "proj1a2b3c4d"),
            ("bare_id_with_whitespace_missing_prefix", "  1a2b3c4d  ", "proj1a2b3c4d"),
            ("none", None, ""),
            ("empty", "", ""),
            ("whitespace_only", "   ", ""),
        ]
    )
    def test_normalizes(self, _name, raw, expected):
        assert api_client._normalize_project_id(raw) == expected


class TestAccessibleProjectIds:
    @parameterized.expand(
        [
            ("empty_items", {"items": []}),
            ("missing_items", {}),
            ("none_payload", None),
            ("items_not_a_list", {"items": "nope"}),
            ("rows_missing_id", {"items": [{"name": "A"}, "noise", 42]}),
        ]
    )
    def test_returns_empty_for_unusable_payloads(self, _name, payload):
        assert api_client._accessible_project_ids(payload) == []


class TestValidateCredentialsProjectSuggestions:
    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_miss_lists_single_accessible_project(self, mock_session):
        # The key works (it can list projects) but the entered id doesn't exist.
        # The error should name the one project the key can actually reach.
        mock_session.return_value.get.return_value = _ok_json_response(
            {"items": [{"id": "proj_real", "name": "My App"}]}
        )

        success, error = api_client.validate_credentials("sk_test", project_id="proj_typo")

        assert success is False
        assert error is not None
        assert "proj_typo" in error
        assert "proj_real" in error
        # Project names are deliberately never surfaced (they land in analytics).
        assert "My App" not in error

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_miss_lists_multiple_accessible_projects(self, mock_session):
        mock_session.return_value.get.return_value = _ok_json_response({"items": [{"id": "proj_a"}, {"id": "proj_b"}]})

        success, error = api_client.validate_credentials("sk_test", project_id="proj_typo")

        assert success is False
        assert error is not None
        assert "proj_a" in error and "proj_b" in error

    @patch("products.warehouse_sources.sources.revenuecat.revenuecat._session")
    def test_miss_with_no_accessible_projects_falls_back_to_generic_message(self, mock_session):
        mock_session.return_value.get.return_value = _ok_json_response({"items": []})

        success, error = api_client.validate_credentials("sk_test", project_id="proj_typo")

        assert success is False
        assert error is not None
        assert "could not find" in error.lower()


_DAY_OPTIONS = {
    "object": "chart_options",
    "resolutions": [{"id": "0", "display_name": "day"}, {"id": "2", "display_name": "month"}],
    "segments": [{"object": "chart_segment_option", "id": "store", "display_name": "Store"}],
    "filters": [],
}
_JAN_1 = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())


def _chart_payload(values: list) -> dict:
    return {
        "object": "chart_data",
        "yaxis_currency": "USD",
        "measures": [{"display_name": "MRR", "unit": "$"}, {"display_name": "Subscriptions", "unit": "#"}],
        "segments": [{"display_name": "Total", "is_total": True}, {"display_name": "App Store"}],
        "values": values,
    }


def _charts_responder(options_by_chart: dict | None = None, data: dict | None = None):
    def respond(request: RecordedRequest) -> ScriptedResponse:
        chart_name = request.path.split("/charts/")[1].split("/")[0]
        if request.path.endswith("/options"):
            return ScriptedResponse(json=(options_by_chart or {}).get(chart_name, _DAY_OPTIONS))
        return ScriptedResponse(json=(data or {}).get(chart_name, _chart_payload([])))

    return respond


def _run_charts(script, **inputs) -> DriveResult:
    config = RevenueCatSourceConfig(secret_api_key="sk_test", project_id="proj_test")
    return SourceDriver(RevenueCatSource(), config).run("charts", script, **inputs)


def _data_requests(result: DriveResult) -> list:
    return [r for r in result.requests if not r.path.endswith("/options")]


class TestChartsSource:
    def test_flattens_points_into_one_row_per_day_segment_and_measure(self):
        values = [
            {"cohort": _JAN_1, "measure": 0, "segment": 0, "value": 100, "incomplete": False},
            {"cohort": _JAN_1, "measure": 1, "segment": 1, "value": None, "incomplete": True},
            ["legacy", 1, 2],
        ]
        result = _run_charts(
            _charts_responder(data={"mrr": _chart_payload(values)}),
            incremental_field="date",
            db_incremental_field_last_value="2026-01-01",
        )

        assert result.raised is None
        assert result.rows == [
            {
                "project_id": "proj_test",
                "chart_name": "mrr",
                "date": date(2026, 1, 1),
                "cohort": _JAN_1,
                "segment": "Total",
                "is_total": True,
                "measure": "MRR",
                "unit": "$",
                "value": 100.0,
                "incomplete": False,
                "currency": "USD",
            },
            {
                "project_id": "proj_test",
                "chart_name": "mrr",
                "date": date(2026, 1, 1),
                "cohort": _JAN_1,
                "segment": "App Store",
                "is_total": False,
                "measure": "Subscriptions",
                "unit": "#",
                "value": None,
                "incomplete": True,
                "currency": "USD",
            },
        ]
        assert isinstance(result.rows[0]["value"], float)
        assert result.response is not None
        assert result.response.primary_keys == ["project_id", "chart_name", "date", "segment", "measure"]

    def test_unsegmented_chart_rows_are_the_total(self):
        payload = {"measures": [{"display_name": "Actives"}], "values": [{"cohort": _JAN_1, "measure": 0, "value": 3}]}
        result = _run_charts(
            _charts_responder(data={"actives": payload}),
            incremental_field="date",
            db_incremental_field_last_value="2026-01-01",
        )

        assert [(r["chart_name"], r["segment"], r["is_total"], r["value"]) for r in result.rows] == [
            ("actives", "Total", True, 3.0)
        ]

    def test_requests_daily_store_segmented_windows_from_the_watermark_to_today(self):
        today = datetime.now(UTC).date()
        start = today - timedelta(days=400)
        no_store = {**_DAY_OPTIONS, "segments": [{"id": "country", "display_name": "Country"}]}
        monthly_only = {**_DAY_OPTIONS, "resolutions": [{"id": "2", "display_name": "month"}]}

        result = _run_charts(
            _charts_responder(options_by_chart={"actives": no_store, "churn": monthly_only}),
            incremental_field="date",
            db_incremental_field_last_value=start.isoformat(),
        )

        assert result.raised is None
        mrr = [r for r in _data_requests(result) if r.path.endswith("/charts/mrr")]
        assert [(r.param("start_date"), r.param("end_date")) for r in mrr] == [
            (start.isoformat(), (start + timedelta(days=364)).isoformat()),
            ((start + timedelta(days=365)).isoformat(), today.isoformat()),
        ]
        assert {(r.param("resolution"), r.param("segment"), r.param("realtime")) for r in mrr} == {
            ("0", "store", "true")
        }
        actives = [r for r in _data_requests(result) if r.path.endswith("/charts/actives")]
        assert actives and all(r.param("segment") is None for r in actives)
        assert not any(r.path.endswith("/charts/churn") for r in _data_requests(result))

    def test_full_refresh_starts_at_the_recorded_history_start(self):
        history_start = datetime.now(UTC) - timedelta(days=10)

        result = _run_charts(_charts_responder(), history_start=history_start)

        assert {r.param("start_date") for r in _data_requests(result)} == {history_start.date().isoformat()}

    def test_stages_the_next_window_before_yielding_the_rows_it_follows(self):
        start = datetime.now(UTC).date() - timedelta(days=400)
        point = {"cohort": _JAN_1, "measure": 0, "segment": 0, "value": 1}

        result = _run_charts(
            _charts_responder(data={"mrr": _chart_payload([point])}),
            incremental_field="date",
            db_incremental_field_last_value=start.isoformat(),
        )

        first = result.committed_states[0]
        assert (first.endpoint, first.chart_name, first.window_start) == (
            "charts",
            "mrr",
            (start + timedelta(days=365)).isoformat(),
        )

    def test_resumes_at_the_saved_chart_and_window(self):
        today = datetime.now(UTC).date()
        resume_from = today - timedelta(days=2)

        result = _run_charts(
            _charts_responder(),
            resume_state=RevenueCatResumeConfig(
                endpoint="charts", chart_name="revenue", window_start=resume_from.isoformat()
            ),
            incremental_field="date",
            db_incremental_field_last_value=(today - timedelta(days=30)).isoformat(),
        )

        data = _data_requests(result)
        assert [r.path.rsplit("/", 1)[1] for r in data] == ["revenue", "customers_new", "churn"]
        assert data[0].param("start_date") == resume_from.isoformat()
        assert data[1].param("start_date") == (today - timedelta(days=30)).isoformat()

    def test_missing_charts_permission_fails_without_retrying(self):
        body = {"type": "authorization_error", "message": "API key is missing permissions", "retryable": False}
        result = _run_charts(always(ScriptedResponse(status=403, json=body)))

        assert isinstance(result.raised, requests.HTTPError)
        assert str(result.raised).startswith("403 Client Error: Forbidden")
        assert len(result.requests) == 1


class TestChartPermissionError:
    @parameterized.expand(
        [
            ("forbidden", ScriptedResponse(status=403, json={"type": "authorization_error"}), True),
            ("allowed", ScriptedResponse(json=_DAY_OPTIONS), False),
            ("unreachable", requests.ConnectionError("down"), False),
        ]
    )
    def test_reports_only_a_real_denial(self, _name, answer, denied):
        with scripted_network(always(answer)):
            reason = RevenueCatSource().get_endpoint_permissions(
                RevenueCatSourceConfig(secret_api_key="sk_test", project_id="proj_test"),
                team_id=1,
                endpoints=["customers", "charts"],
            )

        assert reason["customers"] is None
        assert (reason["charts"] is not None) is denied
        if denied:
            assert "charts_metrics:charts:read" in str(reason["charts"])

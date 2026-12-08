from datetime import date
from typing import Any, Literal

import pytest

from products.warehouse_sources.sources.posthog_billing import posthog_billing
from products.warehouse_sources.sources.posthog_billing._config import PosthogBillingSourceConfig
from products.warehouse_sources.sources.posthog_billing.posthog_billing import (
    BROAD_KEY,
    FULL_BILLING_TABLES_OFF,
    INVALID_ORGANIZATION_ID,
    PosthogBillingFullAccessTablesOffError,
    PosthogBillingResponseError,
    PosthogBillingResumeConfig,
    endpoint_permissions,
    forecast_rows,
    invoice_rows,
    timeseries_rows,
    validate_credentials,
)
from products.warehouse_sources.sources.posthog_billing.settings import POSTHOG_BILLING_ENDPOINTS
from products.warehouse_sources.sources.posthog_billing.source import PosthogBillingSource
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    build_default_schemas,
    scripted_network,
)

ORG_ID = "018f1234-5678-7abc-def0-123456789abc"
API_KEY = "phx_test_key"
TODAY = date(2025, 7, 1)
BASE = f"/api/organizations/{ORG_ID}/billing"


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(posthog_billing, "_today", lambda: TODAY)


def _driver(
    region: Literal["us", "eu"] = "eu", include_all_projects: bool = False, full_billing_tables: bool = False
) -> SourceDriver:
    return SourceDriver(
        PosthogBillingSource(),
        PosthogBillingSourceConfig(
            region=region,
            personal_api_key=API_KEY,
            organization_id=ORG_ID,
            include_all_projects=include_all_projects,
            full_billing_tables=full_billing_tables,
        ),
    )


def _series(usage_type: str, project: str, label: str, dates: list[str], data: list[float]) -> dict[str, Any]:
    return {
        "id": 0,
        "label": label,
        "dates": dates,
        "data": data,
        "breakdown_type": "multiple",
        "breakdown_value": [usage_type, project],
    }


def _page(results: list[dict[str, Any]], cursor: str | None = None) -> ScriptedResponse:
    next_url = f"https://eu.posthog.com{BASE}/spend/timeseries/?limit=500&cursor={cursor}" if cursor else None
    return ScriptedResponse(json={"count": len(results), "next": next_url, "previous": None, "results": results})


class TestTimeseries:
    def test_walks_pages_within_each_window_then_the_next_window(self) -> None:
        result = _driver().run(
            "spend_daily",
            [
                _page([_series("event_count_in_period", "1", "Web::Events", ["2025-01-01"], [2.5])], cursor="c2"),
                _page([_series("recording_count_in_period", "2", "App::Recordings", ["2025-01-02"], [1.0])]),
                _page([_series("event_count_in_period", "1", "Web::Events", ["2025-07-01"], [3.0])]),
            ],
            incremental_field="date",
            db_incremental_field_last_value=date(2025, 1, 1),
        )

        assert result.raised is None
        assert {request.origin for request in result.requests} == {"https://eu.posthog.com"}
        assert result.paths == [f"{BASE}/spend/timeseries/"] * 3
        assert result.params("start_date") == ["2025-01-01", "2025-01-01", "2025-06-30"]
        assert result.params("end_date") == ["2025-06-29", "2025-06-29", "2025-07-01"]
        assert result.params("cursor") == [None, "c2", None]
        assert result.params("breakdowns") == ['["type", "team"]'] * 3
        assert result.saved_states == [
            PosthogBillingResumeConfig(window_start="2025-01-01", window_end="2025-06-29", cursor="c2"),
            PosthogBillingResumeConfig(window_start="2025-06-30"),
            PosthogBillingResumeConfig(complete=True),
        ]
        assert [row["date"] for row in result.rows] == [date(2025, 1, 1), date(2025, 1, 2), date(2025, 7, 1)]

    @pytest.mark.parametrize(
        ("inputs", "expected_start"),
        [
            ({}, "2020-01-01"),
            ({"incremental_field": "date", "db_incremental_field_last_value": "2025-06-20"}, "2025-06-20"),
            ({"incremental_field": "date", "db_incremental_field_last_value": "2019-03-01"}, "2020-01-01"),
        ],
    )
    def test_first_window_starts_at_the_watermark_or_the_start_of_billing(
        self, inputs: dict[str, Any], expected_start: str
    ) -> None:
        result = _driver().run("usage_daily", lambda _request: _page([]), **inputs)

        assert result.raised is None
        assert result.params("start_date")[0] == expected_start
        assert result.params("end_date")[-1] == TODAY.isoformat()

    def test_resumes_from_the_saved_window_and_cursor(self) -> None:
        result = _driver().run(
            "usage_daily",
            [_page([])],
            resume_state=PosthogBillingResumeConfig(window_start="2025-06-30", cursor="c9"),
            incremental_field="date",
            db_incremental_field_last_value=date(2025, 1, 1),
        )

        assert result.params("start_date") == ["2025-06-30"]
        assert result.params("cursor") == ["c9"]

    def test_a_resumed_cursor_keeps_the_window_end_it_was_issued_for(self) -> None:
        result = _driver().run(
            "usage_daily",
            [_page([]), _page([])],
            resume_state=PosthogBillingResumeConfig(window_start="2025-06-20", window_end="2025-06-30", cursor="c9"),
            incremental_field="date",
            db_incremental_field_last_value=date(2025, 6, 20),
        )

        assert result.raised is None
        assert result.params("start_date") == ["2025-06-20", "2025-07-01"]
        assert result.params("end_date") == ["2025-06-30", "2025-07-01"]
        assert result.params("cursor") == ["c9", None]

    @pytest.mark.parametrize("cursors", [["c2", "c2"], ["a", "b", "a"]])
    def test_a_next_page_that_repeats_an_earlier_cursor_stops_the_sync(self, cursors: list[str]) -> None:
        result = _driver().run(
            "spend_daily",
            [_page([], cursor=cursor) for cursor in cursors],
            incremental_field="date",
            db_incremental_field_last_value=date(2025, 6, 30),
        )

        assert isinstance(result.raised, PosthogBillingResponseError)
        assert result.params("cursor") == [None, *cursors[:-1]]

    def test_a_walk_stops_after_the_page_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(posthog_billing, "MAX_PAGES_PER_WALK", 2)
        result = _driver().run(
            "spend_daily",
            [_page([], cursor=cursor) for cursor in ["a", "b", "c"]],
            incremental_field="date",
            db_incremental_field_last_value=date(2025, 6, 30),
        )

        assert isinstance(result.raised, PosthogBillingResponseError)
        assert result.params("cursor") == [None, "a", "b"]

    def test_a_retry_after_the_last_page_reads_nothing_again(self) -> None:
        result = _driver().run("spend_daily", [], resume_state=PosthogBillingResumeConfig(complete=True))

        assert result.raised is None
        assert result.requests == []

    @pytest.mark.parametrize(("include_all_projects", "team_ids"), [(False, ["[1]"]), (True, [None])])
    def test_series_cover_this_project_unless_every_project_is_included(
        self, include_all_projects: bool, team_ids: list[str | None]
    ) -> None:
        result = _driver(include_all_projects=include_all_projects).run(
            "usage_daily",
            [_page([])],
            incremental_field="date",
            db_incremental_field_last_value=date(2025, 6, 30),
        )

        assert result.params("team_ids") == team_ids

    def test_an_incremental_run_writes_zero_days_so_a_correction_to_zero_replaces_the_old_amount(self) -> None:
        series = _series("event_count_in_period", "1", "Web::Events", ["2025-06-30", "2025-07-01"], [0, 2.0])
        result = _driver().run(
            "spend_daily",
            [_page([series])],
            incremental_field="date",
            db_incremental_field_last_value=date(2025, 6, 30),
        )

        assert [(row["date"], row["amount_usd"]) for row in result.rows] == [
            (date(2025, 6, 30), 0),
            (date(2025, 7, 1), 2.0),
        ]


class TestRowShaping:
    def test_flattens_series_into_daily_rows_and_drops_idle_days(self) -> None:
        rows = timeseries_rows(
            [
                _series("event_count_in_period", "134", "Web app::Events", ["2025-01-01", "2025-01-02"], [0, 1200]),
                _series("feature_flag_requests", "7", "Feature flags", ["2025-01-02"], [5.5]),
            ],
            POSTHOG_BILLING_ENDPOINTS["usage_daily"],
        )

        assert rows == [
            {
                "date": date(2025, 1, 2),
                "usage_type": "event_count_in_period",
                "project_id": 134,
                "product": "Events",
                "usage": 1200,
            },
            {
                "date": date(2025, 1, 2),
                "usage_type": "feature_flag_requests",
                "project_id": 7,
                "product": "Feature flags",
                "usage": 5.5,
            },
        ]

    @pytest.mark.parametrize(
        "breakdown_value",
        [
            "event_count_in_period",
            ["event_count_in_period"],
            ["event_count_in_period", "__other__"],
            None,
        ],
    )
    def test_a_series_without_a_product_and_project_stops_the_sync(self, breakdown_value: Any) -> None:
        series = {"label": "x", "dates": ["2025-01-01"], "data": [1.0], "breakdown_value": breakdown_value}
        with pytest.raises(PosthogBillingResponseError):
            timeseries_rows([series], POSTHOG_BILLING_ENDPOINTS["spend_daily"])

    def test_forecast_lists_products_and_their_addons_with_the_period_totals(self) -> None:
        rows = forecast_rows(
            {
                "billing_period": {
                    "current_period_start": "2025-06-01T00:00:00Z",
                    "current_period_end": "2025-07-01T00:00:00Z",
                    "interval": "month",
                },
                "projected_total_amount_usd": "120.00",
                "projected_total_amount_usd_after_discount": "100.00",
                "computed_at": "2025-06-15T00:00:00Z",
                "products": [
                    {
                        "kind": "product",
                        "key": "product_analytics",
                        "projected_amount_usd": "80.00",
                        "billing_contact": "someone@example.com",
                        "tier_forecast": [{"up_to": 1000, "projected_amount_usd": "0.00", "internal_rate": "x"}],
                        "addons": [{"kind": "addon", "key": "group_analytics", "projected_amount_usd": "40.00"}],
                    }
                ],
            }
        )

        assert [(row["kind"], row["key"], row["parent_key"]) for row in rows] == [
            ("product", "product_analytics", None),
            ("addon", "group_analytics", "product_analytics"),
        ]
        assert "addons" not in rows[0]
        assert "billing_contact" not in rows[0]
        assert rows[0]["tier_forecast"] == [{"up_to": 1000, "projected_usage": None, "projected_amount_usd": "0.00"}]
        assert {row["total_projected_amount_usd_after_discount"] for row in rows} == {"100.00"}
        assert {row["billing_period_start"] for row in rows} == {"2025-06-01T00:00:00Z"}


class TestOtherTables:
    @pytest.mark.parametrize(("include_all_projects", "expected_ids"), [(False, [1]), (True, [1, 2])])
    def test_projects_cover_this_project_unless_every_project_is_included(
        self, include_all_projects: bool, expected_ids: list[int]
    ) -> None:
        projects = [{"id": 1, "name": "This", "deleted": False}, {"id": 2, "name": "Other", "deleted": False}]
        result = _driver(include_all_projects=include_all_projects).run(
            "projects", [ScriptedResponse(json={"results": projects})]
        )

        assert [row["id"] for row in result.rows] == expected_ids

    @pytest.mark.parametrize("table", ["invoices", "forecast"])
    def test_full_access_tables_do_not_sync_unless_turned_on(self, table: str) -> None:
        result = _driver().run(table, [])

        assert isinstance(result.raised, PosthogBillingFullAccessTablesOffError)
        assert result.requests == []

    def test_invoices_keep_only_the_documented_fields(self) -> None:
        rows = invoice_rows([{"id": "in_1", "total": "10.00", "hosted_invoice_url": "https://example.com"}])

        assert rows[0]["id"] == "in_1"
        assert rows[0]["total"] == "10.00"
        assert "hosted_invoice_url" not in rows[0]

    def test_invoices_follow_the_cursor_to_the_last_page(self) -> None:
        next_url = f"https://us.posthog.com{BASE}/invoices/?limit=100&cursor=in_2"
        result = _driver("us", full_billing_tables=True).run(
            "invoices",
            [
                ScriptedResponse(json={"next": next_url, "previous": None, "results": [{"id": "in_1"}]}),
                ScriptedResponse(json={"next": None, "previous": None, "results": [{"id": "in_2"}]}),
            ],
        )

        assert {request.origin for request in result.requests} == {"https://us.posthog.com"}
        assert result.params("cursor") == [None, "in_2"]
        assert [row["id"] for row in result.rows] == ["in_1", "in_2"]
        assert result.committed_states[-1] == PosthogBillingResumeConfig(complete=True)

    def test_a_retry_after_the_last_invoice_page_reads_nothing_again(self) -> None:
        result = _driver("us", full_billing_tables=True).run(
            "invoices", [], resume_state=PosthogBillingResumeConfig(complete=True)
        )

        assert result.raised is None
        assert result.requests == []
        assert result.rows == []

    def test_tables_that_need_full_billing_access_start_off(self) -> None:
        source = PosthogBillingSource()
        config = PosthogBillingSourceConfig(region="eu", personal_api_key=API_KEY, organization_id=ORG_ID)

        defaults = build_default_schemas(source.get_schemas(config, 1))

        assert {schema["name"]: schema["should_sync"] for schema in defaults} == {
            "spend_daily": True,
            "usage_daily": True,
            "invoices": False,
            "forecast": False,
            "projects": True,
        }

    def test_a_billing_denial_raises_the_status_error_the_source_maps(self) -> None:
        result = _driver(full_billing_tables=True).run(
            "forecast",
            [
                ScriptedResponse(
                    status=403,
                    json={
                        "type": "authentication_error",
                        "code": "permission_denied",
                        "detail": "You do not have access to Billing for this organization.",
                        "attr": None,
                    },
                )
            ],
        )

        assert result.raised is not None
        assert str(result.raised).startswith(
            f"403 Client Error: Forbidden for url: https://eu.posthog.com{BASE}/forecast/"
        )


class TestCredentials:
    @pytest.mark.parametrize(
        ("status", "valid", "message_part"),
        [
            (200, True, None),
            (401, False, "didn't accept"),
            (403, False, "billing:read"),
            (404, False, "no organization"),
        ],
    )
    def test_maps_the_probe_status(self, status: int, valid: bool, message_part: str | None) -> None:
        key_details = ScriptedResponse(json={"scopes": ["billing:read"]})
        with scripted_network([ScriptedResponse(status=status, json={}), key_details]) as network:
            ok, message = validate_credentials("us", API_KEY, ORG_ID)

        assert network.requests_log[0].path == f"{BASE}/projects/"
        assert network.requests_log[0].headers["authorization"] == f"Bearer {API_KEY}"
        assert ok is valid
        assert (message is None) if message_part is None else (message_part in (message or ""))

    @pytest.mark.parametrize(
        ("scopes", "message"),
        [
            (["billing:read"], None),
            (["billing:read", "query:read"], BROAD_KEY),
            (["*"], BROAD_KEY),
            (["billing:read", "feature_flag:write"], BROAD_KEY),
        ],
    )
    def test_refuses_a_key_that_can_do_more_than_read(self, scopes: list[str], message: str | None) -> None:
        responses = [ScriptedResponse(json={"results": []}), ScriptedResponse(json={"scopes": scopes})]
        with scripted_network(responses) as network:
            result = validate_credentials("us", API_KEY, ORG_ID)

        assert network.requests_log[1].path == "/api/personal_api_keys/@current/"
        assert result == (message is None, message)

    def test_refuses_a_key_whose_scopes_cannot_be_read(self) -> None:
        responses = [ScriptedResponse(json={"results": []}), ScriptedResponse(status=404, json={})]
        with scripted_network(responses):
            ok, message = validate_credentials("us", API_KEY, ORG_ID)

        assert ok is False
        assert "scopes" in (message or "")

    def test_rejects_an_organization_id_that_is_not_a_uuid_without_a_request(self) -> None:
        with scripted_network([]) as network:
            assert validate_credentials("us", API_KEY, "../../users/@me") == (False, INVALID_ORGANIZATION_ID)

        assert network.requests_log == []

    @pytest.mark.parametrize(("status", "denied"), [(200, False), (403, True), (401, True)])
    def test_full_access_tables_are_offered_only_after_a_successful_probe(self, status: int, denied: bool) -> None:
        with scripted_network([ScriptedResponse(status=status, json={"results": []})]) as network:
            permissions = endpoint_permissions(
                "eu", API_KEY, ORG_ID, ["spend_daily", "invoices", "forecast"], full_billing_tables=True
            )

        assert [request.path for request in network.requests_log] == [f"{BASE}/invoices/"]
        assert permissions["spend_daily"] is None
        assert (permissions["invoices"] is not None) is denied
        assert (permissions["forecast"] is not None) is denied

    def test_full_access_tables_are_unavailable_until_turned_on_without_a_request(self) -> None:
        with scripted_network([]) as network:
            permissions = endpoint_permissions("eu", API_KEY, ORG_ID, ["spend_daily", "invoices", "forecast"])

        assert network.requests_log == []
        assert permissions == {
            "spend_daily": None,
            "invoices": FULL_BILLING_TABLES_OFF,
            "forecast": FULL_BILLING_TABLES_OFF,
        }

    @pytest.mark.parametrize(
        ("enabled", "full_billing_tables", "error"),
        [
            ({"spend_daily"}, False, None),
            ({"spend_daily", "invoices"}, False, FULL_BILLING_TABLES_OFF),
            ({"forecast"}, True, None),
        ],
    )
    def test_full_access_tables_can_only_be_enabled_with_the_switch_on(
        self, enabled: set[str], full_billing_tables: bool, error: str | None
    ) -> None:
        config = PosthogBillingSourceConfig(
            region="eu", personal_api_key=API_KEY, organization_id=ORG_ID, full_billing_tables=full_billing_tables
        )

        assert PosthogBillingSource().validate_sync_config(lambda: config, enabled.__contains__) == error

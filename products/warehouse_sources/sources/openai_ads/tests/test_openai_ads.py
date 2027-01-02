import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import time_machine

from parameterized import parameterized

from products.warehouse_sources.sources.openai_ads._config import OpenAIAdsSourceConfig
from products.warehouse_sources.sources.openai_ads.openai_ads import OpenAIAdsResumeConfig, validate_credentials
from products.warehouse_sources.sources.openai_ads.source import OpenAIAdsSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    error_message_matches,
    scripted_network,
)


def _driver() -> SourceDriver:
    return SourceDriver(OpenAIAdsSource(), OpenAIAdsSourceConfig(api_key="oa-ads-test"))


def _page(items: list[dict[str, Any]], *, has_more: bool, last_id: str | None = None) -> ScriptedResponse:
    body: dict[str, Any] = {"object": "list", "data": items, "has_more": has_more}
    if last_id is not None:
        body["last_id"] = last_id
    return ScriptedResponse(json=body)


# 2024-01-01, older than the reporting history in every test.
_OLD_CAMPAIGN = {"id": "cmpn_1", "created_at": 1704067200}


def _insights_script(
    *pages: ScriptedResponse, campaigns: list[dict[str, Any]] | None = None
) -> Callable[[RecordedRequest], ScriptedResponse]:
    # A first sync reads the reporting history in several windows, and the windows after `pages` are empty.
    remaining = list(pages)

    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v1/ad_account":
            return ScriptedResponse(json={"currency_code": "EUR"})
        if request.path == "/v1/campaigns":
            return _page([_OLD_CAMPAIGN] if campaigns is None else campaigns, has_more=False)
        return remaining.pop(0) if remaining else _page([], has_more=False)

    return respond


def _requested_windows(requests: list[RecordedRequest]) -> list[dict[str, Any]]:
    return [
        json.loads(request.param("time_ranges[]") or "null")
        for request in requests
        if request.path == "/v1/ad_account/insights"
    ]


class TestFanOut:
    def test_ads_walk_both_levels_and_carry_full_lineage(self) -> None:
        result = _driver().run(
            "ads",
            [
                _page([{"id": "cmpn_1"}], has_more=False, last_id="cmpn_1"),
                _page([{"id": "adgrp_1"}, {"id": "adgrp_2"}], has_more=False, last_id="adgrp_2"),
                _page([{"id": "ad_1"}], has_more=False, last_id="ad_1"),
                _page([{"id": "ad_2"}], has_more=False, last_id="ad_2"),
            ],
        )

        assert result.raised is None
        assert [(r["campaign_id"], r["ad_group_id"], r["id"]) for r in result.rows] == [
            ("cmpn_1", "adgrp_1", "ad_1"),
            ("cmpn_1", "adgrp_2", "ad_2"),
        ]
        assert result.paths == ["/v1/campaigns", "/v1/ad_groups", "/v1/ads", "/v1/ads"]
        assert result.params("ad_group_id") == [None, None, "adgrp_1", "adgrp_2"]

    def test_child_pagination_within_one_parent(self) -> None:
        # The child listing itself paginates with the same after cursor; page two must keep the
        # parent's campaign_id param.
        result = _driver().run(
            "ad_groups",
            [
                _page([{"id": "cmpn_1"}], has_more=False, last_id="cmpn_1"),
                _page([{"id": "adgrp_1"}], has_more=True, last_id="adgrp_1"),
                _page([{"id": "adgrp_2"}], has_more=False, last_id="adgrp_2"),
            ],
        )

        assert result.raised is None
        assert [(r["campaign_id"], r["id"]) for r in result.rows] == [("cmpn_1", "adgrp_1"), ("cmpn_1", "adgrp_2")]
        assert result.queries[2] == {
            "campaign_id": ("cmpn_1",),
            "limit": ("500",),
            "order": ("asc",),
            "after": ("adgrp_1",),
        }


class TestAuditLogs:
    def test_walks_every_page_with_its_own_page_size(self) -> None:
        # The audit log list rejects the 500-row page size the other list endpoints use.
        result = _driver().run(
            "audit_logs",
            [
                _page([{"id": "alog_1"}], has_more=True, last_id="alog_1"),
                _page([{"id": "alog_2"}], has_more=False, last_id="alog_2"),
            ],
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["alog_1", "alog_2"]
        assert result.params("limit") == ["100", "100"]
        assert result.params("after") == [None, "alog_1"]

    @parameterized.expand(
        [
            ("full_refresh_ignores_stored_watermark", False, None),
            ("incremental", True, "1772366400"),
        ]
    )
    def test_watermark_becomes_start_time_and_ts_becomes_a_timestamp(
        self, _name: str, should_use_incremental_field: bool, expected_start_time: str | None
    ) -> None:
        result = _driver().run(
            "audit_logs",
            [
                _page(
                    [
                        {"id": "alog_1", "obj_type": "Campaign", "ts": 1772409600},
                        {"id": "alog_2", "obj_type": "Ad", "ts": None},
                    ],
                    has_more=False,
                )
            ],
            db_incremental_field_last_value=datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC),
            should_use_incremental_field=should_use_incremental_field,
        )

        assert result.raised is None
        assert result.params("start_time") == [expected_start_time]
        assert [(row["id"], row["ts"]) for row in result.rows] == [
            ("alog_1", datetime(2026, 3, 2, tzinfo=UTC)),
            ("alog_2", None),
        ]


class TestAdAccount:
    def test_account_object_syncs_as_one_row(self) -> None:
        account = {
            "id": "adacct_example",
            "name": "Example Co",
            "status": "active",
            "timezone": "UTC",
            "currency_code": "USD",
            "review": {"status": "approved"},
        }
        result = _driver().run("ad_account", [ScriptedResponse(json=account)])

        assert result.raised is None
        assert result.rows == [account]
        assert result.paths == ["/v1/ad_account"]
        assert result.queries == [{}]
        assert result.saved_states == []


class TestInsights:
    @parameterized.expand(
        [
            ("unsegmented", "campaign_insights", None, "campaign.clicks"),
            ("country", "campaign_country_insights", "country", "country.clicks"),
            ("device", "campaign_device_insights", "device", "device.clicks"),
            ("product", "campaign_product_insights", "product", "product.clicks"),
        ]
    )
    def test_segment_tables_request_the_breakdown_and_its_metrics(
        self, _name: str, endpoint: str, segment: str | None, metric_field: str
    ) -> None:
        result = _driver().run(
            endpoint,
            _insights_script(_page([{"id": "b1", "start_time": 1777075200, "end_time": 1777161600}], has_more=False)),
        )

        assert result.raised is None
        insights_request = result.requests[2]
        assert insights_request.path == "/v1/ad_account/insights"
        assert insights_request.param("aggregation_level") == "campaign"
        assert insights_request.query.get("segments[]") == ((segment,) if segment else None)
        fields = insights_request.query["fields[]"]
        assert metric_field in fields
        # A segment row must carry the segment's share, not the campaign total repeated per segment.
        assert ("campaign.clicks" in fields) is (segment is None)
        assert result.rows[0]["currency_code"] == "EUR"

    @parameterized.expand(
        [
            ("plan_in_middle", "start=1777075200:{plan}:end=1777161600:entity_id=cmpn_1"),
            ("plan_last", "start=1777075200:end=1777161600:entity_id=cmpn_1:{plan}"),
            ("plan_first", "{plan}:start=1777075200:end=1777161600:entity_id=cmpn_1"),
            ("no_plan", "start=1777075200:end=1777161600:entity_id=cmpn_1"),
        ]
    )
    def test_row_id_stays_the_same_across_syncs_when_plan_segment_changes(self, _name: str, id_template: str) -> None:
        ids = []
        for plan in ("plan=eJzLSM3JyVcozy/KSQEAGgQEXQ", "plan=eJwrSS0uAQAEXQHB"):
            result = _driver().run(
                "campaign_insights",
                _insights_script(
                    _page(
                        [{"id": id_template.format(plan=plan), "start_time": 1777075200, "end_time": 1777161600}],
                        has_more=False,
                    )
                ),
            )
            assert result.raised is None
            ids.append(result.rows[0]["id"])

        assert ids == ["start=1777075200:end=1777161600:entity_id=cmpn_1"] * 2

    @parameterized.expand(
        [
            ("recent_watermark", datetime(2026, 7, 1, tzinfo=UTC), "2026-07-01"),
            ("watermark_today", datetime(2026, 7, 21, tzinfo=UTC), "2026-07-20"),
        ]
    )
    @time_machine.travel("2026-07-21", tick=False)
    def test_checkpoint_pins_the_window_alongside_the_cursor(
        self, _name: str, watermark: datetime | None, expected_since: str
    ) -> None:
        result = _driver().run(
            "campaign_insights",
            [
                ScriptedResponse(json={"currency_code": "EUR"}),
                _page([{"id": "b1", "start_time": 1, "end_time": 2}], has_more=True, last_id="b1"),
                _page([{"id": "b2", "start_time": 2, "end_time": 3}], has_more=False, last_id="b2"),
            ],
            db_incremental_field_last_value=watermark,
            should_use_incremental_field=True,
        )

        assert result.raised is None
        assert result.saved_states == [OpenAIAdsResumeConfig(cursor="b1", since=expected_since, until="2026-07-20")]

    @parameterized.expand(
        [
            ("first_sync", None),
            ("watermark_older_than_reporting_history", datetime(2024, 3, 1, tzinfo=UTC)),
        ]
    )
    @time_machine.travel("2026-07-21", tick=False)
    def test_long_range_is_read_in_contiguous_short_windows(self, _name: str, watermark: datetime | None) -> None:
        result = _driver().run(
            "campaign_insights",
            _insights_script(),
            db_incremental_field_last_value=watermark,
            should_use_incremental_field=True,
        )

        assert result.raised is None
        windows = _requested_windows(result.requests)
        assert windows[0]["since"] == "2025-07-22"
        assert windows[-1]["until"] == "2026-07-20"
        for previous, current in zip(windows, windows[1:]):
            assert date.fromisoformat(current["since"]) == date.fromisoformat(previous["until"]) + timedelta(days=1)
        assert all(
            (date.fromisoformat(window["until"]) - date.fromisoformat(window["since"])).days < 30 for window in windows
        )

    @parameterized.expand(
        [
            ("campaign_inside_history", [{"id": "cmpn_1", "created_at": 1777075200}], "2026-04-25"),
            ("iso_created_at", [{"id": "cmpn_1", "created_at": "2026-04-25T10:00:00Z"}], "2026-04-25"),
            (
                "draft_before_published_campaign",
                [
                    {"id": "cmpn_draft", "created_at": 1776902400},
                    {"id": "cmpn_1", "created_at": 1777075200, "start_time": 1777161600},
                ],
                "2026-04-26",
            ),
            ("no_campaign_yet", [], "2026-07-20"),
            ("campaign_without_created_at", [{"id": "cmpn_1"}], "2025-07-22"),
        ]
    )
    @time_machine.travel("2026-07-21", tick=False)
    def test_first_sync_starts_at_the_oldest_campaign(
        self, _name: str, campaigns: list[dict[str, Any]], expected_since: str
    ) -> None:
        result = _driver().run("campaign_insights", _insights_script(campaigns=campaigns))

        assert result.raised is None
        windows = _requested_windows(result.requests)
        assert windows[0]["since"] == expected_since
        assert windows[-1]["until"] == "2026-07-20"

    @time_machine.travel("2026-07-21", tick=False)
    def test_first_window_moves_start_forward_when_api_rejects_pre_delivery_range(self) -> None:
        rejected = ScriptedResponse(status=400, json={"error": {"code": "server_error"}})
        result = _driver().run(
            "campaign_insights",
            _insights_script(
                rejected,
                rejected,
                _page([{"id": "b1", "start_time": 1, "end_time": 2}], has_more=False),
                campaigns=[{"id": "cmpn_1", "created_at": 1777161600}],
            ),
        )

        assert result.raised is None
        assert len(result.rows) == 1
        windows = _requested_windows(result.requests)
        assert [window["since"] for window in windows[:3]] == ["2026-04-26", "2026-04-27", "2026-04-28"]

    @time_machine.travel("2026-07-21", tick=False)
    def test_resume_reuses_the_pinned_window_with_the_saved_cursor(self) -> None:
        # A cursor is only valid for the result set it was issued for — recomputing `until` as a
        # later day on resume would pair it with a different window.
        resume = OpenAIAdsResumeConfig(cursor="b1", since="2026-06-01", until="2026-07-18")
        result = _driver().run(
            "campaign_insights",
            [
                ScriptedResponse(json={"currency_code": "EUR"}),
                _page([], has_more=False),
                _page([], has_more=False),
            ],
            resume_state=resume,
        )

        assert result.raised is None
        assert result.requests[1].param("after") == "b1"
        windows = [json.loads(request.param("time_ranges[]") or "null") for request in result.requests[1:]]
        assert [(window["since"], window["until"]) for window in windows] == [
            ("2026-06-01", "2026-07-18"),
            ("2026-07-19", "2026-07-20"),
        ]
        assert result.requests[2].param("after") is None

    def test_missing_account_currency_stops_sync(self) -> None:
        result = _driver().run("campaign_insights", [ScriptedResponse(json={"id": "account_example"})])

        assert isinstance(result.raised, ValueError)
        assert "account currency" in str(result.raised)
        assert result.paths == ["/v1/ad_account"]


class TestForbiddenResponses:
    @parameterized.expand(
        [
            ("entity_list", "campaigns", "server_error", False),
            ("fan_out", "ads", "server_error", False),
            ("insights_currency_lookup", "campaign_insights", "server_error", False),
            ("permission_code", "campaigns", "permission_denied", True),
            ("no_error_code", "ads", None, True),
        ]
    )
    def test_403_disables_the_schema_only_without_a_server_error_code(
        self, _name: str, endpoint: str, code: str | None, disables: bool
    ) -> None:
        source = OpenAIAdsSource()
        body = {"error": {"code": code}} if code is not None else {}
        result = _driver().run(endpoint, always(ScriptedResponse(status=403, json=body)))

        assert result.raised is not None
        error = str(result.raised)
        assert error_message_matches(error, source.get_non_retryable_errors()) is disables
        assert error_message_matches(error, source.get_retryable_errors()) is not disables


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("forbidden_scope", 403, True, None),
        ]
    )
    def test_status_mapping(self, _name: str, status: int, expected: bool, message_fragment: str | None) -> None:
        # 403 is accepted at create time (a real key with restricted access); 401 means a bad key.
        # A 5xx says nothing about the key, so it must not read as a rejected credential.
        with scripted_network(always(ScriptedResponse(status=status))) as network:
            is_valid, message = validate_credentials("oa-ads-test")
        assert {request.path for request in network.requests_log} == {"/v1/campaigns"}
        assert network.requests_log[0].path == "/v1/campaigns"
        assert network.requests_log[0].param("limit") == "1"
        assert is_valid is expected
        if message_fragment is None:
            assert message is None
        else:
            assert message is not None and message_fragment in message

    @parameterized.expand(
        [
            ("trailing_newline", "oa-ads-test\n"),
            ("leading_space", " oa-ads-test"),
            ("inner_space", "oa-ads test"),
            ("zero_width_space", "oa-ads-test\u200b"),
            ("curly_quote", "\u201coa-ads-test\u201d"),
            ("control_character", "oa-ads-test\x00"),
        ]
    )
    def test_key_with_unsupported_character_is_rejected_before_probing(self, _name: str, api_key: str) -> None:
        with scripted_network(always(ScriptedResponse(status=200))) as network:
            is_valid, message = validate_credentials(api_key)
        assert network.requests_log == []
        assert is_valid is False
        assert message is not None and "unsupported character" in message

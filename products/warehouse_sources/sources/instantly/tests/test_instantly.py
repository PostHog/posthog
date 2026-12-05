from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any

import pytest
from unittest import mock

from requests import Request

from products.warehouse_sources.sources.instantly.instantly import (
    SYNC_REQUEST_TIMEOUT_SECONDS,
    WEBHOOK_PLAN_ERROR,
    WEBHOOK_SECRET_HEADER,
    InstantlyCursorPaginator,
    InstantlyResumeConfig,
    InstantlyThrottledCursorPaginator,
    _format_incremental_date,
    _format_incremental_timestamp,
    _probe_endpoint,
    _webhook_events_table_transformer,
    create_webhook,
    delete_webhook,
    get_endpoint_permissions,
    get_resource,
    instantly_source,
    validate_credentials,
)
from products.warehouse_sources.sources.instantly.settings import ANALYTICS_HISTORY_START_DATE, PROBE_PARENT_ID
from products.warehouse_sources.sources.sdk.internals import table_from_py_list

MODULE = "products.warehouse_sources.sources.instantly.instantly"


class _FakeClient:
    def __init__(self, pages_by_path: dict[str, list[Any]]):
        self.pages_by_path = pages_by_path
        self.calls: list[tuple[str, dict]] = []
        self.json_bodies: list[dict] = []

    def paginate(self, *, path, paginator, data_selector, params=None, method="get", json=None):
        if json is not None:
            self.json_bodies.append(json)
            pages = self.pages_by_path.get(path, [])
            yield pages[len(self.json_bodies) - 1] if len(self.json_bodies) <= len(pages) else {}
            return
        self.calls.append((path, params))
        yield from self.pages_by_path.get(path, [])


def _response(body=None, status_code=200):
    response = mock.MagicMock()
    response.status_code = status_code
    response.ok = status_code < 400
    response.json.return_value = body
    return response


def _endpoint_config(resource) -> dict:
    endpoint = resource["endpoint"]
    assert isinstance(endpoint, dict)
    return endpoint


class TestInstantly:
    def test_paginator_follows_next_starting_after_in_query(self):
        paginator = InstantlyCursorPaginator()
        request = Request(method="GET", url="https://api.instantly.ai/api/v2/campaigns", params={"limit": 100})
        items = [{"id": "a"}]

        paginator.update_state(_response({"items": items, "next_starting_after": "cur-1"}), items)
        paginator.update_request(request)

        assert paginator.has_next_page
        assert request.params["starting_after"] == "cur-1"

    def test_paginator_follows_cursor_in_json_body_for_post_endpoints(self):
        paginator = InstantlyCursorPaginator(use_json_body=True)
        request = Request(method="POST", url="https://api.instantly.ai/api/v2/leads/list", json={"limit": 100})
        items = [{"id": "a"}]

        paginator.update_state(_response({"items": items, "next_starting_after": "cur-1"}), items)
        paginator.update_request(request)

        assert request.json is not None
        assert request.json["starting_after"] == "cur-1"
        assert "starting_after" not in (request.params or {})

    @pytest.mark.parametrize(
        "body,data",
        [
            # Empty page, even with a cursor still present.
            ({"items": [], "next_starting_after": "cur-1"}, []),
            # No cursor in the body.
            ({"items": [{"id": "a"}]}, [{"id": "a"}]),
        ],
    )
    def test_paginator_stops(self, body, data):
        paginator = InstantlyCursorPaginator()

        paginator.update_state(_response(body), data)

        assert not paginator.has_next_page

    def test_paginator_stops_on_non_advancing_cursor(self):
        # If the API echoed the same cursor forever we'd otherwise refetch the same page endlessly.
        paginator = InstantlyCursorPaginator()
        items = [{"id": "a"}]

        paginator.update_state(_response({"items": items, "next_starting_after": "cur-1"}), items)
        assert paginator.has_next_page
        paginator.update_state(_response({"items": items, "next_starting_after": "cur-1"}), items)

        assert not paginator.has_next_page

    def test_paginator_resume_state_roundtrip(self):
        paginator = InstantlyCursorPaginator()
        items = [{"id": "a"}]
        paginator.update_state(_response({"items": items, "next_starting_after": "cur-9"}), items)

        state = paginator.get_resume_state()
        assert state == {"cursor": "cur-9"}

        resumed = InstantlyCursorPaginator()
        resumed.set_resume_state(state)
        request = Request(method="GET", url="https://api.instantly.ai/api/v2/campaigns", params={})
        resumed.init_request(request)

        assert request.params["starting_after"] == "cur-9"

    @mock.patch(f"{MODULE}.time.sleep")
    def test_throttled_paginator_waits_only_between_pages(self, mock_sleep):
        paginator = InstantlyThrottledCursorPaginator(3.0)
        request = Request(method="GET", url="https://api.instantly.ai/api/v2/emails", params={})
        items = [{"id": "a"}]

        paginator.update_state(_response({"items": items, "next_starting_after": "cur-1"}), items)
        paginator.update_request(request)
        assert mock_sleep.call_count == 1

        paginator.update_state(_response({"items": items}), items)
        paginator.update_request(request)
        assert mock_sleep.call_count == 1

    @pytest.mark.parametrize(
        "endpoint,filter_param,cursor_path,formatted_last_value",
        [
            ("emails", "min_timestamp_created", "timestamp_created", "2026-01-02T03:04:05+00:00"),
            # The audit log filter takes a date, so the watermark's day is synced again and merged.
            ("audit_logs", "start_date", "timestamp", "2026-01-02"),
        ],
    )
    def test_resource_sends_incremental_filter_only_when_enabled(
        self, endpoint, filter_param, cursor_path, formatted_last_value
    ):
        incremental = get_resource(endpoint, True)
        full_refresh = get_resource(endpoint, False)

        incremental_param = _endpoint_config(incremental)["params"][filter_param]
        assert incremental_param["type"] == "incremental"
        assert incremental_param["cursor_path"] == cursor_path
        assert incremental_param["convert"](datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == formatted_last_value
        assert incremental["write_disposition"] == {"disposition": "merge", "strategy": "upsert"}

        assert filter_param not in _endpoint_config(full_refresh)["params"]
        assert full_refresh["write_disposition"] == "replace"

    def test_emails_resource_requests_ascending_order(self):
        # sort_order=asc keeps arrival order matching sort_mode="asc" for watermark checkpointing.
        assert _endpoint_config(get_resource("emails", True))["params"]["sort_order"] == "asc"

    def test_leads_resource_is_post_with_json_body(self):
        endpoint = _endpoint_config(get_resource("leads", False))

        assert endpoint["method"] == "POST"
        assert endpoint["json"] == {"limit": 100}
        assert "params" not in endpoint

    def test_analytics_resources_are_single_page_bare_arrays(self):
        endpoint = _endpoint_config(get_resource("campaign_analytics", False))

        assert endpoint["paginator"] == "single_page"
        assert "data_selector" not in endpoint

    @pytest.mark.parametrize(
        "value,expected",
        [
            (datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), "2026-01-02T03:04:05+00:00"),
            ("2026-01-02T03:04:05.000Z", "2026-01-02T03:04:05.000Z"),
        ],
    )
    def test_format_incremental_timestamp(self, value, expected):
        assert _format_incremental_timestamp(value) == expected

    @pytest.mark.parametrize(
        "value,expected",
        [
            (date(2026, 1, 2), "2026-01-02"),
            (datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), "2026-01-02"),
            ("2026-01-02", "2026-01-02"),
            ("2026-01-02T00:00:00", "2026-01-02"),
        ],
    )
    def test_format_incremental_date(self, value, expected):
        assert _format_incremental_date(value) == expected

    @pytest.mark.parametrize(
        "endpoint,parent_path,child_path,child_page,expected_params,expected_rows",
        [
            (
                "campaign_step_analytics",
                "/api/v2/campaigns",
                "/api/v2/campaigns/analytics/steps",
                [{"step": "1", "variant": "0", "sent": 5}],
                {"include_opportunities_count": "true", "campaign_id": "c-1"},
                # Step rows carry no campaign id, so the fan-out stamps it for the composite key.
                [{"step": "1", "variant": "0", "sent": 5, "campaign_id": "c-1"}],
            ),
            (
                "subsequences",
                "/api/v2/campaigns",
                "/api/v2/subsequences",
                [{"id": "s-1", "parent_campaign": "c-1"}],
                {"limit": 100, "parent_campaign": "c-1"},
                [{"id": "s-1", "parent_campaign": "c-1"}],
            ),
            (
                "inbox_placement_analytics",
                "/api/v2/inbox-placement-tests",
                "/api/v2/inbox-placement-analytics",
                [{"id": "a-1", "test_id": "c-1", "is_spam": False}],
                {"limit": 100, "test_id": "c-1"},
                [{"id": "a-1", "test_id": "c-1", "is_spam": False}],
            ),
            (
                "inbox_placement_reports",
                "/api/v2/inbox-placement-tests",
                "/api/v2/inbox-placement-reports",
                [{"id": "r-1", "test_id": "c-1", "spam_assassin_score": 1.5}],
                {"limit": 100, "test_id": "c-1"},
                [{"id": "r-1", "test_id": "c-1", "spam_assassin_score": 1.5}],
            ),
            (
                "lead_list_verification_stats",
                "/api/v2/lead-lists",
                # The parent id goes into the path, not the query string.
                "/api/v2/lead-lists/c-1/verification-stats",
                [{"stats": {"verified": 7, "invalid": 2}, "total_leads": 9}],
                {},
                [{"stats": {"verified": 7, "invalid": 2}, "total_leads": 9, "lead_list_id": "c-1"}],
            ),
            (
                "campaign_sending_status",
                "/api/v2/campaigns",
                "/api/v2/campaigns/c-1/sending-status",
                [
                    {
                        "diagnostics": {"campaign_id": "c-1", "status": "daily_limit_met", "leads_status": {"ok": 1}},
                        "summary": {"status": "daily_limit_met"},
                    }
                ],
                {},
                # The diagnostics members become columns; summary stays one JSON column.
                [
                    {
                        "campaign_id": "c-1",
                        "status": "daily_limit_met",
                        "leads_status": {"ok": 1},
                        "summary": {"status": "daily_limit_met"},
                    }
                ],
            ),
            (
                "campaign_sending_status",
                "/api/v2/campaigns",
                "/api/v2/campaigns/c-1/sending-status",
                # The API returns null for both fields when it has no status data yet.
                [{"diagnostics": None, "summary": None}],
                {},
                [{"diagnostics": None, "summary": None, "campaign_id": "c-1"}],
            ),
        ],
    )
    def test_fanout_scopes_each_request_to_one_parent(
        self, endpoint, parent_path, child_path, child_page, expected_params, expected_rows
    ):
        client = _FakeClient(
            {
                parent_path: [[{"id": "c-1"}, {"name": "no id"}]],
                child_path: [child_page],
            }
        )

        with mock.patch(f"{MODULE}._make_client", return_value=client):
            response = instantly_source(
                api_key="key", endpoint=endpoint, team_id=1, job_id="job", resumable_source_manager=mock.MagicMock()
            )
            items = response.items()
            assert isinstance(items, Iterable)
            pages = list(items)

        assert pages == [expected_rows]
        # The fan-out keeps no cursor, so the pipeline must not treat the run as resumable.
        assert response.supports_resume is False
        # A parent without an id is skipped rather than sent as an unscoped request.
        assert client.calls == [(parent_path, {"limit": 100}), (child_path, expected_params)]

    def test_account_campaign_mappings_fan_out_over_account_emails_in_path(self):
        client = _FakeClient(
            {
                "/api/v2/accounts": [[{"email": "sender+a@example.com"}, {"id": "no-email"}]],
                "/api/v2/account-campaign-mappings/sender%2Ba%40example.com": [
                    [{"campaign_id": "c-1", "campaign_name": "Launch", "status": 1}],
                    [{"campaign_id": "c-2", "campaign_name": "Follow-up", "status": 2}],
                ],
            }
        )

        with mock.patch(f"{MODULE}._make_client", return_value=client):
            response = instantly_source(
                api_key="key",
                endpoint="account_campaign_mappings",
                team_id=1,
                job_id="job",
                resumable_source_manager=mock.MagicMock(),
            )
            items = response.items()
            assert isinstance(items, Iterable)
            pages = list(items)

        # Mapping rows carry no account, so each row gets the email for the composite key.
        assert pages == [
            [{"campaign_id": "c-1", "campaign_name": "Launch", "status": 1, "email": "sender+a@example.com"}],
            [{"campaign_id": "c-2", "campaign_name": "Follow-up", "status": 2, "email": "sender+a@example.com"}],
        ]
        assert response.primary_keys == ["email", "campaign_id"]
        assert client.calls == [
            ("/api/v2/accounts", {"limit": 100}),
            ("/api/v2/account-campaign-mappings/sender%2Ba%40example.com", {"limit": 100}),
        ]

    def test_account_warmup_analytics_batches_account_emails_and_flattens_stats(self):
        accounts = [{"email": f"sender{i}@example.com"} for i in range(101)] + [{"name": "no email"}]
        stats = {"sent": 10, "received": 9, "landed_inbox": 8, "landed_spam": 1, "health_score": 90}
        client = _FakeClient(
            {
                "/api/v2/accounts": [accounts],
                "/api/v2/accounts/warmup-analytics": [
                    {"sender0@example.com": stats, "sender1@example.com": None},
                    # An empty aggregate_data (no warmup history) yields no rows.
                    {},
                ],
            }
        )

        with mock.patch(f"{MODULE}._make_client", return_value=client):
            response = instantly_source(
                api_key="key",
                endpoint="account_warmup_analytics",
                team_id=1,
                job_id="job",
                resumable_source_manager=mock.MagicMock(),
            )
            items = response.items()
            assert isinstance(items, Iterable)
            pages = list(items)

        # The API takes at most 100 emails per request; an account without an email is not sent.
        assert [len(body["emails"]) for body in client.json_bodies] == [100, 1]
        assert client.json_bodies[1] == {"emails": ["sender100@example.com"]}
        assert pages == [[{**stats, "email": "sender0@example.com"}]]
        assert response.supports_resume is False

    def test_account_daily_analytics_windows_by_start_date_and_sorts_rows(self):
        rows = [
            {"date": "2026-03-05", "email_account": "a@example.com"},
            {"date": "2026-03-04", "email_account": "b@example.com"},
        ]
        client = _FakeClient({"/api/v2/accounts/analytics/daily": [rows]})

        with (
            mock.patch(f"{MODULE}._make_client", return_value=client),
            mock.patch(f"{MODULE}._today", return_value=date(2026, 3, 10)),
        ):
            response = instantly_source(
                api_key="key",
                endpoint="account_daily_analytics",
                team_id=1,
                job_id="job",
                resumable_source_manager=mock.MagicMock(),
                should_use_incremental_field=True,
                db_incremental_field_last_value=date(2026, 3, 4),
            )
            items = response.items()
            assert isinstance(items, Iterable)
            pages = list(items)

        # The incremental watermark is within one window of "today", so this collapses to a
        # single bounded request instead of a chunked walk.
        assert client.calls == [
            ("/api/v2/accounts/analytics/daily", {"start_date": "2026-03-04", "end_date": "2026-03-10"})
        ]
        # Ascending date order keeps the asc incremental watermark from skipping unwritten days.
        assert [row["date"] for row in pages[0]] == ["2026-03-04", "2026-03-05"]
        assert response.primary_keys == ["date", "email_account"]

    @pytest.mark.parametrize("should_use_incremental_field", [False, True])
    def test_account_daily_analytics_full_refresh_splits_into_bounded_windows(self, should_use_incremental_field):
        client = _FakeClient({"/api/v2/accounts/analytics/daily": [[]]})

        with (
            mock.patch(f"{MODULE}._make_client", return_value=client),
            mock.patch(f"{MODULE}._today", return_value=date(2020, 4, 15)),
        ):
            response = instantly_source(
                api_key="key",
                endpoint="account_daily_analytics",
                team_id=1,
                job_id="job",
                resumable_source_manager=mock.MagicMock(),
                should_use_incremental_field=should_use_incremental_field,
                db_incremental_field_last_value=None,
            )
            items = response.items()
            assert isinstance(items, Iterable)
            list(items)

        assert client.calls == [
            (
                "/api/v2/accounts/analytics/daily",
                {"start_date": ANALYTICS_HISTORY_START_DATE, "end_date": "2020-01-31"},
            ),
            ("/api/v2/accounts/analytics/daily", {"start_date": "2020-02-01", "end_date": "2020-03-02"}),
            ("/api/v2/accounts/analytics/daily", {"start_date": "2020-03-03", "end_date": "2020-04-02"}),
            ("/api/v2/accounts/analytics/daily", {"start_date": "2020-04-03", "end_date": "2020-04-15"}),
        ]

    @pytest.mark.parametrize(
        "endpoint,expected_url,expected_params",
        [
            (
                "subsequences",
                "https://api.instantly.ai/api/v2/subsequences",
                {"limit": 1, "parent_campaign": PROBE_PARENT_ID},
            ),
            (
                "inbox_placement_reports",
                "https://api.instantly.ai/api/v2/inbox-placement-reports",
                {"limit": 1, "test_id": PROBE_PARENT_ID},
            ),
            # Warmup analytics needs account emails in a POST body; /accounts checks the same scope.
            ("account_warmup_analytics", "https://api.instantly.ai/api/v2/accounts", {"limit": 1}),
            # Verification stats need a real lead list id in the path; /lead-lists checks the same scope.
            ("lead_list_verification_stats", "https://api.instantly.ai/api/v2/lead-lists", {"limit": 1}),
            ("account_campaign_mappings", "https://api.instantly.ai/api/v2/accounts", {"limit": 1}),
            ("campaign_sending_status", "https://api.instantly.ai/api/v2/campaigns", {"limit": 1}),
            # Billing endpoints take no query params, so the analytics window must not be sent.
            ("workspace_plan_details", "https://api.instantly.ai/api/v2/workspace-billing/plan-details", None),
            (
                "workspace_subscriptions",
                "https://api.instantly.ai/api/v2/workspace-billing/subscription-details",
                None,
            ),
        ],
    )
    def test_probe_sends_required_params(self, endpoint, expected_url, expected_params):
        session = mock.MagicMock()

        _probe_endpoint(session, endpoint)

        session.post.assert_not_called()
        assert session.get.call_args.args[0] == expected_url
        assert session.get.call_args.kwargs.get("params") == expected_params

    @pytest.mark.parametrize(
        "endpoint,expected_primary_keys,expected_partition_mode,expected_sort_mode",
        [
            ("campaigns", ["id"], "datetime", "asc"),
            ("accounts", ["email"], "datetime", "asc"),
            ("campaign_analytics", ["campaign_id"], None, "asc"),
            # Audit log order is undocumented, so the watermark must only move when the run ends.
            ("audit_logs", ["id"], "datetime", "desc"),
        ],
    )
    @mock.patch(f"{MODULE}.rest_api_resource")
    def test_source_response_per_endpoint(
        self, mock_resource, endpoint, expected_primary_keys, expected_partition_mode, expected_sort_mode
    ):
        manager = mock.MagicMock()
        manager.can_resume.return_value = False

        response = instantly_source(
            api_key="key",
            endpoint=endpoint,
            team_id=1,
            job_id="job",
            resumable_source_manager=manager,
        )

        assert response.name == endpoint
        assert response.primary_keys == expected_primary_keys
        assert response.partition_mode == expected_partition_mode
        assert response.sort_mode == expected_sort_mode
        rest_config = mock_resource.call_args.args[0]
        assert rest_config["client"]["request_timeout"] == SYNC_REQUEST_TIMEOUT_SECONDS

    @mock.patch(f"{MODULE}.rest_api_resource")
    def test_resume_state_seeds_paginator_and_saves_after_batches(self, mock_resource):
        manager = mock.MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = InstantlyResumeConfig(cursor="saved-cursor")

        instantly_source(
            api_key="key",
            endpoint="campaigns",
            team_id=1,
            job_id="job",
            resumable_source_manager=manager,
        )

        kwargs = mock_resource.call_args.kwargs
        assert kwargs["initial_paginator_state"] == {"cursor": "saved-cursor"}

        save_checkpoint = kwargs["resume_hook"]
        save_checkpoint({"cursor": "next-cursor"})
        manager.save_state.assert_called_once_with(InstantlyResumeConfig(cursor="next-cursor"))

        # A None/exhausted state must not clobber the checkpoint.
        save_checkpoint(None)
        assert manager.save_state.call_count == 1

    def test_webhook_events_source_is_webhook_only_and_empty_without_webhook(self):
        webhook_manager = mock.MagicMock()
        webhook_manager.webhook_enabled = mock.AsyncMock(return_value=False)

        response = instantly_source(
            api_key="key",
            endpoint="webhook_events",
            team_id=1,
            job_id="job",
            resumable_source_manager=mock.MagicMock(),
            webhook_source_manager=webhook_manager,
        )

        assert response.webhook_only is True
        assert response.primary_keys == ["event_id"]
        items = response.items()
        assert isinstance(items, Iterable)
        assert list(items) == []

    def test_webhook_events_transformer_stamps_event_id_and_dedupes(self):
        payload = {"event_type": "email_sent", "lead_email": "a@b.com", "timestamp": "2026-01-01T00:00:00Z"}
        other = {"event_type": "reply_received", "lead_email": "a@b.com", "timestamp": "2026-01-02T00:00:00Z"}
        table = table_from_py_list([dict(payload), dict(payload), dict(other)])

        result = _webhook_events_table_transformer(table)
        rows = result.to_pylist()

        assert len(rows) == 2
        assert all(row["event_id"] for row in rows)
        # Redelivered payloads hash to the same id so delta merge collapses them across syncs too.
        rerun = _webhook_events_table_transformer(table_from_py_list([dict(payload)])).to_pylist()
        assert rerun[0]["event_id"] == rows[0]["event_id"]

    @pytest.mark.parametrize(
        "status_code,schema_name,expected_valid",
        [
            (200, None, True),
            (401, None, False),
            (402, None, False),
            # A 403 at source-create means a valid but scoped key — must not block the source.
            (403, None, True),
            (403, "emails", False),
            (200, "emails", True),
        ],
    )
    @mock.patch(f"{MODULE}._probe_endpoint")
    @mock.patch(f"{MODULE}._make_session")
    def test_validate_credentials_status_mapping(
        self, mock_session, mock_probe, status_code, schema_name, expected_valid
    ):
        mock_probe.return_value = _response({"message": "Forbidden"}, status_code=status_code)

        valid, error = validate_credentials("key", schema_name)

        assert valid is expected_valid
        assert (error is None) is expected_valid

    @mock.patch(f"{MODULE}._probe_endpoint")
    @mock.patch(f"{MODULE}._make_session")
    def test_get_endpoint_permissions_flags_only_real_denials(self, mock_session, mock_probe):
        def probe(session, endpoint):
            if endpoint == "emails":
                return _response({"message": "Missing scope: emails:read"}, status_code=403)
            if endpoint == "leads":
                raise ConnectionError("boom")
            return _response({"items": []}, status_code=200)

        mock_probe.side_effect = probe

        permissions = get_endpoint_permissions("key", ["campaigns", "emails", "leads"])

        assert permissions["campaigns"] is None
        assert permissions["emails"] == "Missing scope: emails:read"
        # A network blip is not a permission denial.
        assert permissions["leads"] is None

    @mock.patch(f"{MODULE}._find_webhook_by_url", return_value=None)
    @mock.patch(f"{MODULE}._make_session")
    def test_create_webhook_subscribes_all_events_with_secret_header(self, mock_session, mock_find):
        session = mock_session.return_value
        session.post.return_value = _response({"id": "wh-1"}, status_code=200)

        result = create_webhook("key", "https://ph/webhook", mock.MagicMock())

        assert result.success is True
        body = session.post.call_args.kwargs["json"]
        assert body["target_hook_url"] == "https://ph/webhook"
        assert body["event_type"] == "all_events"
        secret = body["headers"][WEBHOOK_SECRET_HEADER]
        assert result.extra_inputs == {"signing_secret": secret}

    @mock.patch(f"{MODULE}._find_webhook_by_url", return_value={"id": "wh-1", "target_hook_url": "https://ph/webhook"})
    @mock.patch(f"{MODULE}._make_session")
    def test_create_webhook_reconciles_existing_webhook_instead_of_duplicating(self, mock_session, mock_find):
        session = mock_session.return_value
        session.patch.return_value = _response({"id": "wh-1"}, status_code=200)

        result = create_webhook("key", "https://ph/webhook", mock.MagicMock())

        assert result.success is True
        session.post.assert_not_called()
        assert "/webhooks/wh-1" in session.patch.call_args.args[0]

    @mock.patch(f"{MODULE}._find_webhook_by_url", return_value=None)
    @mock.patch(f"{MODULE}._make_session")
    def test_create_webhook_surfaces_plan_gating(self, mock_session, mock_find):
        session = mock_session.return_value
        session.post.return_value = _response({"message": "Workspace does not have an active paid plan"}, 402)

        result = create_webhook("key", "https://ph/webhook", mock.MagicMock())

        assert result.success is False
        assert result.error == WEBHOOK_PLAN_ERROR

    @mock.patch(f"{MODULE}._find_webhook_by_url")
    @mock.patch(f"{MODULE}._make_session")
    def test_delete_webhook_is_idempotent(self, mock_session, mock_find):
        session = mock_session.return_value
        mock_find.return_value = None

        assert delete_webhook("key", "https://ph/webhook", mock.MagicMock()).success is True
        session.delete.assert_not_called()

        mock_find.return_value = {"id": "wh-1"}
        session.delete.return_value = _response(None, status_code=200)
        assert delete_webhook("key", "https://ph/webhook", mock.MagicMock()).success is True
        assert "/webhooks/wh-1" in session.delete.call_args.args[0]

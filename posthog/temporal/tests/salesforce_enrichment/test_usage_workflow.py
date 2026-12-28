import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import SimpleTestCase, TestCase

from parameterized import parameterized
from temporalio.exceptions import ActivityError, ApplicationError

from posthog.temporal.salesforce_enrichment.usage_workflow import (
    EnrichPageResult,
    OrgRegionOutcome,
    SalesforceAccountRegion,
    SalesforceUsageEnrichmentWorkflow,
    UsageEnrichmentInputs,
    UsageEnrichmentState,
    cache_org_mappings_activity,
    decide_org_region,
    enrich_org_page_activity,
    prepare_salesforce_update_record,
)

from ee.billing.salesforce_enrichment.constants import ORG_MAPPINGS_CACHE_MISSING_ERROR_TYPE
from ee.billing.salesforce_enrichment.redis_cache import OrgMappingsCacheMissingError
from ee.billing.salesforce_enrichment.usage_signals import UsageSignals


async def mock_to_thread(fn, *args, **kwargs):
    """Mock asyncio.to_thread that returns an awaitable."""
    return fn(*args, **kwargs)


class TestUsageEnrichmentInputs(SimpleTestCase):
    def test_default_values(self):
        inputs = UsageEnrichmentInputs()

        assert inputs.batch_size == 100
        assert inputs.max_orgs is None
        assert inputs.specific_org_id is None

    def test_with_values(self):
        inputs = UsageEnrichmentInputs(
            batch_size=50,
            max_orgs=1000,
            specific_org_id="org-123",
        )

        assert inputs.batch_size == 50
        assert inputs.max_orgs == 1000
        assert inputs.specific_org_id == "org-123"


class TestPrepareSalesforceUpdateRecord(SimpleTestCase):
    def test_basic_signals(self):
        signals = UsageSignals(
            total_events_7d=10000,
            events_avg_daily_7d=1428.57,
            products_activated_7d=["analytics", "recordings"],
            events_7d_momentum=15.5,
            total_events_30d=50000,
            events_avg_daily_30d=1666.67,
            products_activated_30d=["analytics", "recordings", "feature_flags"],
            events_30d_momentum=-5.0,
        )

        record = prepare_salesforce_update_record("001ABC123", signals)

        assert record["Id"] == "001ABC123"
        assert record["posthog_total_events_7d__c"] == 10000
        assert record["posthog_events_avg_daily_7d__c"] == 1428.57
        assert record["posthog_products_7d__c"] == "analytics,recordings"
        assert record["posthog_events_7d_momentum__c"] == 15.5
        assert record["posthog_total_events_30d__c"] == 50000
        assert record["posthog_events_avg_daily_30d__c"] == 1666.67
        assert record["posthog_products_30d__c"] == "analytics,feature_flags,recordings"
        assert record["posthog_events_30d_momentum__c"] == -5.0

    def test_none_values_excluded(self):
        signals = UsageSignals(
            total_events_7d=10000,
            events_avg_daily_7d=None,
        )

        record = prepare_salesforce_update_record("001ABC123", signals)

        assert record["Id"] == "001ABC123"
        assert record["posthog_total_events_7d__c"] == 10000
        assert "posthog_events_avg_daily_7d__c" not in record

    def test_empty_products_list(self):
        signals = UsageSignals(
            products_activated_7d=[],
            products_activated_30d=[],
        )

        record = prepare_salesforce_update_record("001ABC123", signals)

        assert record["posthog_products_7d__c"] == ""
        assert record["posthog_products_30d__c"] == ""

    def test_zero_events_included(self):
        signals = UsageSignals(
            total_events_7d=0,
            total_events_30d=0,
        )

        record = prepare_salesforce_update_record("001ABC123", signals)

        assert record["posthog_total_events_7d__c"] == 0
        assert record["posthog_total_events_30d__c"] == 0

    @parameterized.expand(
        [
            ("7d_capped", "events_7d_momentum", "posthog_events_7d_momentum__c", 250_000.0, 99_999.99),
            ("30d_capped", "events_30d_momentum", "posthog_events_30d_momentum__c", 1_000_000.0, 99_999.99),
            ("7d_cleared", "events_7d_momentum", "posthog_events_7d_momentum__c", None, None),
            ("30d_cleared", "events_30d_momentum", "posthog_events_30d_momentum__c", None, None),
        ]
    )
    def test_momentum_capped_or_cleared(self, _name, attr, sf_field, momentum, expected):
        signals = UsageSignals(**{attr: momentum})

        record = prepare_salesforce_update_record("001ABC123", signals)

        assert record[sf_field] == expected


class TestDecideOrgRegion(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "fills_empty_region",
                "US",
                SalesforceAccountRegion(posthog_org_id="org-a", region=None),
                OrgRegionOutcome.FILL,
            ),
            (
                "fills_when_stamp_differs_only_in_case_and_spaces",
                "EU",
                SalesforceAccountRegion(posthog_org_id=" ORG-A ", region=None),
                OrgRegionOutcome.FILL,
            ),
            (
                "keeps_matching_region",
                "US",
                SalesforceAccountRegion(posthog_org_id="org-a", region="US"),
                OrgRegionOutcome.MATCHES,
            ),
            (
                "replaces_a_different_region",
                "US",
                SalesforceAccountRegion(posthog_org_id="org-a", region="EU"),
                OrgRegionOutcome.REPLACE,
            ),
            (
                "skips_account_restamped_since_cache",
                "US",
                SalesforceAccountRegion(posthog_org_id="org-b", region=None),
                OrgRegionOutcome.RESTAMPED,
            ),
            ("skips_account_gone_since_cache", "US", None, OrgRegionOutcome.RESTAMPED),
        ]
    )
    def test_decide_org_region(self, _name, billing_region, current, expected):
        assert decide_org_region("org-a", billing_region, current) == expected


class TestWorkflowParseInputs(SimpleTestCase):
    def test_parse_inputs_valid_json(self):
        inputs = SalesforceUsageEnrichmentWorkflow.parse_inputs(['{"batch_size": 50}'])

        assert inputs.batch_size == 50
        assert inputs.max_orgs is None
        assert inputs.specific_org_id is None

    def test_parse_inputs_all_fields(self):
        inputs = SalesforceUsageEnrichmentWorkflow.parse_inputs(
            ['{"batch_size": 25, "max_orgs": 100, "specific_org_id": "org-123"}']
        )

        assert inputs.batch_size == 25
        assert inputs.max_orgs == 100
        assert inputs.specific_org_id == "org-123"

    def test_parse_inputs_empty_json(self):
        inputs = SalesforceUsageEnrichmentWorkflow.parse_inputs(["{}"])

        assert inputs.batch_size == 100
        assert inputs.max_orgs is None
        assert inputs.specific_org_id is None

    def test_parse_inputs_invalid_json_raises(self):
        with pytest.raises(json.JSONDecodeError):
            SalesforceUsageEnrichmentWorkflow.parse_inputs(["invalid"])


WORKFLOW_MODULE = "posthog.temporal.salesforce_enrichment.usage_workflow"
NOT_SENT = "<not sent>"


def _cache_missing_activity_error() -> ActivityError:
    error = ActivityError(
        "enrich page failed",
        scheduled_event_id=1,
        started_event_id=1,
        identity="",
        activity_type="enrich_org_page_activity",
        activity_id="1",
        retry_state=None,
    )
    error.__cause__ = ApplicationError(
        "Org mappings cache is missing or unreadable",
        type=ORG_MAPPINGS_CACHE_MISSING_ERROR_TYPE,
        non_retryable=True,
    )
    return error


class TestCacheOrgMappingsActivity(TestCase):
    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    @patch(f"{WORKFLOW_MODULE}.get_cached_org_mappings_count", new_callable=AsyncMock, return_value=100)
    async def test_cache_reused_when_exists(self, _mock_cache_count, _mock_close):
        result = await cache_org_mappings_activity()

        assert result["success"] is True
        assert result["total_mappings"] == 100
        assert result["cache_reused"] is True

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.store_org_mappings_in_redis", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_cached_org_mappings_count", new_callable=AsyncMock, return_value=None)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_queries_salesforce_on_cache_miss(self, _mock_close, _mock_cache_count, mock_sf_client, mock_store):
        mock_sf = MagicMock()
        mock_sf.query_all.return_value = {
            "records": [
                {"Id": "001ABC", "Posthog_Org_ID__c": "org-uuid-1"},
                {"Id": "001DEF", "Posthog_Org_ID__c": "org-uuid-2"},
                {"Id": "001GHI", "Posthog_Org_ID__c": None},  # Should be filtered out
            ]
        }
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await cache_org_mappings_activity()

        assert result["success"] is True
        assert result["total_mappings"] == 2
        assert "cache_reused" not in result

        mock_store.assert_called_once()
        stored_mappings = mock_store.call_args[0][0]
        assert len(stored_mappings) == 2
        assert stored_mappings[0]["posthog_org_id"] == "org-uuid-1"
        assert stored_mappings[1]["posthog_org_id"] == "org-uuid-2"

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.store_org_mappings_in_redis", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_cached_org_mappings_count", new_callable=AsyncMock, return_value=100)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_force_rebuild_replaces_existing_cache(
        self, _mock_close, _mock_cache_count, mock_sf_client, mock_store
    ):
        mock_sf = MagicMock()
        mock_sf.query_all.return_value = {"records": [{"Id": "001ABC", "Posthog_Org_ID__c": "org-uuid-1"}]}
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await cache_org_mappings_activity(force_rebuild=True)

        # A positive cached count must not short-circuit a forced rebuild.
        assert result["total_mappings"] == 1
        assert "cache_reused" not in result
        mock_store.assert_called_once()


class TestEnrichOrgPageActivity(TestCase):
    def setUp(self):
        regions_patcher = patch(f"{WORKFLOW_MODULE}.fetch_org_regions", return_value={})
        regions_patcher.start()
        self.addCleanup(regions_patcher.stop)

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_enriches_page_successfully(self, _mock_close, mock_get_page, mock_sf_client, _mock_heartbeat):
        mock_get_page.return_value = [
            {"salesforce_account_id": "001ABC", "posthog_org_id": "uuid-1"},
            {"salesforce_account_id": "001DEF", "posthog_org_id": "uuid-2"},
        ]

        mock_sf = MagicMock()
        mock_sf.bulk.Account.update.return_value = [
            {"id": "001ABC", "success": True},
            {"id": "001DEF", "success": True},
        ]
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await enrich_org_page_activity(0, 10000, 100)

        assert result.page_size == 2
        assert result.processed == 2
        assert result.updated == 2
        assert result.errors == []
        mock_get_page.assert_called_once_with(0, 10000)

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.fetch_org_regions", return_value={"uuid-1": "US"})
    @patch(f"{WORKFLOW_MODULE}.aggregate_usage_signals_for_orgs")
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_updates_every_account_that_shares_an_org(
        self, _mock_close, mock_get_page, mock_sf_client, mock_signals, _mock_regions, _mock_heartbeat
    ):
        mock_get_page.return_value = [
            {"salesforce_account_id": "001ABC", "posthog_org_id": "uuid-1"},
            {"salesforce_account_id": "001DEF", "posthog_org_id": "uuid-1"},
        ]
        mock_signals.return_value = {"uuid-1": UsageSignals(total_events_7d=700)}

        mock_sf = MagicMock()
        mock_sf.restful.return_value = {"fields": [{"name": "Posthog_Org_Region__c", "updateable": True}]}
        mock_sf.query_all.return_value = {
            "records": [
                {"Id": account_id, "Posthog_Org_ID__c": "uuid-1", "Posthog_Org_Region__c": None}
                for account_id in ("001ABC", "001DEF")
            ]
        }
        mock_sf.bulk.Account.update.side_effect = lambda records: [{"id": r["Id"], "success": True} for r in records]
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await enrich_org_page_activity(0, 10000, 100)

        records = {r["Id"]: r for call in mock_sf.bulk.Account.update.call_args_list for r in call.args[0]}
        assert {account_id: r["posthog_total_events_7d__c"] for account_id, r in records.items()} == {
            "001ABC": 700,
            "001DEF": 700,
        }
        assert {r["Posthog_Org_Region__c"] for r in records.values()} == {"US"}
        assert result.updated == 2
        assert result.regions_filled == 2
        mock_signals.assert_called_once_with(["uuid-1"])

    @parameterized.expand(
        [
            ("fills_empty_and_replaces_different", None, "US", "EU", 1, 1),
            ("field_not_writable_yet", "field_not_writable", NOT_SENT, NOT_SENT, 0, 0),
            ("billing_lookup_fails", "billing_lookup", NOT_SENT, NOT_SENT, 0, 0),
            ("account_reread_fails", "account_reread", NOT_SENT, NOT_SENT, 0, 0),
        ]
    )
    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.fetch_org_regions", return_value={"uuid-1": "US", "uuid-2": "EU"})
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_writes_billing_region_and_never_blocks_usage(
        self,
        _name,
        failure,
        expected_empty_region,
        expected_different_region,
        expected_filled,
        expected_replaced,
        _mock_close,
        mock_get_page,
        mock_sf_client,
        mock_regions,
        _mock_heartbeat,
    ):
        mock_get_page.return_value = [
            {"salesforce_account_id": "001ABC", "posthog_org_id": "uuid-1"},
            {"salesforce_account_id": "001DEF", "posthog_org_id": "uuid-2"},
            {"salesforce_account_id": "001GHI", "posthog_org_id": "uuid-3"},
        ]
        if failure == "billing_lookup":
            mock_regions.side_effect = Exception("duckgres unavailable")

        mock_sf = MagicMock()
        mock_sf.restful.return_value = {
            "fields": [{"name": "Posthog_Org_Region__c", "updateable": failure != "field_not_writable"}]
        }
        if failure == "account_reread":
            mock_sf.query_all.side_effect = Exception("Salesforce query failed")
        mock_sf.query_all.return_value = {
            "records": [
                {"Id": "001ABC", "Posthog_Org_ID__c": "uuid-1", "Posthog_Org_Region__c": None},
                {"Id": "001DEF", "Posthog_Org_ID__c": "uuid-2", "Posthog_Org_Region__c": "US"},
            ]
        }
        mock_sf.bulk.Account.update.return_value = [
            {"id": "001ABC", "success": True},
            {"id": "001DEF", "success": True},
            {"id": "001GHI", "success": True},
        ]
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await enrich_org_page_activity(0, 10000, 100)

        sent = {record["Id"]: record for record in mock_sf.bulk.Account.update.call_args[0][0]}
        assert sent["001ABC"].get("Posthog_Org_Region__c", NOT_SENT) == expected_empty_region
        assert sent["001DEF"].get("Posthog_Org_Region__c", NOT_SENT) == expected_different_region
        assert "Posthog_Org_Region__c" not in sent["001GHI"]
        assert result.updated == 3
        assert result.regions_filled == expected_filled
        assert result.regions_replaced == expected_replaced

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.fetch_org_regions", return_value={"uuid-1": "US"})
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_resends_usage_without_region_when_salesforce_rejects_the_record(
        self, _mock_close, mock_get_page, mock_sf_client, _mock_regions, _mock_heartbeat
    ):
        mock_get_page.return_value = [{"salesforce_account_id": "001ABC", "posthog_org_id": "uuid-1"}]

        mock_sf = MagicMock()
        mock_sf.restful.return_value = {"fields": [{"name": "Posthog_Org_Region__c", "updateable": True}]}
        mock_sf.query_all.return_value = {
            "records": [{"Id": "001ABC", "Posthog_Org_ID__c": "uuid-1", "Posthog_Org_Region__c": None}]
        }
        mock_sf.bulk.Account.update.side_effect = [
            [{"id": None, "success": False, "errors": ["bad value for restricted picklist field"]}],
            [{"id": "001ABC", "success": True}],
        ]
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await enrich_org_page_activity(0, 10000, 100)

        first_attempt, resend = (call.args[0] for call in mock_sf.bulk.Account.update.call_args_list)
        assert first_attempt[0]["Posthog_Org_Region__c"] == "US"
        assert "Posthog_Org_Region__c" not in resend[0]
        assert resend[0]["posthog_total_events_7d__c"] == 0
        assert result.updated == 1
        assert result.regions_filled == 0

    @parameterized.expand(
        [
            ("resend_raises", Exception("Salesforce timed out"), "Salesforce timed out"),
            ("resend_rejected", [{"id": None, "success": False, "errors": ["still bad"]}], "rejected 1 Accounts"),
        ]
    )
    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.fetch_org_regions", return_value={"uuid-1": "US"})
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_keeps_batch_counts_and_reports_a_failed_resend(
        self,
        _name,
        resend_outcome,
        expected_error,
        _mock_close,
        mock_get_page,
        mock_sf_client,
        _mock_regions,
        _mock_heartbeat,
    ):
        mock_get_page.return_value = [
            {"salesforce_account_id": "001ABC", "posthog_org_id": "uuid-1"},
            {"salesforce_account_id": "001DEF", "posthog_org_id": "uuid-2"},
        ]

        mock_sf = MagicMock()
        mock_sf.restful.return_value = {"fields": [{"name": "Posthog_Org_Region__c", "updateable": True}]}
        mock_sf.query_all.return_value = {
            "records": [{"Id": "001ABC", "Posthog_Org_ID__c": "uuid-1", "Posthog_Org_Region__c": None}]
        }
        first_attempt = [{"id": None, "success": False, "errors": ["bad value"]}, {"id": "001DEF", "success": True}]
        mock_sf.bulk.Account.update.side_effect = [first_attempt, resend_outcome]
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await enrich_org_page_activity(0, 10000, 100)

        assert result.processed == 2
        assert result.updated == 1
        assert len(result.errors) == 1
        assert expected_error in result.errors[0]

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_raises_when_cache_is_missing(self, _mock_close, mock_get_page, _mock_heartbeat):
        mock_get_page.side_effect = OrgMappingsCacheMissingError("org mappings cache key is missing")

        with pytest.raises(ApplicationError) as exc_info:
            await enrich_org_page_activity(0, 10000, 100)

        assert exc_info.value.type == ORG_MAPPINGS_CACHE_MISSING_ERROR_TYPE

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_returns_empty_on_empty_page(self, _mock_close, mock_get_page, _mock_heartbeat):
        mock_get_page.return_value = []

        result = await enrich_org_page_activity(5000, 10000, 100)

        assert result.page_size == 0
        assert result.processed == 0

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_handles_salesforce_partial_failure(
        self, _mock_close, mock_get_page, mock_sf_client, _mock_heartbeat
    ):
        mock_get_page.return_value = [
            {"salesforce_account_id": "001ABC", "posthog_org_id": "uuid-1"},
            {"salesforce_account_id": "001DEF", "posthog_org_id": "uuid-2"},
            {"salesforce_account_id": "001GHI", "posthog_org_id": "uuid-3"},
        ]

        mock_sf = MagicMock()
        mock_sf.bulk.Account.update.return_value = [
            {"id": "001ABC", "success": True},
            {"id": "001DEF", "success": False, "errors": ["Field not found"]},
            {"id": "001GHI", "success": True},
        ]
        mock_sf_client.return_value = mock_sf

        with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
            result = await enrich_org_page_activity(0, 10000, 100)

        assert result.page_size == 3
        assert result.processed == 3
        assert result.updated == 2

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.get_salesforce_client")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_handles_batch_exception(self, _mock_close, mock_get_page, mock_sf_client, _mock_heartbeat):
        mock_get_page.return_value = [
            {"salesforce_account_id": "001ABC", "posthog_org_id": "uuid-1"},
        ]

        mock_sf = MagicMock()
        mock_sf_client.return_value = mock_sf

        with patch(
            f"{WORKFLOW_MODULE}.aggregate_usage_signals_for_orgs",
            side_effect=Exception("DB connection failed"),
        ):
            with patch(f"{WORKFLOW_MODULE}.asyncio.to_thread", side_effect=mock_to_thread):
                result = await enrich_org_page_activity(0, 10000, 100)

        assert result.page_size == 1
        assert result.processed == 0
        assert len(result.errors) == 1
        assert "DB connection failed" in result.errors[0]

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.Heartbeater")
    @patch(f"{WORKFLOW_MODULE}.get_org_mappings_page", new_callable=AsyncMock)
    @patch(f"{WORKFLOW_MODULE}.close_old_connections")
    async def test_passes_offset_to_redis(self, _mock_close, mock_get_page, _mock_heartbeat):
        mock_get_page.return_value = []

        await enrich_org_page_activity(5000, 2500, 50)

        mock_get_page.assert_called_once_with(5000, 2500)


WORKFLOW_CLASS = f"{WORKFLOW_MODULE}.SalesforceUsageEnrichmentWorkflow"


class TestProductionModeContinueAsNew(SimpleTestCase):
    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_continues_as_new_when_page_is_full(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(
            side_effect=[
                {"success": True, "total_mappings": 20000},  # cache_org_mappings_activity
                EnrichPageResult(page_size=10000, processed=10000, updated=9500, errors=[]),
            ]
        )
        mock_workflow.continue_as_new = MagicMock()

        wf = SalesforceUsageEnrichmentWorkflow()
        inputs = UsageEnrichmentInputs(batch_size=100)
        await wf._run_production_mode(inputs)

        mock_workflow.continue_as_new.assert_called_once()
        call_args = mock_workflow.continue_as_new.call_args[0][0]
        assert call_args.state.page_offset == 10000
        assert call_args.state.total_processed == 10000
        assert call_args.state.total_updated == 9500

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_returns_result_on_last_page(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(
            return_value=EnrichPageResult(
                page_size=5000, processed=5000, updated=4800, errors=[], regions_filled=40, regions_replaced=1
            ),
        )
        mock_workflow.continue_as_new = MagicMock()

        wf = SalesforceUsageEnrichmentWorkflow()
        state = UsageEnrichmentState(
            page_offset=10000, total_processed=10000, total_updated=9500, regions_filled=60, regions_replaced=2
        )
        inputs = UsageEnrichmentInputs(batch_size=100, state=state)
        result = await wf._run_production_mode(inputs)

        mock_workflow.continue_as_new.assert_not_called()
        assert result["total_orgs_processed"] == 15000
        assert result["total_orgs_updated"] == 14300
        assert result["regions_filled"] == 100
        assert result["regions_replaced"] == 3

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_max_orgs_stops_before_limit(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(
            return_value=EnrichPageResult(page_size=500, processed=500, updated=480, errors=[]),
        )
        mock_workflow.continue_as_new = MagicMock()

        wf = SalesforceUsageEnrichmentWorkflow()
        state = UsageEnrichmentState(page_offset=0, total_processed=500, total_updated=480)
        inputs = UsageEnrichmentInputs(batch_size=100, max_orgs=500, state=state)
        result = await wf._run_production_mode(inputs)

        # Should return immediately since total_processed == max_orgs
        mock_workflow.execute_activity.assert_not_called()
        assert result["total_orgs_processed"] == 500

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_skips_paging_when_no_org_mappings(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(return_value={"success": True, "total_mappings": 0})

        wf = SalesforceUsageEnrichmentWorkflow()
        inputs = UsageEnrichmentInputs(batch_size=100)
        result = await wf._run_production_mode(inputs)

        assert mock_workflow.execute_activity.call_count == 1
        assert result["total_orgs_processed"] == 0
        assert result["total_orgs_updated"] == 0

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_recaches_and_retries_page_when_cache_expires_mid_run(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(
            side_effect=[
                _cache_missing_activity_error(),
                {"success": True, "total_mappings": 15000},
                EnrichPageResult(page_size=5000, processed=5000, updated=4800, errors=[]),
            ]
        )
        mock_workflow.continue_as_new = MagicMock()

        wf = SalesforceUsageEnrichmentWorkflow()
        state = UsageEnrichmentState(page_offset=10000, total_processed=10000, total_updated=9500)
        result = await wf._run_production_mode(UsageEnrichmentInputs(batch_size=100, state=state))

        assert mock_workflow.execute_activity.call_count == 3
        # The rewarm must force a rebuild — reusing an existing (possibly unreadable)
        # list would make the retry read the same bad data.
        rewarm_call = mock_workflow.execute_activity.call_args_list[1]
        assert rewarm_call.kwargs["args"] == [True]
        # The retried page must target the same offset and page size as the failed one.
        retried_call = mock_workflow.execute_activity.call_args_list[2]
        assert retried_call.kwargs["args"] == [10000, 10000, 100]
        assert result["total_orgs_processed"] == 15000
        assert result["total_orgs_updated"] == 14300

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_returns_gracefully_when_recache_finds_no_mappings(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(
            side_effect=[
                _cache_missing_activity_error(),
                {"success": True, "total_mappings": 0},
            ]
        )
        mock_workflow.continue_as_new = MagicMock()

        wf = SalesforceUsageEnrichmentWorkflow()
        state = UsageEnrichmentState(page_offset=10000, total_processed=10000, total_updated=9500)
        result = await wf._run_production_mode(UsageEnrichmentInputs(batch_size=100, state=state))

        assert mock_workflow.execute_activity.call_count == 2
        assert result["total_orgs_processed"] == 10000
        assert result["total_orgs_updated"] == 9500

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_second_cache_miss_after_recache_propagates(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(
            side_effect=[
                _cache_missing_activity_error(),
                {"success": True, "total_mappings": 15000},
                _cache_missing_activity_error(),
            ]
        )
        mock_workflow.continue_as_new = MagicMock()

        wf = SalesforceUsageEnrichmentWorkflow()
        state = UsageEnrichmentState(page_offset=10000)

        with pytest.raises(ActivityError):
            await wf._run_production_mode(UsageEnrichmentInputs(batch_size=100, state=state))

    @pytest.mark.asyncio
    @patch(f"{WORKFLOW_MODULE}.workflow")
    async def test_errors_capped_at_10_across_continuations(self, mock_workflow):
        mock_workflow.execute_activity = AsyncMock(
            return_value=EnrichPageResult(
                page_size=5000, processed=5000, updated=0, errors=[f"error-{i}" for i in range(8)]
            ),
        )

        wf = SalesforceUsageEnrichmentWorkflow()
        state = UsageEnrichmentState(
            page_offset=10000,
            total_processed=10000,
            error_count=5,
            errors=[f"prev-error-{i}" for i in range(5)],
        )
        inputs = UsageEnrichmentInputs(batch_size=100, state=state)
        result = await wf._run_production_mode(inputs)

        # error_count reflects all errors, but errors list is capped at 10
        assert result["error_count"] == 13
        assert len(result["errors"]) == 10

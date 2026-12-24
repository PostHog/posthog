import io
import zipfile
import datetime as dt
from collections.abc import Iterable

import pytest
from unittest.mock import MagicMock, Mock, patch

from bingads.v13.reporting import ReportingException
from dateutil.relativedelta import relativedelta
from parameterized import parameterized

from products.warehouse_sources.sources.bing_ads._config import BingAdsSourceConfig
from products.warehouse_sources.sources.bing_ads.bing_ads import bing_ads_source
from products.warehouse_sources.sources.bing_ads.schemas import REPORT_CONFIG, RESOURCE_SCHEMAS, BingAdsResource
from products.warehouse_sources.sources.bing_ads.source import BingAdsSource
from products.warehouse_sources.sources.bing_ads.utils import (
    REPORT_GENERATION_ATTEMPTS,
    BingAdsResumeConfig,
    fetch_data_in_yearly_chunks,
    iter_csv_row_pages,
    iter_report_row_pages,
    split_hourly_time_period,
)
from products.warehouse_sources.sources.sdk import IncrementalFieldType, ResumableSourceManager
from products.warehouse_sources.sources.sdk.testing import DriveResult, SourceDriver


def _mock_resumable_manager(
    can_resume: bool = False, load_state_return: BingAdsResumeConfig | None = None
) -> MagicMock:
    manager = MagicMock(spec=ResumableSourceManager)
    manager.can_resume.return_value = can_resume
    manager.load_state.return_value = load_state_return
    return manager


class TestBingAdsHelperFunctions:
    """Test helper functions in bing_ads.py and utils.py."""

    @parameterized.expand([(1, [1, 1, 1, 1, 1]), (2, [2, 2, 1]), (5, [5]), (50, [5])])
    def test_iter_csv_row_pages_splits_into_bounded_pages(self, page_rows: int, expected_sizes: list[int]):
        header = "TimePeriod,CampaignId\n"
        body = "".join(f"2024-01-0{day},{day}\n" for day in range(1, 6))

        pages = list(iter_csv_row_pages(io.StringIO(header + body, newline=""), page_rows=page_rows))

        assert [len(page) for page in pages] == expected_sizes
        assert [row["CampaignId"] for page in pages for row in page] == ["1", "2", "3", "4", "5"]

    def test_fetch_data_in_yearly_chunks_failure_fails_sync(self):
        """A chunk failure propagates so the sync fails rather than completing with missing data.

        The checkpoint must not advance past the failed chunk, so a resume re-attempts it
        instead of leaving a permanent gap in the data.
        """
        mock_client = Mock()
        mock_client.get_data_by_resource.side_effect = [
            iter([[{"year": "2023"}]]),
            Exception("API Error"),
            iter([[{"year": "2025"}]]),
        ]

        start_date = dt.date(2023, 1, 1)
        end_date = dt.date(2025, 6, 30)

        manager = _mock_resumable_manager()

        result: list[list[dict]] = []
        with pytest.raises(Exception, match="API Error"):
            for page in fetch_data_in_yearly_chunks(
                client=mock_client,
                resource=BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT,
                account_id=12345,
                start_date=start_date,
                end_date=end_date,
                resumable_source_manager=manager,
            ):
                result.append(page)

        # Only the first chunk was yielded before the failure aborted the sync
        assert result == [[{"year": "2023"}]]
        # Checkpoint advanced only past the successful first chunk, not the failed one
        manager.save_state.assert_called_once_with(
            BingAdsResumeConfig(next_start_date="2024-01-02", end_date=end_date.isoformat())
        )

    @parameterized.expand(
        [
            ("default_format", "3/15/2024 12:00:00 AM|7", "2024-03-15", 7),
            ("format_version_2", "2024-03-15|23", "2024-03-15", 23),
            ("midnight", "12/31/2024 12:00:00 AM|0", "2024-12-31", 0),
        ]
    )
    def test_split_hourly_time_period(self, _name, time_period, expected_date, expected_hour):
        row = split_hourly_time_period({"TimePeriod": time_period, "Spend": "1.5"})

        assert row == {"TimePeriod": expected_date, "Hour": expected_hour, "Spend": "1.5"}

    def test_split_hourly_time_period_rejects_a_daily_row(self):
        with pytest.raises(ValueError, match="hourly Bing Ads TimePeriod"):
            split_hourly_time_period({"TimePeriod": "2024-03-15"})

    def test_fetch_data_in_yearly_chunks_skips_out_of_retention_chunk(self):
        # A chunk rejected with InvalidCustomDateRangeEnd (older than Bing's 36-month retention) is
        # skipped and its checkpoint advanced, so the sync keeps the in-retention chunks instead of
        # aborting. Any other error stays fatal — see test_fetch_data_in_yearly_chunks_failure_fails_sync.
        mock_client = Mock()
        mock_client.get_data_by_resource.side_effect = [
            Exception(
                "Failed to generate campaign_performance_report report: WebFault: Server raised fault: "
                "'Invalid client data...' (InvalidCustomDateRangeEnd: The specified report time contains "
                "an invalid custom date range end.)"
            ),
            iter([[{"year": "2024"}]]),
            iter([[{"year": "2025"}]]),
        ]

        start_date = dt.date(2023, 1, 1)
        end_date = dt.date(2025, 6, 30)

        manager = _mock_resumable_manager()
        result = list(
            fetch_data_in_yearly_chunks(
                client=mock_client,
                resource=BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT,
                account_id=12345,
                start_date=start_date,
                end_date=end_date,
                resumable_source_manager=manager,
            )
        )

        assert result == [[{"year": "2024"}], [{"year": "2025"}]]
        # The skipped chunk still advances the checkpoint, so all three chunks are accounted for
        assert manager.save_state.call_count == 3

    def test_iter_report_row_pages_streams_the_zipped_csv(self, tmp_path):
        # The BOM Bing prefixes the report with must not survive into the first column name.
        report_zip = tmp_path / "report.zip"
        with zipfile.ZipFile(report_zip, "w") as archive:
            rows = "".join(f"2024-01-0{day},{day}\n" for day in range(1, 5))
            archive.writestr("report.csv", ("\ufeffTimePeriod,CampaignId\n" + rows).encode("utf-8"))

        manager = Mock()
        manager.download_file.return_value = str(report_zip)

        pages = list(
            iter_report_row_pages(
                reporting_service_manager=manager,
                report_request=Mock(),
                report_type="CampaignPerformanceReportRequest",
                account_id=12345,
                page_rows=3,
            )
        )

        assert [len(page) for page in pages] == [3, 1]
        assert pages[0][0] == {"TimePeriod": "2024-01-01", "CampaignId": "1"}

    @patch("products.warehouse_sources.sources.bing_ads.utils.time.sleep")
    def test_iter_report_row_pages_resubmits_failed_report_generation(self, _mock_sleep):
        # Bing sometimes finishes building a report in a failed state and the SDK raises a detail-free
        # ReportingException. Resubmitting recovers it, instead of failing the run over a Bing-side flake.
        manager = Mock()
        manager.download_file.side_effect = [
            ReportingException("Exceptions while reporting download.", "Error"),
            None,
        ]

        result = list(
            iter_report_row_pages(
                reporting_service_manager=manager,
                report_request=Mock(),
                report_type="KeywordPerformanceReportRequest",
                account_id=12345,
            )
        )

        assert result == []
        assert manager.download_file.call_count == 2

    @patch("products.warehouse_sources.sources.bing_ads.utils.time.sleep")
    def test_iter_report_row_pages_gives_up_after_repeated_generation_failures(self, _mock_sleep):
        # A report that keeps failing to build propagates, so the sync fails and the pipeline can
        # retry it, instead of recording an empty report.
        manager = Mock()
        manager.download_file.side_effect = ReportingException("Exceptions while reporting download.", "Error")

        with pytest.raises(ReportingException):
            list(
                iter_report_row_pages(
                    reporting_service_manager=manager,
                    report_request=Mock(),
                    report_type="KeywordPerformanceReportRequest",
                    account_id=12345,
                )
            )

        assert manager.download_file.call_count == REPORT_GENERATION_ATTEMPTS

    def test_fetch_data_in_yearly_chunks_resumes_from_saved_state(self):
        """When resume state exists, the loop starts at the saved chunk boundary and does not re-fetch earlier chunks."""
        mock_client = Mock()
        mock_client.get_data_by_resource.return_value = iter([[{"year": "2025"}]])

        manager = _mock_resumable_manager(
            can_resume=True,
            load_state_return=BingAdsResumeConfig(next_start_date="2025-01-01", end_date="2025-06-30"),
        )

        result = list(
            fetch_data_in_yearly_chunks(
                client=mock_client,
                resource=BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT,
                account_id=12345,
                # Initial start/end should be overridden by saved state
                start_date=dt.date(2023, 1, 1),
                end_date=dt.date(2030, 1, 1),
                resumable_source_manager=manager,
            )
        )

        assert len(result) == 1
        mock_client.get_data_by_resource.assert_called_once_with(
            resource=BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT,
            account_id=12345,
            start_date=dt.datetime.combine(dt.date(2025, 1, 1), dt.time.min),
            end_date=dt.datetime.combine(dt.date(2025, 6, 30), dt.time.max),
        )


class TestKeywordPerformanceReport:
    """The keyword performance report rides the generic report path, so these guard the two
    ways it can be mis-wired without any live call catching it."""

    def test_keyword_report_wired_through_report_path(self):
        # get_data_by_resource routes a resource through the report path only if it's in REPORT_CONFIG;
        # adding the enum member but forgetting the config would raise "Unsupported resource" at sync time.
        assert BingAdsResource.KEYWORD_PERFORMANCE_REPORT in REPORT_CONFIG
        assert BingAdsResource.KEYWORD_PERFORMANCE_REPORT in RESOURCE_SCHEMAS

    def test_keyword_report_grain_is_keyword_per_day(self):
        # KeywordId + TimePeriod is the intended one-row-per-keyword-per-day grain. DeliveredMatchType
        # would split a keyword-day into one row per served match type; if it slips into the column list
        # the merge dedup on this primary key silently drops rows, so lock both facts down together.
        schema = RESOURCE_SCHEMAS[BingAdsResource.KEYWORD_PERFORMANCE_REPORT]
        assert schema["primary_key"] == ["KeywordId", "TimePeriod"]
        assert "DeliveredMatchType" not in schema["field_names"]

    @parameterized.expand(
        [
            (BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT_HOURLY, "CampaignId"),
            (BingAdsResource.KEYWORD_PERFORMANCE_REPORT_HOURLY, "KeywordId"),
        ]
    )
    def test_hourly_report_requests_only_hourly_columns(self, resource, grain_key):
        # The hourly tables inherit the daily column lists. An impression-share or top-impression
        # column added to a daily report must not reach the hourly request, where Bing rejects it
        # with error 2053 and fails every sync of the table.
        schema = RESOURCE_SCHEMAS[resource]
        assert schema["primary_key"] == [grain_key, "TimePeriod", "Hour", "DeviceType"]
        assert "DeviceType" in schema["field_names"]
        assert "Hour" not in schema["field_names"]
        assert not [field for field in schema["field_names"] if "ImpressionShare" in field or "ImpressionRate" in field]
        assert "DeliveredMatchType" not in schema["field_names"]


class TestBingAdsSource:
    """Test suite for main Bing Ads source function."""

    def setup_method(self):
        """Set up test fixtures."""
        self.account_id = "12345"
        self.access_token = "test_access_token"
        self.refresh_token = "test_refresh_token"

    def _drive(self, schema_name: str, account_id: str | None = None, **inputs: object) -> DriveResult:
        config = BingAdsSourceConfig(
            account_id=account_id if account_id is not None else self.account_id, bing_ads_integration_id=1
        )
        integration = Mock(access_token=self.access_token, refresh_token=self.refresh_token)
        with patch.object(BingAdsSource, "get_oauth_integration", return_value=integration):
            return SourceDriver(BingAdsSource(), config).run(schema_name, [], **inputs)

    @parameterized.expand([("plain", "12345"), ("padded", " 12345\n")])
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.BingAdsClient")
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_campaigns(self, _name, account_id, mock_secrets, mock_client_class):
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "test_dev_token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        }

        mock_client = Mock()
        mock_client.get_data_by_resource.return_value = iter([[{"Id": "123", "Name": "Test Campaign"}]])
        mock_client_class.return_value = mock_client

        result = bing_ads_source(
            account_id=account_id,
            resource_name="campaigns",
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            resumable_source_manager=_mock_resumable_manager(),
            should_use_incremental_field=False,
        )

        assert result.name == "campaigns"
        assert result.primary_keys == ["Id"]
        assert result.partition_mode is None

        items = result.items()
        assert isinstance(items, Iterable)
        data = list(items)
        assert len(data) == 1
        assert data[0][0]["Id"] == "123"
        assert mock_client.get_data_by_resource.call_args.kwargs["account_id"] == 12345

    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.fetch_data_in_yearly_chunks")
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.BingAdsClient")
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_report_full_refresh(self, mock_secrets, mock_client_class, mock_fetch_chunks):
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "test_dev_token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        }

        mock_client = Mock()
        mock_client_class.return_value = mock_client

        mock_fetch_chunks.return_value = iter([[{"CampaignId": "123", "Clicks": "100"}]])

        manager = _mock_resumable_manager()
        result = bing_ads_source(
            account_id=self.account_id,
            resource_name="campaign_performance_report",
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            resumable_source_manager=manager,
            should_use_incremental_field=False,
        )

        assert result.name == "campaign_performance_report"
        assert result.primary_keys == ["CampaignId", "TimePeriod"]
        assert result.partition_mode == "datetime"

        items = result.items()
        assert isinstance(items, Iterable)
        data = list(items)
        assert len(data) == 1

        # Manager is threaded through to the chunk fetcher
        assert mock_fetch_chunks.call_args.kwargs["resumable_source_manager"] is manager

    @parameterized.expand(
        [
            ("with_datetime", dt.datetime(2024, 6, 15, 14, 30)),
            ("with_date", dt.date(2024, 6, 15)),
            ("with_string", "2024-06-15T14:30:00"),
        ]
    )
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.fetch_data_in_yearly_chunks")
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.BingAdsClient")
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_report_incremental(
        self, _name, last_value, mock_secrets, mock_client_class, mock_fetch_chunks
    ):
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "test_dev_token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        }

        mock_client = Mock()
        mock_client_class.return_value = mock_client

        mock_fetch_chunks.return_value = iter([[{"CampaignId": "123", "Clicks": "100"}]])

        manager = _mock_resumable_manager()
        result = bing_ads_source(
            account_id=self.account_id,
            resource_name="campaign_performance_report",
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            resumable_source_manager=manager,
            should_use_incremental_field=True,
            incremental_field="TimePeriod",
            incremental_field_type=IncrementalFieldType.Date,
            db_incremental_field_last_value=last_value,
        )

        assert result.name == "campaign_performance_report"
        items = result.items()
        assert isinstance(items, Iterable)
        data = list(items)
        assert len(data) == 1

        mock_fetch_chunks.assert_called_once()
        call_args = mock_fetch_chunks.call_args
        assert call_args.kwargs["start_date"] <= dt.date.today()
        assert call_args.kwargs["resumable_source_manager"] is manager

    @parameterized.expand(
        [
            ("campaign_performance_report", relativedelta(months=36), relativedelta(years=1)),
            ("campaign_performance_report_hourly", relativedelta(months=6), relativedelta(months=1)),
            ("keyword_performance_report_hourly", relativedelta(months=6), relativedelta(months=1)),
        ]
    )
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.fetch_data_in_yearly_chunks")
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.BingAdsClient")
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_first_sync_caps_lookback_to_retention(
        self, resource_name, retention, chunk_span, mock_secrets, mock_client_class, mock_fetch_chunks
    ):
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "test_dev_token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        }
        mock_client_class.return_value = Mock()
        mock_fetch_chunks.return_value = iter([[{"CampaignId": "123"}]])

        result = bing_ads_source(
            account_id=self.account_id,
            resource_name=resource_name,
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            resumable_source_manager=_mock_resumable_manager(),
            should_use_incremental_field=True,
            incremental_field="TimePeriod",
            incremental_field_type=IncrementalFieldType.Date,
            db_incremental_field_last_value=None,
        )
        items = result.items()
        assert isinstance(items, Iterable)
        list(items)

        assert mock_fetch_chunks.call_args.kwargs["start_date"] == dt.date.today() - retention
        assert mock_fetch_chunks.call_args.kwargs["chunk_span"] == chunk_span

    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_missing_developer_token(self, mock_secrets):
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        }

        result = self._drive("campaigns")

        assert result.response is not None
        assert isinstance(result.raised, ValueError)
        assert str(result.raised) == "Bing Ads developer token not configured"
        assert result.requests == []

    @parameterized.expand(
        [
            ("missing_client_id", "", "test_client_secret"),
            ("missing_client_secret", "test_client_id", ""),
            ("both_missing", "", ""),
        ]
    )
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_missing_oauth_app_credentials(self, _name, client_id, client_secret, mock_secrets):
        """An empty OAuth app client id/secret raises a deterministic error instead of a doomed token request.

        Without the guard the SDK posts a token request omitting client_id and Microsoft returns the opaque
        AADSTS900144, which was being mis-surfaced as a customer "reconnect your integration" error.
        """
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "test_dev_token",
            "BING_ADS_CLIENT_ID": client_id,
            "BING_ADS_CLIENT_SECRET": client_secret,
        }

        result = self._drive("campaigns")

        assert result.response is not None
        assert isinstance(result.raised, ValueError)
        assert str(result.raised) == "Bing Ads OAuth application credentials not configured"
        assert result.requests == []

    @parameterized.expand(
        [
            ("account_number", "X1234567"),
            ("alphanumeric", "ABC123"),
            ("empty", ""),
        ]
    )
    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_non_numeric_account_id(self, _name, account_id, mock_secrets):
        """A non-numeric account ID raises a deterministic, non-retryable error instead of a bare int() crash."""
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "test_dev_token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        }

        result = self._drive("campaigns", account_id=account_id)

        assert result.response is not None
        assert isinstance(result.raised, ValueError)
        assert "Bing Ads Account ID must be numeric" in str(result.raised)
        if account_id:
            assert account_id not in str(result.raised)
        assert result.requests == []

    @patch("products.warehouse_sources.sources.bing_ads.bing_ads.credentials_service.get_secrets")
    def test_bing_ads_source_incremental_missing_field(self, mock_secrets):
        mock_secrets.return_value = {
            "BING_ADS_DEVELOPER_TOKEN": "test_dev_token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        }

        result = self._drive(
            "campaign_performance_report",
            should_use_incremental_field=True,
            db_incremental_field_last_value=dt.date(2024, 1, 1),
        )

        assert result.response is not None
        assert isinstance(result.raised, ValueError)
        assert str(result.raised) == "incremental_field and incremental_field_type required for incremental sync"
        assert result.requests == []

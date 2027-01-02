from typing import Any

from unittest.mock import MagicMock, patch

from parameterized import parameterized

from products.warehouse_sources.sources.newsdata.source import NewsDataSource


def _source_inputs(**overrides: Any) -> MagicMock:
    inputs = MagicMock()
    inputs.schema_name = overrides.get("schema_name", "archive")
    inputs.should_use_incremental_field = overrides.get("should_use_incremental_field", True)
    inputs.db_incremental_field_last_value = overrides.get("db_incremental_field_last_value", "2024-01-15 00:00:00")
    return inputs


class TestGetSchemas:
    @parameterized.expand(
        [
            # Only the date-filter endpoints expose a real server-side timestamp filter, so only they
            # can sync incrementally. latest/sources are full refresh.
            ("latest", False, False),
            ("archive", True, True),
            ("crypto", True, True),
            ("market", True, True),
            # A day bucket is re-read while the day is open, so appending would duplicate it.
            ("crypto_count", True, False),
            ("market_count", True, False),
            ("sources", False, False),
        ]
    )
    def test_incremental_support_per_endpoint(
        self, endpoint: str, expected_incremental: bool, expected_append: bool
    ) -> None:
        schemas = {s.name: s for s in NewsDataSource().get_schemas(MagicMock(), team_id=1)}
        assert schemas[endpoint].supports_incremental is expected_incremental
        assert schemas[endpoint].supports_append is expected_append


class TestSourceForPipeline:
    def test_watermark_dropped_on_full_refresh(self) -> None:
        # On a full-refresh run the stored watermark must not leak into the query, or an unwanted
        # from_date filter would silently truncate the pull.
        with patch("products.warehouse_sources.sources.newsdata.source.newsdata_source") as mock_source:
            NewsDataSource().source_for_pipeline(
                config=MagicMock(api_key="pub_test"),
                resumable_source_manager=MagicMock(),
                inputs=_source_inputs(schema_name="latest", should_use_incremental_field=False),
            )
        assert mock_source.call_args.kwargs["db_incremental_field_last_value"] is None

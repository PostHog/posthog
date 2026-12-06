import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.db import OperationalError

from parameterized import parameterized

from posthog.models import Team

from products.warehouse_sources.backend.temporal.data_imports import schema_flags
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta import pk_index
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.pk_index import (
    PK_INDEX_FLAG,
    clear_pk_index_mode_cache,
    index_primary_keys,
    pk_index_mode_for_job,
    resolve_pk_index_mode,
    upsert_primary_keys,
)


@pytest.fixture(autouse=True)
def _fresh_mode_cache():
    clear_pk_index_mode_cache()
    yield
    clear_pk_index_mode_cache()


def _job(job_id: str = "job-1", team_id: int = 2, schema_id: str | None = "sch-1") -> MagicMock:
    return MagicMock(id=job_id, team_id=team_id, schema_id=schema_id)


class TestResolvePkIndexMode:
    @parameterized.expand(
        [
            ("off", "off", "off"),
            ("write", "write", "write"),
            ("shadow", "shadow", "shadow"),
            ("on", "on", "on"),
            ("missing_flag", None, "off"),
            ("boolean_flag", True, "off"),
            ("disabled_flag", False, "off"),
            ("unknown_variant", "turbo", "off"),
            ("variant_case_differs", "ON", "off"),
            ("flag_error", RuntimeError("flags down"), "off"),
        ]
    )
    def test_flag_variant_maps_to_mode(self, _name: str, flag_result: Any, expected: str) -> None:
        team = SimpleNamespace(id=2, uuid="team-uuid", organization_id="org-1")
        get_flag = MagicMock(side_effect=flag_result) if isinstance(flag_result, Exception) else MagicMock()
        get_flag.return_value = flag_result
        with (
            patch.object(schema_flags, "_load_team", return_value=team),
            patch.object(schema_flags.posthoganalytics, "get_feature_flag", get_flag),
            patch.object(schema_flags, "capture_exception"),
            patch.object(pk_index, "capture_exception") as capture,
        ):
            assert resolve_pk_index_mode(2, "sch-1") == expected

        get_flag.assert_called_once()
        assert get_flag.call_args.args == (PK_INDEX_FLAG, "team-uuid")
        assert get_flag.call_args.kwargs["person_properties"] == {"team_id": "2", "schema_id": "sch-1"}
        assert get_flag.call_args.kwargs["groups"] == {"organization": "org-1", "project": "2"}
        assert capture.called is isinstance(flag_result, Exception)

    @parameterized.expand(
        [
            ("team_missing", Team.DoesNotExist(), False),
            ("team_lookup_error", OperationalError("db down"), True),
        ]
    )
    def test_team_lookup_failures_are_off(self, _name: str, lookup_error: Exception, report_error: bool) -> None:
        get_flag = MagicMock(return_value="on")
        with (
            patch.object(schema_flags, "retry_on_db_connection_drop", side_effect=lookup_error),
            patch.object(schema_flags.posthoganalytics, "get_feature_flag", get_flag),
            patch.object(schema_flags, "capture_exception") as lookup_capture,
            patch.object(pk_index, "capture_exception") as flag_capture,
        ):
            assert resolve_pk_index_mode(2, "sch-1") == "off"
        get_flag.assert_not_called()
        assert [call.args for call in lookup_capture.call_args_list + flag_capture.call_args_list] == (
            [(lookup_error,)] if report_error else []
        )


class TestPkIndexModeForJob:
    @pytest.mark.asyncio
    async def test_evaluates_the_flag_once_per_job(self) -> None:
        variants = {"job-1": "shadow", "job-2": "on"}
        flag = MagicMock(side_effect=lambda team_id, flag, *, schema_id: variants[schema_id])
        with patch.object(pk_index, "team_flag_variant", flag):
            job_1 = [await pk_index_mode_for_job(_job("job-1", schema_id="job-1")) for _ in range(3)]
            # Concurrent batches of one job wait for one evaluation.
            job_2 = await asyncio.gather(*(pk_index_mode_for_job(_job("job-2", schema_id="job-2")) for _ in range(5)))

        assert job_1 == ["shadow"] * 3
        assert job_2 == ["on"] * 5
        assert [call.kwargs["schema_id"] for call in flag.call_args_list] == ["job-1", "job-2"]

    @pytest.mark.asyncio
    async def test_a_failed_evaluation_is_cached_as_off(self) -> None:
        flag = MagicMock(side_effect=RuntimeError("flags down"))
        with patch.object(pk_index, "team_flag_variant", flag), patch.object(pk_index, "capture_exception"):
            modes = [await pk_index_mode_for_job(_job()) for _ in range(3)]
        assert modes == ["off"] * 3
        flag.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_job_without_a_schema_passes_no_schema_id(self) -> None:
        flag = MagicMock(return_value="write")
        with patch.object(pk_index, "team_flag_variant", flag):
            assert await pk_index_mode_for_job(_job(schema_id=None)) == "write"
        assert flag.call_args.kwargs["schema_id"] is None

    def test_cache_evicts_the_oldest_job(self) -> None:
        cache = pk_index._JobModeCache(max_entries=2)
        resolve = MagicMock(return_value="on")
        for job_id in ("a", "b", "c", "a"):
            cache.get_or_resolve(job_id, resolve)
        assert resolve.call_count == 4
        assert (cache.get("a"), cache.get("b"), cache.get("c")) == ("on", None, "on")


class TestIndexPrimaryKeys:
    @parameterized.expand(
        [
            ("keys_in_table", ["id"], ["id", "v"], ["id"]),
            ("normalized_like_the_upsert", ["ID", "Org Id"], ["id", "org_id", "v"], ["id", "org_id"]),
            ("keeps_key_order", ["b", "a"], ["a", "b"], ["b", "a"]),
            ("drops_a_key_the_table_lacks", ["id", "gone"], ["id", "v"], ["id"]),
            ("no_key_in_table", ["gone"], ["id"], None),
            ("no_keys", None, ["id"], None),
            ("empty_keys", [], ["id"], None),
            ("empty_table", ["id"], [], None),
        ]
    )
    def test_index_primary_keys(
        self, _name: str, keys: list[str] | None, columns: list[str], expected: list[str] | None
    ) -> None:
        assert index_primary_keys(keys, columns) == expected

    @parameterized.expand(
        [
            ("incremental", "incremental", ["id"], ["id"]),
            ("cdc", "cdc", ["id"], ["id"]),
            ("webhook_schema", "webhook", ["id"], ["id"]),
            ("xmin_schema", "xmin", ["id"], ["id"]),
            ("full_refresh", "full_refresh", ["id"], None),
            ("append", "append", ["id"], None),
            ("no_sync_type", None, ["id"], None),
            ("no_keys", "incremental", None, None),
            ("empty_keys", "incremental", [], None),
        ]
    )
    def test_upsert_primary_keys(
        self, _name: str, sync_type: str | None, keys: list[str] | None, expected: list[str] | None
    ) -> None:
        assert upsert_primary_keys(sync_type, keys) == expected

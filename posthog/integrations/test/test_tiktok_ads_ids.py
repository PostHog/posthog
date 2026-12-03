from importlib import import_module
from typing import Any

from posthog.test.base import BaseTest

from django.apps import apps
from django.db import connection
from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.integrations.mirror.snapshot import LossyNumber, snapshot_of
from posthog.models.integration import Integration
from posthog.models.integration.auth_types import ANY
from posthog.models.integration.tiktok_ads import config_with_string_ids

store_tiktok_ads_ids_as_strings = import_module(
    "posthog.migrations.1468_tiktok_ads_ids_as_strings"
).store_tiktok_ads_ids_as_strings

LARGE_ID = 7123456789012345678
OTHER_LARGE_ID = 7123456789012345679


class TestConfigWithStringIds(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "large_advertiser_ids",
                {"advertiser_ids": [LARGE_ID, OTHER_LARGE_ID]},
                {"advertiser_ids": [str(LARGE_ID), str(OTHER_LARGE_ID)]},
            ),
            ("small_advertiser_ids", {"advertiser_ids": [12345]}, {"advertiser_ids": ["12345"]}),
            ("string_advertiser_ids", {"advertiser_ids": [str(LARGE_ID)]}, {"advertiser_ids": [str(LARGE_ID)]}),
            ("unsafe_int_in_other_key", {"bc_id": LARGE_ID}, {"bc_id": str(LARGE_ID)}),
            ("negative_unsafe_int", {"bc_id": -LARGE_ID}, {"bc_id": str(-LARGE_ID)}),
            ("first_unsafe_int", {"bc_id": 2**53}, {"bc_id": str(2**53)}),
            ("nested_unsafe_ints", {"bc": [{"ids": [LARGE_ID, 7]}]}, {"bc": [{"ids": [str(LARGE_ID), 7]}]}),
            (
                "safe_numbers_and_bools_stay",
                {"scope": [4, 5], "refreshed_at": 1700000000, "code": 0, "flag": True, "max": 2**53 - 1},
                {"scope": [4, 5], "refreshed_at": 1700000000, "code": 0, "flag": True, "max": 2**53 - 1},
            ),
        ]
    )
    def test_config_with_string_ids(self, _name: str, config: dict[str, Any], expected: dict[str, Any]) -> None:
        assert config_with_string_ids(config) == expected


class TestTikTokAdsIdsMigration(BaseTest):
    def _create(self, kind: str, config: dict[str, Any], sensitive_config: dict[str, Any] | None = None) -> Integration:
        return Integration.objects._with_auth(ANY).create(
            team=self.team, kind=kind, config=config, sensitive_config=sensitive_config or {"access_token": "x"}
        )

    def _run_migration(self) -> None:
        with connection.schema_editor() as schema_editor:
            store_tiktok_ads_ids_as_strings(apps, schema_editor)

    def _reload(self, row: Integration) -> Integration:
        return Integration.objects._with_auth(ANY).get(id=row.id)

    def test_converts_tiktok_ids_and_leaves_other_rows_alone(self) -> None:
        tiktok = self._create(
            "tiktok-ads",
            {"advertiser_ids": [LARGE_ID, 12345], "scope": [4], "refreshed_at": 1700000000},
            sensitive_config={"access_token": "x", "user": {"id": OTHER_LARGE_ID}},
        )
        converted = self._create("tiktok-ads", {"advertiser_ids": [str(LARGE_ID)]})
        other_kind = self._create("google-ads", {"customer_id": LARGE_ID})
        with self.assertRaises(LossyNumber):
            snapshot_of(self._reload(tiktok))

        self._run_migration()

        tiktok_after = self._reload(tiktok)
        assert tiktok_after.config == {
            "advertiser_ids": [str(LARGE_ID), "12345"],
            "scope": [4],
            "refreshed_at": 1700000000,
        }
        assert tiktok_after.sensitive_config == {"access_token": "x", "user": {"id": str(OTHER_LARGE_ID)}}
        assert tiktok_after.row_version == tiktok.row_version + 1
        assert snapshot_of(tiktok_after).config["advertiser_ids"] == [str(LARGE_ID), "12345"]

        converted_after = self._reload(converted)
        assert converted_after.config == {"advertiser_ids": [str(LARGE_ID)]}
        assert converted_after.row_version == converted.row_version

        other_after = self._reload(other_kind)
        assert other_after.config == {"customer_id": LARGE_ID}
        assert other_after.row_version == other_kind.row_version

    def test_pages_past_the_batch_size(self) -> None:
        rows = [self._create("tiktok-ads", {"advertiser_ids": [LARGE_ID + i]}) for i in range(101)]

        self._run_migration()

        assert [self._reload(row).config["advertiser_ids"] for row in rows] == [[str(LARGE_ID + i)] for i in range(101)]

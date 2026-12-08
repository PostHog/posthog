from datetime import timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.signals.backend.models import SignalSourceConfig
from products.signals.backend.source_sync_frequency import apply_to_first_import
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource

MINUTES = timedelta(minutes=1)
HOURS = timedelta(hours=1)


class TestSourceSyncFrequency(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # Temporal is the boundary: with no schedule for a table, only the saved frequency changes.
        no_schedule = patch(
            "products.data_warehouse.backend.facade.api.external_data_workflow_exists", return_value=False
        )
        no_schedule.start()
        self.addCleanup(no_schedule.stop)
        self.linear = ExternalDataSource.objects.create(
            team=self.team, source_type="Linear", status="Running", prefix="linear_"
        )

    def _url(self, config_id: str | None = None) -> str:
        base = f"/api/projects/{self.team.id}/signals/source_configs/"
        return f"{base}{config_id}/" if config_id else base

    def _table(
        self,
        interval: timedelta,
        *,
        name: str = "issues",
        sync_type: str = "incremental",
        should_sync: bool = True,
        source: ExternalDataSource | None = None,
    ) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            team=self.team,
            source=source or self.linear,
            name=name,
            should_sync=should_sync,
            sync_type=sync_type,
            sync_frequency_interval=interval,
        )

    def _intervals(self, *tables: ExternalDataSchema) -> list[timedelta | None]:
        return [ExternalDataSchema.objects.get(id=table.id).sync_frequency_interval for table in tables]

    def test_turning_a_source_on_stores_the_default_and_only_shortens_its_tables(self) -> None:
        slow = self._table(6 * HOURS)
        faster = self._table(30 * MINUTES)
        full_refresh = self._table(6 * HOURS, sync_type="full_refresh")
        not_syncing = self._table(6 * HOURS, should_sync=False)
        other_table = self._table(6 * HOURS, name="projects")
        other_source = self._table(
            6 * HOURS,
            name="tickets",
            source=ExternalDataSource.objects.create(
                team=self.team, source_type="Zendesk", status="Running", prefix="zendesk_"
            ),
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._url(), {"source_product": "linear", "source_type": "issue", "enabled": True}, format="json"
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["config"] == {"sync_frequency": "1hour"}
        assert self._intervals(slow, faster, full_refresh, not_syncing, other_table, other_source) == [
            HOURS,
            30 * MINUTES,
            6 * HOURS,
            6 * HOURS,
            6 * HOURS,
            6 * HOURS,
        ]

    def test_a_chosen_value_sets_every_table_but_leaves_faster_and_full_refresh_tables(self) -> None:
        config = SignalSourceConfig.objects.create(
            team=self.team, source_product="linear", source_type="issue", config={"sync_frequency": "1hour"}
        )
        hourly = self._table(HOURS)
        half_hourly = self._table(30 * MINUTES)
        five_minutes = self._table(5 * MINUTES)
        full_refresh = self._table(HOURS, sync_type="full_refresh")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                self._url(str(config.id)), {"config_set": {"sync_frequency": "6hour"}}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["config"] == {"sync_frequency": "6hour"}
        assert self._intervals(hourly, half_hourly, five_minutes, full_refresh) == [
            6 * HOURS,
            6 * HOURS,
            5 * MINUTES,
            HOURS,
        ]

    def test_turning_a_source_on_keeps_a_value_saved_earlier(self) -> None:
        config = SignalSourceConfig.objects.create(
            team=self.team,
            source_product="linear",
            source_type="issue",
            enabled=False,
            config={"sync_frequency": "15min"},
        )
        table = self._table(6 * HOURS)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(self._url(str(config.id)), {"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["config"] == {"sync_frequency": "15min"}
        assert self._intervals(table) == [15 * MINUTES]

    @parameterized.expand(
        [
            ("without_warehouse_scope", ["inbox:write"], status.HTTP_403_FORBIDDEN, HOURS, "1hour"),
            (
                "with_warehouse_scope",
                ["inbox:write", "external_data_source:write"],
                status.HTTP_200_OK,
                15 * MINUTES,
                "15min",
            ),
        ]
    )
    def test_a_chosen_value_needs_the_warehouse_write_scope(
        self, _name, scopes, expected_status, expected_interval, expected_stored
    ) -> None:
        config = SignalSourceConfig.objects.create(
            team=self.team, source_product="linear", source_type="issue", config={"sync_frequency": "1hour"}
        )
        table = self._table(HOURS)
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, secure_value=hash_key_value(raw), scopes=scopes, scoped_teams=[self.team.id]
        )
        self.client.logout()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                self._url(str(config.id)),
                {"config_set": {"sync_frequency": "15min"}},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {raw}",
            )

        assert response.status_code == expected_status, response.json()
        config.refresh_from_db()
        assert config.config == {"sync_frequency": expected_stored}
        assert self._intervals(table) == [expected_interval]

    @parameterized.expand(
        [
            ("shortens_to_the_stored_value", {"sync_frequency": "1hour"}, 6 * HOURS, HOURS),
            ("never_slows_a_table_down", {"sync_frequency": "6hour"}, HOURS, HOURS),
            ("does_nothing_for_a_source_without_a_value", {}, 6 * HOURS, 6 * HOURS),
        ]
    )
    def test_a_table_takes_its_source_value_on_its_first_import(self, _name, source_config, interval, expected) -> None:
        table = self._table(interval)

        apply_to_first_import(self.team.id, table.id, source_config)

        assert self._intervals(table) == [expected]

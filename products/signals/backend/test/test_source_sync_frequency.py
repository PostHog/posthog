from datetime import timedelta
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.models import User
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.signals.backend.models import SignalSourceConfig
from products.signals.backend.source_sync_frequency import apply_to_first_import
from products.warehouse_sources.backend.facade import api as warehouse_api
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

    def _api_key(self, scopes: list[str]) -> str:
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, secure_value=hash_key_value(raw), scopes=scopes, scoped_teams=[self.team.id]
        )
        self.client.logout()
        return raw

    def _linear_config(self, **kwargs: Any) -> SignalSourceConfig:
        return SignalSourceConfig.objects.create(team=self.team, source_product="linear", source_type="issue", **kwargs)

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
        config = self._linear_config(config={"sync_frequency": "1hour"})
        table = self._table(HOURS)
        raw = self._api_key(scopes)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                self._url(str(config.id)),
                {"config_set": {"sync_frequency": "15min"}},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {raw}",
            )

        assert response.status_code == expected_status, response.json()
        config.refresh_from_db()
        assert config.config.get("sync_frequency") == expected_stored
        assert self._intervals(table) == [expected_interval]

    @parameterized.expand(
        [
            # Each of these changes no table now, so it once skipped the check and stored the value anyway.
            ("on_a_disabled_source", {"enabled": False}, {"config_set": {"sync_frequency": "15min"}}, True),
            ("with_no_tables_yet", {}, {"config_set": {"sync_frequency": "15min"}}, False),
            ("when_removing_the_value", {}, {"config_remove": ["sync_frequency"]}, True),
            ("when_saving_the_same_value", {}, {"config_set": {"sync_frequency": "1hour"}}, True),
        ]
    )
    def test_a_chosen_value_is_refused_without_warehouse_access_even_when_no_table_changes(
        self, _name, config_fields, body, with_table
    ) -> None:
        config = self._linear_config(config={"sync_frequency": "1hour"}, **config_fields)
        if with_table:
            self._table(HOURS)
        raw = self._api_key(["inbox:write"])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                self._url(str(config.id)), body, format="json", HTTP_AUTHORIZATION=f"Bearer {raw}"
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        config.refresh_from_db()
        assert config.config == {"sync_frequency": "1hour"}

    def test_turning_a_source_on_without_warehouse_access_stores_a_default_no_table_inherits(self) -> None:
        config = self._linear_config(enabled=False)
        existing = self._table(6 * HOURS)
        raw = self._api_key(["inbox:write"])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                self._url(str(config.id)), {"enabled": True}, format="json", HTTP_AUTHORIZATION=f"Bearer {raw}"
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.config == {"sync_frequency": "1hour"}
        new_table = self._table(6 * HOURS, name="new_issues")
        assert apply_to_first_import(self.team.id, new_table.id, config.config) is False
        assert self._intervals(existing, new_table) == [6 * HOURS, 6 * HOURS]

    def test_the_user_who_stored_a_value_is_kept_for_first_imports_and_never_returned(self) -> None:
        config = self._linear_config(enabled=False)

        response = self.client.patch(self._url(str(config.id)), {"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["config"] == {"sync_frequency": "1hour"}
        config.refresh_from_db()
        assert config.config == {"sync_frequency": "1hour", "sync_frequency_authorized_by": self.user.id}

        # A whole-config save, which cannot see the user, keeps the value and the user.
        response = self.client.patch(self._url(str(config.id)), {"config": {"steering": "Bugs only"}}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.config == {
            "steering": "Bugs only",
            "sync_frequency": "1hour",
            "sync_frequency_authorized_by": self.user.id,
        }

    def test_saving_the_same_value_again_retries_a_table_whose_schedule_update_failed(self) -> None:
        config = self._linear_config(config={"sync_frequency": "1hour"})
        table = self._table(6 * HOURS)

        with (
            patch("products.data_warehouse.backend.facade.api.external_data_workflow_exists", return_value=True),
            patch(
                "products.data_warehouse.backend.facade.api.sync_external_data_job_workflow",
                side_effect=[RuntimeError("Temporal is down"), None],
            ),
            patch("products.data_warehouse.backend.facade.api.is_any_external_data_schema_paused", return_value=True),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                failed = self.client.patch(
                    self._url(str(config.id)), {"config_set": {"sync_frequency": "1hour"}}, format="json"
                )
            assert failed.status_code == status.HTTP_200_OK, failed.json()
            # The saved frequency still matches the schedule Temporal kept.
            assert self._intervals(table) == [6 * HOURS]

            with self.captureOnCommitCallbacks(execute=True):
                retried = self.client.patch(
                    self._url(str(config.id)), {"config_set": {"sync_frequency": "1hour"}}, format="json"
                )

        assert retried.status_code == status.HTTP_200_OK, retried.json()
        assert self._intervals(table) == [HOURS]

    @parameterized.expand(
        [
            ("shortens_to_the_stored_value", {"sync_frequency": "1hour"}, 6 * HOURS, HOURS),
            ("never_slows_a_table_down", {"sync_frequency": "6hour"}, HOURS, HOURS),
            ("does_nothing_for_a_source_without_a_value", {}, 6 * HOURS, 6 * HOURS),
        ]
    )
    def test_a_table_takes_its_source_value_on_its_first_import(self, _name, source_config, interval, expected) -> None:
        table = self._table(interval)

        apply_to_first_import(self.team.id, table.id, {**source_config, "sync_frequency_authorized_by": self.user.id})

        assert self._intervals(table) == [expected]

    @parameterized.expand(
        [
            ("no_stored_user", lambda test: None),
            ("a_deactivated_user", lambda test: test._other_user(is_active=False).id),
            ("a_user_outside_the_organization", lambda test: test._other_user(member=False).id),
        ]
    )
    def test_a_first_import_changes_nothing_without_a_user_to_act_for(self, _name, authorized_by) -> None:
        table = self._table(6 * HOURS)
        user_id = authorized_by(self)
        source_config = {"sync_frequency": "1hour", "sync_frequency_authorized_by": user_id}

        assert apply_to_first_import(self.team.id, table.id, source_config) is False
        assert self._intervals(table) == [6 * HOURS]

    def test_a_first_import_changes_nothing_when_the_stored_user_cannot_edit_the_table(self) -> None:
        table = self._table(6 * HOURS)
        source_config = {"sync_frequency": "1hour", "sync_frequency_authorized_by": self.user.id}

        with patch.object(warehouse_api, "editable_schema_ids", return_value=frozenset()) as editable:
            assert apply_to_first_import(self.team.id, table.id, source_config) is False

        assert editable.call_args.args[:2] == (self.team.id, [table.id])
        assert self._intervals(table) == [6 * HOURS]

    def _other_user(self, *, is_active: bool = True, member: bool = True) -> User:
        user = User.objects.create_user(email=f"other-{is_active}-{member}@example.com", password=None, first_name="")
        user.is_active = is_active
        user.save(update_fields=["is_active"])
        if member:
            self.organization.members.add(user)
        return user

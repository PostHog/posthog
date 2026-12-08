import uuid

from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, patch

from parameterized import parameterized

from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_warehouse.backend.presentation.views.saved_query.incremental_config import (
    CHECK_INCREMENTAL_MAX_QUERY_LENGTH,
    CheckIncrementalThrottle,
)
from products.data_warehouse.backend.presentation.views.saved_query.viewset import DataWarehouseSavedQueryViewSet
from products.data_warehouse.backend.tests.api.test_saved_query import log_in_with_access_to_source
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

GROUPED = "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day"
CONFIG = {"enabled": True, "incremental_key": "day", "unique_key": ["day"]}
TIMESTAMP_COLUMN = {"timestamp": {"hogql": "DateTimeDatabaseField", "clickhouse": "DateTime64(6, 'UTC')"}}


class TestSavedQueryIncremental(APIBaseTest):
    def _url(self, suffix: str = "") -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_queries/{suffix}"

    def _create(self, query: str = GROUPED, incremental: dict | None = None, sync_frequency: str | None = None):
        payload: dict = {"name": "daily_events", "query": {"kind": "HogQLQuery", "query": query}}
        if incremental is not None:
            payload["incremental"] = incremental
        if sync_frequency is not None:
            payload["sync_frequency"] = sync_frequency
        return self.client.post(self._url(), payload)

    def test_saving_an_eligible_incremental_config_round_trips(self):
        response = self._create(incremental=CONFIG)

        assert response.status_code == 201, response.json()
        saved_query = DataWarehouseSavedQuery.objects.get(id=response.json()["id"])
        assert saved_query.incremental_config == {**CONFIG, "lookback_seconds": 0}
        assert response.json()["incremental"]["incremental_key"] == "day"

    @parameterized.expand(
        [
            ("incremental_with_a_cadence", CONFIG, "24hour", True),
            # The SQL editor sends no cadence and calls `materialize` itself, so it must not start a second run.
            ("incremental_without_a_cadence", CONFIG, None, False),
            ("incremental_paused", CONFIG, "never", False),
        ]
    )
    def test_creating_an_incremental_view_with_a_cadence_materializes_it(
        self, _name: str, incremental: dict, sync_frequency: str | None, expect_materialized: bool
    ):
        with (
            patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"),
            patch.object(DataWarehouseSavedQuery, "schedule_materialization") as schedule,
        ):
            response = self._create(incremental=incremental, sync_frequency=sync_frequency)

        assert response.status_code == 201, response.json()
        assert bool(response.json()["is_materialized"]) is expect_materialized
        saved_query = DataWarehouseSavedQuery.objects.get(id=response.json()["id"])
        assert bool(saved_query.is_materialized) is expect_materialized
        assert any(call.kwargs.get("trigger_immediate_run") for call in schedule.call_args_list) is expect_materialized

    @parameterized.expand(
        [
            ("cadence_and_incremental_together", {"incremental": CONFIG, "sync_frequency": "24hour"}, True),
            ("incremental_alone", {"incremental": CONFIG}, False),
        ]
    )
    def test_updating_a_view_to_incremental_with_a_cadence_materializes_it(
        self, _name: str, patch_body: dict, expect_materialized: bool
    ):
        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            view_id = self._create().json()["id"]
            with patch.object(DataWarehouseSavedQuery, "schedule_materialization") as schedule:
                response = self.client.patch(self._url(f"{view_id}/"), patch_body)

        assert response.status_code == 200, response.json()
        assert bool(response.json()["is_materialized"]) is expect_materialized
        assert any(call.kwargs.get("trigger_immediate_run") for call in schedule.call_args_list) is expect_materialized

    @parameterized.expand(
        [
            (
                "unique_key_misses_a_grouping_column",
                "SELECT toStartOfDay(timestamp) AS day, event, count() AS c FROM events GROUP BY day, event",
                "GROUP BY",
            ),
            (
                "limit_inside_a_materialized_view_it_reads",
                "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM recent_events GROUP BY day",
                "LIMIT",
            ),
        ]
    )
    def test_an_ineligible_query_is_rejected_with_the_reason(self, _name: str, query: str, expected: str):
        """The 400 has to name the construct, or the user has no way to fix it."""
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="recent_events",
            query={"kind": "HogQLQuery", "query": "SELECT timestamp FROM events ORDER BY timestamp DESC LIMIT 100"},
            columns=TIMESTAMP_COLUMN,
            is_materialized=True,
            table=DataWarehouseTable.objects.create(
                team=self.team, name="recent_events_tbl", format="Delta", columns=TIMESTAMP_COLUMN
            ),
        )

        response = self._create(query=query, incremental=CONFIG)

        assert response.status_code == 400
        assert response.json()["attr"] == "incremental"
        assert expected in response.json()["detail"]

    @parameterized.expand(
        [
            ("nullable", CONFIG, "Nullable(DateTime64(6, 'UTC'))", "can be null"),
            ("missing", {**CONFIG, "unique_key": ["event"]}, "DateTime64(6, 'UTC')", "not in the query's output"),
        ]
    )
    def test_a_unique_key_that_cannot_identify_a_row_is_refused_at_save(
        self, _name: str, incremental: dict, day_type: str, expected: str
    ):
        response = self.client.post(
            self._url(),
            {
                "name": "daily_events",
                "query": {"kind": "HogQLQuery", "query": GROUPED},
                "types": [["day", day_type], ["c", "UInt64"]],
                "incremental": incremental,
            },
        )

        assert response.status_code == 400, response.json()
        assert response.json()["attr"] == "incremental"
        assert expected in response.json()["detail"]
        assert response.json()["extra"] == {"blocked_keys": ["unique_key"]}

    @parameterized.expand(
        [
            ("incremental", {"incremental": CONFIG}, ["day", "day"], 400),
            ("scheduled", {"sync_frequency": "24hour"}, ["day", "Day"], 400),
            ("not_materialized", {}, ["day", "day"], 201),
        ]
    )
    def test_a_repeated_output_column_is_refused_when_the_view_materializes(
        self, _name: str, materialization: dict, names: list[str], expected_status: int
    ):
        response = self.client.post(
            self._url(),
            {
                "name": "daily_events",
                "query": {"kind": "HogQLQuery", "query": GROUPED},
                "types": [[name, "DateTime64(6, 'UTC')"] for name in names] + [["c", "UInt64"]],
                **materialization,
            },
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == 400:
            assert response.json()["attr"] == "query"
            for name in set(names):
                assert f'"{name}"' in response.json()["detail"]

    def test_a_disabled_config_skips_the_eligibility_check(self):
        """Turning it off must never be blocked by why it could not be turned on."""
        response = self._create(
            query="SELECT toStartOfDay(timestamp) AS day, event, count() AS c FROM events GROUP BY day, event",
            incremental={**CONFIG, "enabled": False},
        )

        assert response.status_code == 201, response.json()

    def test_incremental_history_comes_from_saved_state(self):
        created = self._create()
        saved_query_id = created.json()["id"]
        assert created.json()["has_incremental_history"] is False

        saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)
        saved_query.incremental_state = {"has_incremental_history": True}
        saved_query.save(update_fields=["incremental_state"])

        response = self.client.get(self._url(f"{saved_query_id}/"))

        assert response.status_code == 200, response.json()
        assert response.json()["has_incremental_history"] is True

    def test_disabled_legacy_config_counts_as_incremental_history(self):
        response = self._create(incremental={**CONFIG, "enabled": False})

        assert response.status_code == 201, response.json()
        assert response.json()["has_incremental_history"] is True

    def test_incremental_state_is_read_only(self):
        created = self._create(incremental=CONFIG)
        saved_query_id = created.json()["id"]

        response = self.client.patch(
            self._url(f"{saved_query_id}/"),
            {"incremental_state": {"watermark": "2026-01-01T00:00:00+00:00"}},
        )

        assert response.status_code == 200, response.json()
        assert DataWarehouseSavedQuery.objects.get(id=saved_query_id).incremental_state is None

    def test_changing_the_query_alone_is_checked_against_the_stored_config(self):
        """Otherwise a query incremental cannot serve saves while the view stays incremental, and
        only fails at the next run."""
        created = self._create(incremental=CONFIG)

        response = self.client.patch(
            self._url(f"{created.json()['id']}/"),
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "SELECT toStartOfDay(timestamp) AS day, event, count() AS c "
                    "FROM events GROUP BY day, event",
                }
            },
        )

        assert response.status_code == 400
        assert "GROUP BY" in response.json()["detail"]

    def test_check_incremental_reports_candidates_without_a_config(self):
        response = self.client.post(self._url("check_incremental/"), {"query": GROUPED})

        assert response.status_code == 200, response.json()
        assert response.json()["key_candidates"] == ["day"]
        assert response.json()["eligible"] is True

    def test_check_incremental_reports_blockers_for_a_config(self):
        response = self.client.post(
            self._url("check_incremental/"),
            {"query": f"{GROUPED} LIMIT 10", "incremental_key": "day", "unique_key": ["day"]},
        )

        assert response.status_code == 200, response.json()
        assert response.json()["eligible"] is False
        assert any("LIMIT" in blocker for blocker in response.json()["blockers"])

    def test_check_incremental_expands_star_to_real_columns(self):
        response = self.client.post(self._url("check_incremental/"), {"query": "SELECT * FROM events"})

        assert response.status_code == 200, response.json()
        assert "timestamp" in response.json()["key_candidates"]
        assert "*" not in response.json()["key_candidates"]

    @parameterized.expand([("member_of_the_project", None, 200), ("denied_the_source", "none", 400)])
    def test_check_incremental_expands_star_against_the_querys_connection(
        self, _name: str, source_access_level: str | None, expected_status: int
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.COMPLETED,
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432, "database": "shop", "user": "u", "schema": "shop"},
        )
        DataWarehouseTable.objects.create(
            name="orders",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            url_pattern="",
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        if source_access_level is not None:
            log_in_with_access_to_source(self, source, source_access_level)

        response = self.client.post(
            self._url("check_incremental/"), {"query": "SELECT * FROM orders", "connection_id": str(source.pk)}
        )

        assert response.status_code == expected_status, response.json()
        assert response.json().get("key_candidates") == (["id"] if expected_status == 200 else None)

    def test_a_star_query_saves_with_a_config_naming_an_expanded_column(self):
        response = self._create(
            query="SELECT * FROM events",
            incremental={"enabled": True, "incremental_key": "timestamp", "unique_key": ["uuid"]},
        )

        assert response.status_code == 201, response.json()

    def test_check_incremental_rejects_an_oversized_query(self):
        # Parsing runs synchronously on an API worker, so the body has to be bounded before it
        # reaches the parser.
        oversized = "SELECT 1 -- " + "x" * CHECK_INCREMENTAL_MAX_QUERY_LENGTH
        response = self.client.post(self._url("check_incremental/"), {"query": oversized})

        assert response.status_code == 400
        assert response.json()["attr"] == "query"

    def test_check_incremental_declares_a_per_caller_throttle(self):
        # A scripted flood of large bodies has to hit a rate limit; this fails if the throttle is
        # dropped from the action.
        assert DataWarehouseSavedQueryViewSet.check_incremental.kwargs["throttle_classes"] == [CheckIncrementalThrottle]

    def test_run_with_full_refresh_clears_the_watermark(self):
        """Dropping the watermark is the whole mechanism for a rebuild: the next run finds no
        progress to build on."""
        created = self._create(incremental=CONFIG)
        saved_query = DataWarehouseSavedQuery.objects.get(id=created.json()["id"])
        saved_query.incremental_state = {"watermark": "2026-01-01T00:00:00+00:00", "definition_fingerprint": "abc"}
        saved_query.save(update_fields=["incremental_state"])

        with patch("products.data_modeling.backend.logic.node_materialization.sync_connect", return_value=AsyncMock()):
            response = self.client.post(self._url(f"{saved_query.id}/run/"), {"full_refresh": True})

        assert response.status_code == 200, response.json()
        saved_query.refresh_from_db()
        assert "watermark" not in (saved_query.incremental_state or {})

    def test_run_without_full_refresh_leaves_the_watermark(self):
        created = self._create(incremental=CONFIG)
        saved_query = DataWarehouseSavedQuery.objects.get(id=created.json()["id"])
        saved_query.incremental_state = {"watermark": "2026-01-01T00:00:00+00:00"}
        saved_query.save(update_fields=["incremental_state"])

        with patch("products.data_modeling.backend.logic.node_materialization.sync_connect", return_value=AsyncMock()):
            response = self.client.post(self._url(f"{saved_query.id}/run/"), {})

        assert response.status_code == 200, response.json()
        saved_query.refresh_from_db()
        assert saved_query.incremental_state["watermark"] == "2026-01-01T00:00:00+00:00"

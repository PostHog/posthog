from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized

from products.data_modeling.backend.facade.api import IncrementalConfig, definition_fingerprint
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

QUERY = "SELECT event AS id, count() AS c FROM events GROUP BY id"
CHECK = {"strategy": "check", "unique_key": ["id"]}
STORED_COLUMNS = {
    "id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True},
    "c": {"hogql": "IntegerDatabaseField", "clickhouse": "UInt64", "valid": True},
}
INCREMENTAL = {"enabled": True, "incremental_key": "id", "unique_key": ["id"]}
RECORDED = {"run_sequence": 4, "history_table_uri": "s3://bucket/history_1", "lock_job_id": "job-4"}


def _flag(enabled: bool = True):
    return patch("products.data_modeling.backend.logic.snapshot.snapshot_materialization_enabled", return_value=enabled)


class TestSavedQuerySnapshot(APIBaseTest):
    def _url(self, suffix: str = "") -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_queries/{suffix}"

    def _create(self, snapshot: dict | None, **extra):
        payload = {"name": "customers", "query": {"kind": "HogQLQuery", "query": QUERY}, "snapshot": snapshot, **extra}
        return self.client.post(self._url(), payload, format="json")

    def _recorded(self) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="customers",
            query={"kind": "HogQLQuery", "query": QUERY},
            columns=STORED_COLUMNS,
            snapshot_config=CHECK,
            snapshot_state=RECORDED,
        )

    def test_a_check_snapshot_round_trips(self):
        with _flag():
            response = self._create(CHECK)

        assert response.status_code == 201, response.json()
        assert response.json()["snapshot"] == CHECK
        assert DataWarehouseSavedQuery.objects.get(id=response.json()["id"]).snapshot_config == CHECK

    @parameterized.expand(
        [
            ("flag_off", CHECK, {}, False, "not available for this project"),
            ("timestamp_strategy", {"strategy": "timestamp", "unique_key": ["id"]}, {}, True, "Only the 'check'"),
            ("repeated_key_column", {"strategy": "check", "unique_key": ["id", "id"]}, {}, True, "more than once"),
            (
                "also_incremental",
                CHECK,
                {"incremental": {"enabled": True, "incremental_key": "id", "unique_key": ["id"]}},
                True,
                "keeps a history or updates rows incrementally",
            ),
        ]
    )
    def test_a_snapshot_that_cannot_run_is_refused_at_save(
        self, _name: str, snapshot: dict, extra: dict, enabled: bool, expected: str
    ):
        with _flag(enabled):
            response = self._create(snapshot, **extra)

        assert response.status_code == 400, response.json()
        assert expected in str(response.json())
        assert not DataWarehouseSavedQuery.objects.filter(team=self.team, name="customers").exists()

    @parameterized.expand(
        [
            ("new_unique_key", {"snapshot": {"strategy": "check", "unique_key": ["id", "c"]}}, "unique key"),
            ("history_turned_off", {"snapshot": None}, "stops keeping history"),
            (
                "column_removed",
                {
                    "query": {"kind": "HogQLQuery", "query": "SELECT event AS id FROM events"},
                    "types": [["id", "String"]],
                },
                "c is removed",
            ),
            (
                "column_retyped",
                {
                    "query": {"kind": "HogQLQuery", "query": "SELECT event AS id, 1 AS c FROM events"},
                    "types": [["id", "String"], ["c", "String"]],
                },
                "c changes type",
            ),
        ]
    )
    def test_a_change_that_deletes_history_needs_confirmation(self, _name: str, body: dict, reason: str):
        view = self._recorded()
        body = {**body, "edited_history_id": str(view.query_revision)}

        with _flag():
            refused = self.client.patch(self._url(f"{view.id}/"), body, format="json")
            view.refresh_from_db()
            assert refused.status_code == 400, refused.json()
            assert reason in refused.json()["detail"]
            assert view.snapshot_state == RECORDED

            confirmed = self.client.patch(
                self._url(f"{view.id}/"), {**body, "confirm_history_reset": True}, format="json"
            )

        assert confirmed.status_code == 200, confirmed.json()
        view.refresh_from_db()
        assert view.snapshot_state == {"run_sequence": 4}

    @parameterized.expand(
        [
            ("incremental_to_snapshot", {"incremental_config": INCREMENTAL}, {"incremental": None, "snapshot": CHECK}),
            ("snapshot_to_incremental", {"snapshot_config": CHECK}, {"snapshot": None, "incremental": INCREMENTAL}),
        ]
    )
    def test_one_request_switches_between_history_and_incremental(self, _name: str, stored: dict, body: dict):
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="customers",
            query={"kind": "HogQLQuery", "query": QUERY},
            columns=STORED_COLUMNS,
            **stored,
        )

        with _flag():
            response = self.client.patch(
                self._url(f"{view.id}/"), {**body, "edited_history_id": str(view.query_revision)}, format="json"
            )

        assert response.status_code == 200, response.json()
        view.refresh_from_db()
        assert view.snapshot_config == body["snapshot"]
        assert bool((view.incremental_config or {}).get("enabled")) == (body["incremental"] is not None)

    def test_one_request_setting_history_and_incremental_is_refused(self):
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="customers",
            query={"kind": "HogQLQuery", "query": QUERY},
            columns=STORED_COLUMNS,
            incremental_config=INCREMENTAL,
        )

        with _flag():
            response = self.client.patch(
                self._url(f"{view.id}/"),
                {"incremental": INCREMENTAL, "snapshot": CHECK, "edited_history_id": str(view.query_revision)},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "keeps a history or updates rows incrementally" in str(response.json())

    def test_an_added_column_keeps_the_history(self):
        view = self._recorded()

        with _flag():
            response = self.client.patch(
                self._url(f"{view.id}/"),
                {
                    "query": {"kind": "HogQLQuery", "query": f"SELECT *, 'free' AS plan FROM ({QUERY})"},
                    "types": [["id", "String"], ["c", "UInt64"], ["plan", "String"]],
                    "edited_history_id": str(view.query_revision),
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        view.refresh_from_db()
        assert view.snapshot_state == RECORDED


class TestCheckMaterializationChange(APIBaseTest):
    def _view(self, **fields) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="customers",
            query={"kind": "HogQLQuery", "query": QUERY},
            columns=STORED_COLUMNS,
            **fields,
        )

    def _built_incrementally(self) -> DataWarehouseSavedQuery:
        fingerprint = definition_fingerprint(
            {"kind": "HogQLQuery", "query": QUERY}, IncrementalConfig(incremental_key="id", unique_key=("id",))
        )
        return self._view(incremental_config=INCREMENTAL, incremental_state={"definition_fingerprint": fingerprint})

    def _check(self, view: DataWarehouseSavedQuery, body: dict) -> dict:
        response = self.client.post(
            f"/api/environments/{self.team.pk}/warehouse_saved_queries/{view.id}/check_materialization_change/",
            body,
            format="json",
        )
        assert response.status_code == 200, response.json()
        return response.json()

    @parameterized.expand(
        [
            ("full_refresh_to_incremental", False, {"incremental": INCREMENTAL}, True),
            ("new_unique_key", True, {"incremental": {**INCREMENTAL, "unique_key": ["id", "c"]}}, True),
            ("new_query", True, {"query": f"SELECT * FROM ({QUERY}) WHERE c > 1"}, True),
            ("lookback_only", True, {"incremental": {**INCREMENTAL, "lookback_seconds": 3600}}, False),
            ("reformatted_query", True, {"query": QUERY.replace(" FROM", "\nFROM")}, False),
            ("incremental_to_full_refresh", True, {"incremental": None}, False),
            ("nothing_changes", True, {}, False),
        ]
    )
    def test_reports_whether_an_incremental_change_rebuilds_the_table(
        self, _name: str, built_incrementally: bool, body: dict, rebuilds: bool
    ):
        view = self._built_incrementally() if built_incrementally else self._view()

        result = self._check(view, body)

        assert result["rebuilds"] is rebuilds
        assert result["history_reset_required"] is False

    @parameterized.expand(
        [
            ("new_unique_key", {"snapshot": {"strategy": "check", "unique_key": ["id", "c"]}}, "unique key"),
            ("history_turned_off", {"snapshot": None}, "Turning off history"),
            ("same_unique_key", {"snapshot": CHECK}, None),
            ("query_edit", {"query": f"SELECT * FROM ({QUERY}) WHERE c > 1"}, None),
        ]
    )
    def test_reports_whether_a_change_deletes_the_recorded_history(self, _name: str, body: dict, reason: str | None):
        view = self._view(snapshot_config=CHECK, snapshot_state=RECORDED)

        result = self._check(view, body)

        assert result["history_reset_required"] is (reason is not None)
        assert (reason or "") in (result["history_reset_reason"] or "")
        assert result["rebuilds"] is False

    @parameterized.expand(
        [
            ("turned_on", {}, {"snapshot": CHECK}),
            # A history model that never ran has nothing to delete yet.
            ("key_changed_before_any_run", {"snapshot_config": CHECK}, {"snapshot": {**CHECK, "unique_key": ["c"]}}),
        ]
    )
    def test_a_model_with_no_recorded_history_needs_no_confirmation(self, _name: str, stored: dict, body: dict):
        result = self._check(self._view(**stored), body)

        assert result == {"rebuilds": False, "history_reset_required": False, "history_reset_reason": None}

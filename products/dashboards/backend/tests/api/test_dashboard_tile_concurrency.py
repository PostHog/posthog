from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic

from posthog.test.base import NonAtomicAPIBaseTest
from unittest.mock import Mock, patch

from django.db import connection, connections, transaction

from rest_framework import status
from rest_framework.test import APIClient

from posthog.models.sharing_configuration import SharingConfiguration
from posthog.test.warehouse_access import WAREHOUSE_ACCESS_CONTROL_FLAG, deny_warehouse_table_to_member

from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile, Text
from products.product_analytics.backend.facade.models import Insight


class TestDashboardTileConcurrency(NonAtomicAPIBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def _request(
        self,
        dashboard: Dashboard,
        payload: dict[str, object],
        backend: Queue[int],
        *,
        text_update: bool = False,
        copy_tile: bool = False,
        share_enable: bool = False,
        after_lock: Callable[[], None] | None = None,
    ) -> int:
        conn = connections["default"]
        first_lock = True
        published = False

        def trace_lock(
            execute: Callable[..., object], sql: str, params: object, many: bool, context: dict[str, object]
        ) -> object:
            nonlocal first_lock, published
            # Publish before any statement: the request can block on the dashboard row before the tile lock.
            if not published:
                published = True
                with conn.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend.put(cursor.fetchone()[0])
            is_first_lock = first_lock and "FOR UPDATE" in sql and DashboardTile._meta.db_table in sql
            if is_first_lock:
                first_lock = False
            result = execute(sql, params, many, context)
            if is_first_lock and after_lock is not None:
                after_lock()
            return result

        try:
            client = APIClient()
            client.force_authenticate(self.user)
            with conn.execute_wrapper(trace_lock):
                url = f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/"
                if text_update:
                    response = client.post(f"{url}update_text_tile/", payload, format="json")
                elif copy_tile:
                    response = client.post(f"{url}copy_tile/", payload, format="json")
                elif share_enable:
                    response = client.patch(f"{url}sharing", payload, format="json")
                else:
                    response = client.patch(url, payload, format="json")
            return response.status_code
        finally:
            conn.close()

    def _wait_for_blocked_request(self, backend: int) -> None:
        deadline = monotonic() + 10
        while monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [backend])
                if cursor.fetchone()[0]:
                    return
        self.fail("The request did not wait for a database lock.")

    def test_waiting_text_edit_reads_content_created_by_first_edit(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Destination")
        source = Dashboard.objects.create(team=self.team, name="Source")
        text = Text.objects.create(team=self.team, body="Original")
        tile = DashboardTile.objects.create(dashboard=dashboard, text=text)
        DashboardTile.objects.create(dashboard=source, text=text)
        backend: Queue[int] = Queue()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                DashboardTile.objects.select_for_update(of=("self",)).get(pk=tile.pk)
                pending = executor.submit(
                    self._request,
                    dashboard,
                    {"tile_id": tile.pk, "body": "Second edit"},
                    backend,
                    text_update=True,
                )
                self._wait_for_blocked_request(backend.get(timeout=10))
                response = self.client.post(
                    f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/update_text_tile/",
                    {"tile_id": tile.pk, "body": "First edit"},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(pending.result(timeout=15), status.HTTP_200_OK)

        tile.refresh_from_db()
        text.refresh_from_db()
        assert tile.text is not None
        self.assertEqual(tile.text.body, "Second edit")
        self.assertEqual(text.body, "Original")

    def test_batch_edits_with_opposite_tile_orders_both_complete(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Dashboard")
        texts = [Text.objects.create(team=self.team, body=f"Original {index}") for index in range(2)]
        tiles = [DashboardTile.objects.create(dashboard=dashboard, text=text) for text in texts]
        first_locked = Event()
        release_first = Event()
        first_backend: Queue[int] = Queue()
        second_backend: Queue[int] = Queue()

        def hold_first_lock() -> None:
            first_locked.set()
            self.assertTrue(release_first.wait(timeout=10))

        def payload(order: list[DashboardTile], body: str) -> dict[str, object]:
            return {"tiles": [{"id": tile.id, "text": {"id": tile.text_id, "body": body}} for tile in order]}

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                self._request, dashboard, payload(tiles, "First edit"), first_backend, after_lock=hold_first_lock
            )
            try:
                self.assertTrue(first_locked.wait(timeout=10))
                second = executor.submit(
                    self._request, dashboard, payload(list(reversed(tiles)), "Second edit"), second_backend
                )
                self._wait_for_blocked_request(second_backend.get(timeout=10))
            finally:
                release_first.set()
            self.assertEqual(first.result(timeout=15), status.HTTP_200_OK)
            self.assertEqual(second.result(timeout=15), status.HTTP_200_OK)

        for text in texts:
            text.refresh_from_db()
            self.assertEqual(text.body, "Second edit")

    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True)
    def test_filter_save_racing_a_share_enable_is_checked_against_the_shared_state(self, _flag: Mock) -> None:
        denied_filter = deny_warehouse_table_to_member(self.organization, self.team, self.user)
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="Dashboard")
        backend: Queue[int] = Queue()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Dashboard.objects.select_for_update().get(pk=dashboard.pk)
                SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
                pending = executor.submit(
                    self._request, dashboard, {"filters": {"properties": [denied_filter]}}, backend
                )
                self._wait_for_blocked_request(backend.get(timeout=10))
            self.assertEqual(pending.result(timeout=15), status.HTTP_400_BAD_REQUEST)

        dashboard.refresh_from_db()
        self.assertEqual(dashboard.filters, {})

    def test_rename_racing_a_filter_change_keeps_the_changed_filters(self) -> None:
        stale_filters = {"properties": [{"type": "event", "key": "plan", "value": "free", "operator": "exact"}]}
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="Before", filters=stale_filters)
        backend: Queue[int] = Queue()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Dashboard.objects.select_for_update().get(pk=dashboard.pk)
                Dashboard.objects.filter(pk=dashboard.pk).update(filters={})
                pending = executor.submit(self._request, dashboard, {"name": "After"}, backend)
                self._wait_for_blocked_request(backend.get(timeout=10))
            self.assertEqual(pending.result(timeout=15), status.HTTP_200_OK)

        dashboard.refresh_from_db()
        self.assertEqual(dashboard.name, "After")
        self.assertEqual(dashboard.filters, {})

    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True)
    def test_share_enable_racing_an_insight_edit_checks_the_edited_query(self, _flag: Mock) -> None:
        deny_warehouse_table_to_member(self.organization, self.team, self.user)
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="Dashboard")
        insight = Insight.objects.create(
            team=self.team, created_by=self.user, query={"kind": "HogQLQuery", "query": "SELECT 1"}
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        backend: Queue[int] = Queue()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Insight.objects.select_for_update(no_key=True).get(pk=insight.pk)
                Insight.objects.filter(pk=insight.pk).update(
                    query={"kind": "HogQLQuery", "query": "SELECT count() FROM denied_warehouse_table"}
                )
                pending = executor.submit(self._request, dashboard, {"enabled": True}, backend, share_enable=True)
                self._wait_for_blocked_request(backend.get(timeout=10))
            self.assertEqual(pending.result(timeout=15), status.HTTP_400_BAD_REQUEST)

        self.assertFalse(SharingConfiguration.objects.filter(dashboard=dashboard, enabled=True).exists())

    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True)
    def test_share_enable_racing_a_filter_save_is_checked_against_the_saved_filters(self, _flag: Mock) -> None:
        denied_filter = deny_warehouse_table_to_member(self.organization, self.team, self.user)
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="Dashboard")
        backend: Queue[int] = Queue()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Dashboard.objects.select_for_update(no_key=True).get(pk=dashboard.pk)
                Dashboard.objects.filter(pk=dashboard.pk).update(filters={"properties": [denied_filter]})
                pending = executor.submit(self._request, dashboard, {"enabled": True}, backend, share_enable=True)
                self._wait_for_blocked_request(backend.get(timeout=10))
            self.assertEqual(pending.result(timeout=15), status.HTTP_400_BAD_REQUEST)

        self.assertFalse(SharingConfiguration.objects.filter(dashboard=dashboard, enabled=True).exists())

    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True)
    def test_tile_copy_racing_an_insight_edit_checks_the_edited_query(self, _flag: Mock) -> None:
        deny_warehouse_table_to_member(self.organization, self.team, self.user)
        source = Dashboard.objects.create(team=self.team, created_by=self.user, name="Source")
        destination = Dashboard.objects.create(team=self.team, created_by=self.user, name="Destination")
        SharingConfiguration.objects.create(team=self.team, dashboard=destination, enabled=True)
        insight = Insight.objects.create(
            team=self.team, created_by=self.user, query={"kind": "HogQLQuery", "query": "SELECT 1"}
        )
        tile = DashboardTile.objects.create(dashboard=source, insight=insight)
        backend: Queue[int] = Queue()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Insight.objects.select_for_update(no_key=True).get(pk=insight.pk)
                Insight.objects.filter(pk=insight.pk).update(
                    query={"kind": "HogQLQuery", "query": "SELECT count() FROM denied_warehouse_table"}
                )
                pending = executor.submit(
                    self._request,
                    destination,
                    {"fromDashboardId": source.pk, "tileId": tile.pk},
                    backend,
                    copy_tile=True,
                )
                self._wait_for_blocked_request(backend.get(timeout=10))
            self.assertEqual(pending.result(timeout=15), status.HTTP_400_BAD_REQUEST)

        self.assertFalse(DashboardTile.objects.filter(dashboard=destination).exists())

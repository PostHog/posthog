from typing import Any

from posthog.test.base import APIBaseTest

from django.db import connection
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from rest_framework import status

from products.signals.backend.models import SignalReport
from products.signals.backend.spaces import logic
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceReport


class TestReportListBySpace(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.checkout = logic.create_space(team=self.team, user=self.user, name="Checkout")
        self.payments = logic.create_space(team=self.team, user=self.user, name="Payments")

    def _reports_url(self, suffix: str = "") -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{suffix}"

    def _report(self, title: str, **kwargs: Any) -> SignalReport:
        return SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY, title=title, **kwargs)

    def _file(self, report: SignalReport, *spaces: SignalSpace) -> SignalReport:
        for space in spaces:
            SignalSpaceReport.all_teams.create(team=self.team, space=space, report=report, source="person")
        return report

    @parameterized.expand([("query_parameter",), ("space_path",)])
    def test_lists_only_the_reports_in_the_space_with_every_space_they_are_in(self, how: str) -> None:
        both = self._file(self._report("In both"), self.checkout, self.payments)
        only_checkout = self._file(self._report("Only checkout"), self.checkout)
        self._file(self._report("Only payments"), self.payments)
        self._report("In none")

        if how == "query_parameter":
            response = self.client.get(self._reports_url(), {"space_id": str(self.checkout.id)})
        else:
            response = self.client.get(f"/api/projects/{self.team.id}/signals/spaces/{self.checkout.id}/reports/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        rows = {row["id"]: sorted(row["space_ids"]) for row in response.json()["results"]}
        assert rows == {
            str(both.id): sorted([str(self.checkout.id), str(self.payments.id)]),
            str(only_checkout.id): [str(self.checkout.id)],
        }

    def test_every_row_of_the_unfiltered_list_and_the_detail_carry_space_ids(self) -> None:
        filed = self._file(self._report("Filed"), self.payments)
        unfiled = self._report("Unfiled")

        rows = {row["id"]: row["space_ids"] for row in self.client.get(self._reports_url()).json()["results"]}
        detail = self.client.get(self._reports_url(f"{filed.id}/")).json()

        assert rows == {str(filed.id): [str(self.payments.id)], str(unfiled.id): []}
        assert detail["space_ids"] == [str(self.payments.id)]

    def test_section_counts_take_the_space_filter(self) -> None:
        self._file(self._report("Checkout one"), self.checkout)
        self._file(self._report("Checkout two"), self.checkout, self.payments)
        self._report("Elsewhere")

        in_space = self.client.get(self._reports_url("section_counts/"), {"space_id": str(self.checkout.id)})
        everywhere = self.client.get(self._reports_url("section_counts/"))

        assert in_space.status_code == status.HTTP_200_OK, in_space.json()
        assert in_space.json() == {"pull_requests": 0, "reports": 2}
        assert everywhere.json() == {"pull_requests": 0, "reports": 3}

    def test_a_space_whose_collection_is_nested_filters_to_nothing_until_it_moves_back(self) -> None:
        filed = self._file(self._report("Filed"), self.checkout)
        move_url = f"/api/projects/{self.team.id}/file_system/{self.checkout.collection_id}/move/"
        in_space = {"space_id": str(self.checkout.id)}

        nested = self.client.post(move_url, {"new_path": "Archive/Checkout"})
        hidden = (
            self.client.get(self._reports_url(), in_space).json()["results"],
            self.client.get(self._reports_url("section_counts/"), in_space).json()["reports"],
        )
        restored = self.client.post(move_url, {"new_path": "Checkout"})
        shown = (
            [row["id"] for row in self.client.get(self._reports_url(), in_space).json()["results"]],
            self.client.get(self._reports_url("section_counts/"), in_space).json()["reports"],
        )

        assert (nested.status_code, restored.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
        assert hidden == ([], 0)
        assert shown == ([str(filed.id)], 1)

    def test_refuses_a_space_id_that_is_not_a_uuid(self) -> None:
        response = self.client.get(self._reports_url(), {"space_id": "checkout"})

        assert (response.status_code, response.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "space_id")

    def test_the_query_count_does_not_grow_with_the_page_size(self) -> None:
        for i in range(10):
            spaces = (self.checkout, self.payments) if i % 2 else (self.checkout,)
            self._file(self._report(f"Report {i}"), *spaces)
        self.client.get(self._reports_url(), {"limit": 2})

        with CaptureQueriesContext(connection) as small_page:
            small = self.client.get(self._reports_url(), {"limit": 2})
        with CaptureQueriesContext(connection) as large_page:
            large = self.client.get(self._reports_url(), {"limit": 10})

        assert (len(small.json()["results"]), len(large.json()["results"])) == (2, 10)
        assert all(row["space_ids"] for row in large.json()["results"])
        assert len(large_page.captured_queries) == len(small_page.captured_queries)

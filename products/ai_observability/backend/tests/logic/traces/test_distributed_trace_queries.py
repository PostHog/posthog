from posthog.test.base import APIBaseTest
from unittest.mock import patch

from posthog.constants import AvailableFeature

from products.access_control.backend.models.access_control import AccessControl
from products.ai_observability.backend.logic.traces.distributed_trace_queries import load_stored_trace_ids

A = "0af7651916cd43dd8448eb211c80319c"
B = "b7ad6b7169203331b7ad6b7169203331"
FIND = "products.ai_observability.backend.logic.traces.distributed_trace_queries.find_stored_trace_ids"


class TestLoadStoredTraceIds(APIBaseTest):
    def test_returns_the_ids_tracing_stores(self) -> None:
        with patch(FIND, return_value=frozenset({A})) as find:
            assert load_stored_trace_ids(self.team, self.user, [A, B]) == frozenset({A})

        find.assert_called_once_with(self.team, [A, B])

    def test_a_viewer_without_tracing_access_gets_none_and_no_span_read(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource="tracing",
            access_level="none",
            organization_member=self.organization_membership,
        )

        with patch(FIND) as find:
            assert load_stored_trace_ids(self.team, self.user, [A]) == frozenset()

        find.assert_not_called()

    def test_an_internal_call_skips_the_access_check(self) -> None:
        with patch(FIND, return_value=frozenset({A})):
            assert load_stored_trace_ids(self.team, None, [A]) == frozenset({A})

    def test_no_span_read_without_candidates(self) -> None:
        with patch(FIND) as find:
            assert load_stored_trace_ids(self.team, self.user, []) == frozenset()

        find.assert_not_called()

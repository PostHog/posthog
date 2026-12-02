import uuid

import pytest
from posthog.test.base import BaseTest

from django.db import IntegrityError, transaction

from products.workflows.backend.models import HogFlow, HogFlowABTest, HogFlowABTestAssignment

ARMS = [{"key": "control", "weight": 50}, {"key": "challenger", "weight": 50}]


class TestHogFlowABTestModel(BaseTest):
    def _test(self, flow: HogFlow, **kwargs) -> HogFlowABTest:
        return HogFlowABTest.objects.unscoped().create(
            team=self.team, hog_flow=flow, action_id="ab", arms=ARMS, metric={"kind": "clicks"}, **kwargs
        )

    def test_a_step_has_one_running_test_and_a_stopped_one_does_not_count(self):
        flow = HogFlow.objects.create(team=self.team, name="Flow")
        first = self._test(flow)

        with pytest.raises(IntegrityError), transaction.atomic():
            self._test(flow)

        first.status = HogFlowABTest.Status.STOPPED
        first.save()
        assert self._test(flow).status == HogFlowABTest.Status.RUNNING

    def test_a_person_has_one_arm_per_test(self):
        test = self._test(HogFlow.objects.create(team=self.team, name="Flow"))
        person_id = uuid.uuid4()
        HogFlowABTestAssignment.objects.unscoped().create(
            team=self.team, test=test, person_id=person_id, arm="control", run_id="r1"
        )

        with pytest.raises(IntegrityError), transaction.atomic():
            HogFlowABTestAssignment.objects.unscoped().create(
                team=self.team, test=test, person_id=person_id, arm="challenger", run_id="r2"
            )

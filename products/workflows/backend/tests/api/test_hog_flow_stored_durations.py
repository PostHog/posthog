from uuid import UUID

from posthog.test.base import APIBaseTest

from parameterized import parameterized

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.presentation.views.hog_flow import set_workflow_enabled

TRIGGER = {
    "id": "trigger_node",
    "name": "trigger",
    "type": "trigger",
    "config": {
        "type": "event",
        "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
    },
}

DATE_DELAY = {"delay_until": {"expression": "person.properties.trial_end"}}


def delay(config: dict, step_id: str = "d1") -> dict:
    return {"id": step_id, "name": step_id, "type": "delay", "config": config}


def wait(max_wait_duration) -> dict:
    return {
        "id": "w1",
        "name": "w1",
        "type": "wait_until_condition",
        "config": {
            "condition": {"filters": None},
            "events": [
                {"filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]}}
            ],
            "max_wait_duration": max_wait_duration,
        },
    }


def cap_error(field: str, max_days: int, index: int = 1) -> dict:
    return {
        "attr": f"actions__{index}__config",
        "code": "invalid_input",
        "detail": (
            f"{field} can be at most {max_days}d, 24h, 60m or 60s, and a longer value only waits that long. "
            "Use a larger unit, for example '1.5d' instead of '36h'."
        ),
        "type": "validation_error",
    }


class TestHogFlowStoredDurations(APIBaseTest):
    def _create(self, step: dict, status: str = "active") -> str:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Test Flow", "status": status, "actions": [TRIGGER, step]},
        )
        assert response.status_code == 201, response.json()
        return response.json()["id"]

    def _seed(self, flow_id: str, config: dict) -> list[dict]:
        # Stands in for a row saved before the cap check existed, which the serializer now refuses.
        flow = HogFlow.objects.get(id=flow_id)
        actions = flow.actions
        actions[1]["config"] = config
        flow.actions = actions
        flow.save()
        return actions

    def _patch(self, flow_id: str, payload: dict):
        return self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", payload)

    def _post(self, step: dict, status: str):
        return self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Test Flow", "status": status, "actions": [TRIGGER, step]},
        )

    def test_grandfathers_a_stored_over_cap_wait_timeout(self):
        flow_id = self._create(wait("1d"))
        actions = self._seed(flow_id, wait("31d")["config"])

        kept = self._patch(flow_id, {"actions": actions})
        assert kept.status_code == 200, kept.json()
        assert kept.json()["actions"][1]["config"]["max_wait_duration"] == "31d"

        changed = self._patch(flow_id, {"actions": [TRIGGER, wait("32d")]})
        assert changed.status_code == 400, changed.json()
        assert changed.json() == cap_error("max_wait_duration", 30)

    def test_grandfathers_a_stored_over_cap_date_delay_ceiling(self):
        flow_id = self._create(delay({"delay_duration": "1d"}))
        actions = self._seed(flow_id, {**DATE_DELAY, "max_delay_duration": "400d"})

        kept = self._patch(flow_id, {"actions": actions})
        assert kept.status_code == 200, kept.json()
        assert kept.json()["actions"][1]["config"]["max_delay_duration"] == "400d"

        changed = self._patch(flow_id, {"actions": [TRIGGER, delay({**DATE_DELAY, "max_delay_duration": "450d"})]})
        assert changed.status_code == 400, changed.json()
        assert changed.json() == cap_error("max_delay_duration", 365)

    def test_does_not_grandfather_a_fixed_duration_the_stored_date_delay_ignored(self):
        flow_id = self._create(delay({"delay_duration": "1d"}))
        self._seed(flow_id, {**DATE_DELAY, "delay_duration": "400d"})

        response = self._patch(flow_id, {"actions": [TRIGGER, delay({"delay_duration": "400d"})]})

        assert response.status_code == 400, response.json()
        assert response.json() == cap_error("delay_duration", 365)

    @parameterized.expand(
        [
            ("fixed_delay", "delay_duration", delay({"delay_duration": "1d"}), {"delay_duration": "400d"}),
            (
                "date_delay_ceiling",
                "max_delay_duration",
                delay({"delay_duration": "1d"}),
                {**DATE_DELAY, "max_delay_duration": "400d"},
            ),
            ("wait_timeout", "max_wait_duration", wait("1d"), wait("31d")["config"]),
        ]
    )
    def test_enabling_a_disabled_flow_by_status_alone_keeps_stored_over_cap_durations(
        self, _name: str, field: str, step: dict, stored_config: dict
    ):
        flow_id = self._create(step, status="draft")
        self._seed(flow_id, stored_config)

        enabled = self._patch(flow_id, {"status": "active"})
        assert enabled.status_code == 200, enabled.json()
        assert enabled.json()["status"] == "active"
        assert enabled.json()["actions"][1]["config"][field] == stored_config[field]

        set_workflow_enabled(team_id=self.team.id, user_id=self.user.id, workflow_id=UUID(flow_id), enabled=False)
        status = set_workflow_enabled(
            team_id=self.team.id, user_id=self.user.id, workflow_id=UUID(flow_id), enabled=True
        )
        assert status == "active"
        assert HogFlow.objects.get(id=flow_id).actions[1]["config"][field] == stored_config[field]

    def test_does_not_grandfather_an_over_cap_value_on_another_step(self):
        flow_id = self._create(delay({"delay_duration": "1d"}))
        actions = self._seed(flow_id, {"delay_duration": "400d"})

        response = self._patch(flow_id, {"actions": [*actions, delay({"delay_duration": "400d"}, step_id="d2")]})

        assert response.status_code == 400, response.json()
        assert response.json() == cap_error("delay_duration", 365, index=2)

    def test_a_web_draft_rejects_an_over_cap_wait_timeout(self):
        response = self._post(wait("31d"), status="draft")

        assert response.status_code == 400, response.json()
        assert response.json() == cap_error("max_wait_duration", 30)

    def test_a_web_draft_saves_a_malformed_wait_timeout(self):
        response = self._post(wait("10x"), status="draft")

        assert response.status_code == 201, response.json()
        assert response.json()["actions"][1]["config"]["max_wait_duration"] == "10x"

    def test_rejects_a_negative_wait_timeout(self):
        response = self._post(wait("-5d"), status="active")

        assert response.status_code == 400, response.json()
        assert response.json() == {
            "attr": "actions__1__config",
            "code": "invalid_input",
            "detail": (
                "max_wait_duration must be a duration string such as '30s', '30m', '2h', '1.5d'. "
                "ISO-8601 formats are not supported."
            ),
            "type": "validation_error",
        }

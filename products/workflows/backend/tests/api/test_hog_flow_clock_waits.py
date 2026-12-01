from posthog.test.base import APIBaseTest

from parameterized import parameterized

from posthog.test.test_utils import create_group_type_mapping_without_created_at

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow

TRIGGER = {
    "id": "trigger_node",
    "name": "trigger",
    "type": "trigger",
    "config": {
        "type": "event",
        "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
    },
}


def wait_on(hogql: str) -> dict:
    return {
        "id": "wait_1",
        "name": "wait_1",
        "type": "wait_until_condition",
        "config": {
            "condition": {"filters": {"properties": [{"key": hogql, "type": "hogql", "value": None}]}},
            "max_wait_duration": "20d",
        },
    }


class TestUnwakeableWaitRejection(APIBaseTest):
    def _post(self, wait: dict) -> tuple[int, dict]:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Test Flow", "status": "active", "actions": [TRIGGER, wait]},
        )
        return response.status_code, response.json()

    @parameterized.expand(
        [
            ("direct", "group_0.properties.plan == 'pro'"),
            ("higher_index", "group_2.properties.seats > 5"),
            ("bracket_notation", "group_0['properties']['plan'] == 'pro'"),
            ("group_key", "group_0.key == 'acme'"),
            ("bracket_key", "group_0['key'] == 'acme'"),
            ("anded_with_a_person_property", "person.properties.plan == 'pro' and group_0.properties.seats > 5"),
            ("passed_into_a_lambda", "arrayExists(g -> g.properties.plan == 'pro', [group_0])"),
        ]
    )
    def test_rejects_a_wait_that_reads_a_group_property(self, _name: str, hogql: str):
        status, body = self._post(wait_on(hogql))

        assert status == 400, body
        assert "uses a group property" in str(body)

    @parameterized.expand(
        [
            ("dotted", "organization.properties.plan == 'pro'"),
            ("bracket_notation", "organization['properties']['plan'] == 'pro'"),
        ]
    )
    def test_rejects_a_wait_that_reads_a_group_by_its_type_name(self, _name: str, hogql: str):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        status, body = self._post(wait_on(hogql))

        assert status == 400, body
        assert "cannot read organization" in str(body)

    @parameterized.expand(
        [
            ("now_comparison", "now() >= toDateTime(person.properties.expires_at)"),
            ("unix_wrapped", "toUnixTimestamp(now()) >= toUnixTimestamp(person.properties.expires_at)"),
            ("date_diff", "dateDiff('day', toDateTime(person.properties.last_seen_at), now()) >= 14"),
            ("today", "today() >= toDate(person.properties.expires_at)"),
            ("nested_in_arithmetic", "person.properties.count > toUnixTimestamp(now()) - 86400"),
            (
                "anded_with_a_person_property",
                "person.properties.plan == 'pro' and now() >= toDateTime(person.properties.expires_at)",
            ),
        ]
    )
    def test_rejects_a_wait_that_depends_on_the_clock(self, _name: str, hogql: str):
        status, body = self._post(wait_on(hogql))

        assert status == 400, body
        assert "depends on the current time" in str(body)

    @parameterized.expand(
        [
            ("lambda_local", "arrayExists(group_0 -> group_0 == 'pro', ['pro']) and person.properties.plan == 'pro'"),
            ("bare_group_name", "person.properties.group_0 == 'pro'"),
        ]
    )
    def test_accepts_a_wait_whose_group_name_is_not_a_group_property(self, _name: str, hogql: str):
        status, body = self._post(wait_on(hogql))

        assert status == 201, body

    @parameterized.expand(
        [
            ("person_property", "person.properties.plan == 'enterprise'"),
            ("event_name", "event == 'subscription created'"),
            ("property_with_a_date_value", "toDateTime(person.properties.expires_at) > toDateTime('2026-01-01')"),
        ]
    )
    def test_accepts_a_wait_a_stream_can_wake(self, _name: str, hogql: str):
        status, body = self._post(wait_on(hogql))

        assert status == 201, body

    def test_accepts_an_events_only_wait(self):
        wait = {
            "id": "wait_1",
            "name": "wait_1",
            "type": "wait_until_condition",
            "config": {
                "events": [
                    {"filters": {"events": [{"id": "purchase", "name": "purchase", "type": "events", "order": 0}]}}
                ],
                "max_wait_duration": "1h",
            },
        }

        status, body = self._post(wait)

        assert status == 201, body

    def test_a_draft_from_the_builder_can_still_be_saved(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "Test Flow",
                "status": "draft",
                "actions": [TRIGGER, wait_on("now() >= toDateTime(person.properties.expires_at)")],
            },
        )

        assert response.status_code == 201, response.json()


class TestGrandfatheredClockWaits(APIBaseTest):
    """A clock condition that predates the gate must not make its workflow un-editable."""

    def _legacy_flow(self, status: str = "active") -> HogFlow:
        return HogFlow.objects.create(
            team=self.team,
            name="legacy",
            status=status,
            trigger={
                "type": "event",
                "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
            },
            actions=[TRIGGER, wait_on("now() >= toDateTime(person.properties.expires_at)")],
            edges=[{"from": "trigger_node", "to": "wait_1", "type": "continue"}],
        )

    def test_an_unrelated_edit_still_saves(self):
        flow = self._legacy_flow()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow.id}",
            {"description": "unrelated edit", "actions": flow.actions},
        )

        assert response.status_code == 200, response.json()

    def test_enabling_a_draft_still_checks_its_stored_condition(self):
        flow = self._legacy_flow(status="draft")

        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow.id}", {"status": "active"})

        assert response.status_code == 400, response.json()
        assert "depends on the current time" in str(response.json())

    def test_editing_the_clock_condition_itself_is_still_refused(self):
        flow = self._legacy_flow()
        edited = [TRIGGER, wait_on("now() >= toDateTime(person.properties.something_else)")]

        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow.id}", {"actions": edited})

        assert response.status_code == 400, response.json()
        assert "depends on the current time" in str(response.json())

    def test_adding_a_second_clock_wait_is_still_refused(self):
        flow = self._legacy_flow()
        added = dict(wait_on("now() >= toDateTime(person.properties.other_at)"), id="wait_2", name="wait_2")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow.id}", {"actions": [*flow.actions, added]}
        )

        assert response.status_code == 400, response.json()

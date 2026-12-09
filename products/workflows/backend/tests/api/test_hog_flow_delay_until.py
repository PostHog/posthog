from posthog.test.base import APIBaseTest

from parameterized import parameterized

TRIGGER = {
    "id": "trigger_node",
    "name": "trigger",
    "type": "trigger",
    "config": {
        "type": "event",
        "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
    },
}

EXIT = {"id": "exit_node", "name": "exit", "type": "exit", "config": {}}

OFFSET_ERROR = (
    "delay_until.offset must be a duration string, optionally signed "
    "(e.g. '-1d' for a day before the date, '2h' for two hours after)."
)


def duration_error(field: str) -> str:
    return f"{field} must be a duration string such as '30s', '30m', '2h', '1.5d'. ISO-8601 formats are not supported."


def config_error(detail: str) -> dict:
    return {"attr": "actions__1__config", "code": "invalid_input", "detail": detail, "type": "validation_error"}


def bytecode(prop: str) -> list:
    return ["_H", 1, 32, prop, 32, "properties", 32, "person", 1, 3]


def delay(config: dict) -> dict:
    return {"id": "delay_1", "name": "Delay", "type": "delay", "config": config}


class TestDelayUntil(APIBaseTest):
    def _post(self, delay_config: dict, status: str = "active") -> tuple[int, dict]:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "Test Flow",
                "status": status,
                "actions": [TRIGGER, delay(delay_config), EXIT],
                "edges": [
                    {"from": "trigger_node", "to": "delay_1", "type": "continue"},
                    {"from": "delay_1", "to": "exit_node", "type": "continue"},
                ],
            },
        )
        return response.status_code, response.json()

    def test_compiles_the_expression_and_stores_only_server_bytecode(self):
        # The executor runs whatever bytecode it finds on the action, so a client-supplied value must never
        # survive. Compiling at save time also surfaces a broken expression before any run reaches it.
        status, body = self._post(
            {
                "delay_until": {
                    "expression": "person.properties.trial_expiration_at",
                    "offset": "-1d",
                    "bytecode": ["_H", 1, 32, "malicious"],
                }
            }
        )

        assert status == 201, body
        stored = next(a for a in body["actions"] if a["id"] == "delay_1")["config"]["delay_until"]
        assert stored == {
            "expression": "person.properties.trial_expiration_at",
            "offset": "-1d",
            "bytecode": bytecode("trial_expiration_at"),
        }

    def test_accepts_a_fixed_duration_as_before(self):
        status, body = self._post({"delay_duration": "2h"})

        assert status == 201, body

    def test_accepts_a_date_delay_beside_an_empty_fixed_duration(self):
        status, body = self._post({"delay_duration": "", "delay_until": {"expression": "person.properties.x"}})

        assert status == 201, body

    def test_accepts_a_ceiling_at_the_cap(self):
        status, body = self._post({"delay_until": {"expression": "person.properties.x"}, "max_delay_duration": "365d"})

        assert status == 201, body

    @parameterized.expand(
        [
            (
                "both_modes",
                {"delay_duration": "2h", "delay_until": {"expression": "person.properties.x"}},
                "A delay takes either delay_duration or delay_until, not both.",
            ),
            ("neither_mode", {}, duration_error("delay_duration")),
            (
                "expression_missing",
                {"delay_until": {"offset": "-1d"}},
                "delay_until.expression is required and must be SQL.",
            ),
            (
                "expression_blank",
                {"delay_until": {"expression": "   "}},
                "delay_until.expression is required and must be SQL.",
            ),
            (
                "delay_until_not_an_object",
                {"delay_until": "person.properties.x"},
                "delay_until must be an object with an 'expression'.",
            ),
            (
                "offset_unsigned_garbage",
                {"delay_until": {"expression": "person.properties.x", "offset": "soon"}},
                OFFSET_ERROR,
            ),
            (
                "offset_missing_unit",
                {"delay_until": {"expression": "person.properties.x", "offset": "-1"}},
                OFFSET_ERROR,
            ),
            (
                "max_delay_duration_invalid",
                {"delay_until": {"expression": "person.properties.x"}, "max_delay_duration": "forever"},
                duration_error("max_delay_duration"),
            ),
            (
                "max_delay_duration_empty",
                {"delay_until": {"expression": "person.properties.x"}, "max_delay_duration": ""},
                duration_error("max_delay_duration"),
            ),
            # An unknown zone reaches the executor and silently reads dates in UTC, which is the wrong
            # local day for most of the world - the mistake the setting exists to prevent.
            (
                "timezone_unknown",
                {"delay_until": {"expression": "person.properties.x", "timezone": "Mars/Olympus"}},
                "delay_until.timezone must be an IANA timezone name, e.g. 'Europe/Berlin'.",
            ),
            (
                "timezone_not_a_string",
                {"delay_until": {"expression": "person.properties.x", "timezone": 5}},
                "delay_until.timezone must be an IANA timezone name, e.g. 'Europe/Berlin'.",
            ),
            (
                "timezone_path",
                {"delay_until": {"expression": "person.properties.x", "timezone": "../UTC"}},
                "delay_until.timezone must be an IANA timezone name, e.g. 'Europe/Berlin'.",
            ),
            # The executor only checks truthiness, so a string would switch the person's timezone on.
            (
                "use_person_timezone_not_a_bool",
                {"delay_until": {"expression": "person.properties.x", "use_person_timezone": "yes"}},
                "delay_until.use_person_timezone must be true or false.",
            ),
            (
                "fallback_timezone_unknown",
                {
                    "delay_until": {
                        "expression": "person.properties.x",
                        "use_person_timezone": True,
                        "fallback_timezone": "Europe/Atlantis",
                    }
                },
                "delay_until.fallback_timezone must be an IANA timezone name, e.g. 'Europe/Berlin'.",
            ),
        ]
    )
    def test_rejects_an_unusable_delay(self, _name: str, config: dict, detail: str):
        status, body = self._post(config)

        assert status == 400, body
        assert body == config_error(detail)

    def test_rejects_an_expression_that_is_not_sql(self):
        status, body = self._post({"delay_until": {"expression": "this is not sql ("}})

        assert status == 400, body
        assert body == config_error(body["detail"])
        assert body["detail"].startswith("delay_until.expression could not be read as SQL: ")

    @parameterized.expand(
        [
            ("day_before", "-1d"),
            ("hours_after", "2h"),
            ("fractional", "1.5h"),
            ("seconds", "30s"),
        ]
    )
    def test_accepts_offset_shape(self, _name: str, offset: str):
        status, body = self._post({"delay_until": {"expression": "person.properties.expires_at", "offset": offset}})

        assert status == 201, body

    def test_keeps_the_timezone_settings_it_was_given(self):
        status, body = self._post(
            {
                "delay_until": {
                    "expression": "person.properties.expires_at",
                    "timezone": "Europe/Berlin",
                    "use_person_timezone": True,
                    "fallback_timezone": "America/New_York",
                }
            }
        )

        assert status == 201, body
        stored = next(a for a in body["actions"] if a["id"] == "delay_1")["config"]["delay_until"]
        assert stored["timezone"] == "Europe/Berlin"
        assert stored["use_person_timezone"] is True
        assert stored["fallback_timezone"] == "America/New_York"

    def test_a_draft_saves_the_date_mode_before_a_date_is_picked(self):
        # The builder writes the mode as soon as it is chosen, so the editor autosaves this exact state
        # every time someone starts a date delay. Client bytecode is still dropped on this path.
        status, body = self._post(
            {"delay_until": {"expression": "", "bytecode": ["_H", 1, 32, "malicious"]}}, status="draft"
        )

        assert status == 201, body
        stored = next(a for a in body["actions"] if a["id"] == "delay_1")["config"]["delay_until"]
        assert stored == {"expression": ""}

    def test_a_draft_can_be_saved_without_a_usable_delay(self):
        # Drafts from the builder stay lenient so a half-built graph saves; the checks apply on activation.
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Test Flow", "status": "draft", "actions": [TRIGGER, delay({}), EXIT]},
        )

        assert response.status_code == 201, response.json()

    @parameterized.expand(
        [
            (
                "both_modes",
                {"delay_duration": "2h", "delay_until": {"expression": "person.properties.x"}},
                "A delay takes either delay_duration or delay_until, not both.",
            ),
            (
                "delay_until_not_an_object",
                {"delay_until": "person.properties.x"},
                "delay_until must be an object with an 'expression'.",
            ),
        ]
    )
    def test_a_web_draft_refuses_a_delay_that_is_unusable_in_any_mode(self, _name: str, config: dict, detail: str):
        status, body = self._post(config, status="draft")

        assert status == 400, body
        assert body == config_error(detail)

    @parameterized.expand(
        [
            ("offset", {"delay_until": {"expression": "person.properties.x", "offset": "soon"}}),
            # Malformed, not over the cap, so only the format check would refuse it.
            ("ceiling", {"delay_until": {"expression": "person.properties.x"}, "max_delay_duration": "forever"}),
            (
                "use_person_timezone",
                {"delay_until": {"expression": "person.properties.x", "use_person_timezone": "yes"}},
            ),
            ("timezone", {"delay_until": {"expression": "person.properties.x", "timezone": "Mars/Olympus"}}),
            (
                "fallback_timezone",
                {"delay_until": {"expression": "person.properties.x", "fallback_timezone": "Europe/Atlantis"}},
            ),
        ]
    )
    def test_a_web_draft_keeps_date_settings_it_cannot_check_yet(self, _name: str, config: dict):
        status, body = self._post(config, status="draft")

        assert status == 201, body
        stored = next(a for a in body["actions"] if a["id"] == "delay_1")["config"]
        assert stored == {**config, "delay_until": {**config["delay_until"], "bytecode": bytecode("x")}}

    def test_a_web_draft_compiles_a_readable_expression(self):
        status, body = self._post(
            {
                "delay_until": {
                    "expression": "person.properties.trial_expiration_at",
                    "bytecode": ["_H", 1, 32, "malicious"],
                    "bytecode_error": "stale",
                }
            },
            status="draft",
        )

        assert status == 201, body
        stored = next(a for a in body["actions"] if a["id"] == "delay_1")["config"]["delay_until"]
        assert stored == {
            "expression": "person.properties.trial_expiration_at",
            "bytecode": bytecode("trial_expiration_at"),
        }

    def test_a_web_draft_saves_an_unreadable_expression_without_bytecode(self):
        status, body = self._post(
            {"delay_until": {"expression": "this is not sql (", "bytecode": ["_H", 1, 32, "malicious"]}}, status="draft"
        )

        assert status == 201, body
        stored = next(a for a in body["actions"] if a["id"] == "delay_1")["config"]["delay_until"]
        assert stored == {"expression": "this is not sql ("}

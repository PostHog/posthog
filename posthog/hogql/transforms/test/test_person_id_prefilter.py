import re
from datetime import datetime

from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    create_person_id_override_by_distinct_id,
    flush_persons_and_events,
)

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers, PersonsOnEventsMode

from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.transforms.person_id_prefilter import MAX_PREFILTER_PERSON_IDS

ALL_EVENTS = {"alice", "alice_phone", "bob", "carol", "dave"}

PERSON_PREWHERE = re.compile(
    r"PREWHERE or\(.*?\be\.person_id, .*?globalIn\(e\.distinct_id, \(SELECT DISTINCT .*? "
    r"FROM person_distinct_id_overrides WHERE .*?person_distinct_id_overrides\.person_id, ",
    re.DOTALL,
)


class TestPersonIdPrefilter(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        timestamp = datetime(2024, 1, 2, 12)
        self.alice = _create_person(team_id=self.team.pk, distinct_ids=["alice", "alice_phone"])
        _create_person(team_id=self.team.pk, distinct_ids=["bob"])
        self.carol = _create_person(team_id=self.team.pk, distinct_ids=["carol"])
        _create_person(team_id=self.team.pk, distinct_ids=["dave"])
        for distinct_id in ALL_EVENTS:
            _create_event(event=distinct_id, distinct_id=distinct_id, team=self.team, timestamp=timestamp)
        flush_persons_and_events()

        create_person_id_override_by_distinct_id("bob", "alice", self.team.pk)
        create_person_id_override_by_distinct_id("alice_phone", "carol", self.team.pk)
        create_person_id_override_by_distinct_id("dave", "alice", self.team.pk, version=0)
        create_person_id_override_by_distinct_id("dave", "carol", self.team.pk, version=1)

    @parameterized.expand(
        [
            # alice is stored on her event, bob moves to alice, and alice_phone and dave move away from her.
            (
                "equals",
                "event, toUUID({carol}) AS event_person_id",
                "e.person_id = {alice} AND event != 'carol'",
                {"alice", "bob"},
                True,
            ),
            ("in", "event", "person_id IN ({alice}, {carol})", {"alice", "bob", "alice_phone", "carol", "dave"}, True),
            ("not_equals", "event", "person_id != {alice}", {"alice_phone", "carol", "dave"}, False),
            ("too_many_ids", "event", "person_id IN ({too_many_alices})", {"alice", "bob"}, False),
        ]
    )
    def test_prefilter_keeps_the_persons_events(
        self, _name: str, select: str, where: str, expected: set[str], prefiltered: bool
    ):
        people = {
            "alice": f"'{self.alice.uuid}'",
            "carol": f"'{self.carol.uuid}'",
            "too_many_alices": ", ".join([f"'{self.alice.uuid}'"] * (MAX_PREFILTER_PERSON_IDS + 1)),
        }
        response = execute_hogql_query(
            parse_select(f"SELECT {select.format(**people)} FROM events AS e WHERE {where.format(**people)}"),
            self.team,
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
            ),
            pretty=False,
        )

        assert sorted(row[0] for row in response.results) == sorted(expected)
        assert response.clickhouse is not None
        assert bool(PERSON_PREWHERE.search(response.clickhouse)) == prefiltered

from typing import Any
from uuid import UUID, uuid4

import pytest
from posthog.test.base import (
    BaseTest,
    NewEventsSchemaSnapshotExtension,
    QueryMatchingTest,
    _create_event,
    _create_person,
    flush_persons_and_events,
)

from django.conf import settings
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.schema import (
    AccessControlFilterWarning,
    CachedHogQLQueryResponse,
    HogQLQuery,
    HogQLQueryModifiers,
    InCohortVia,
    InlineCohortCalculation,
)

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import QueryError
from posthog.hogql.functions.cohort import find_cohort
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer.utils import to_printed_hogql
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.test.utils import pretty_print_response_in_tests

from posthog.clickhouse.client.execute import sync_execute
from posthog.constants import AvailableFeature
from posthog.hogql_queries.hogql_query_runner import HogQLQueryRunner
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import OrganizationMembership, User
from posthog.uuidt import UUIDT

from products.access_control.backend.facade.testing import create_access_control, delete_access_control
from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import insert_static_cohort, recalculate_cohortpeople
from products.data_tools.backend.facade.models import DataWarehouseExpression

elements_chain_match = lambda x: parse_expr("match(elements_chain, {regex})", {"regex": ast.Constant(value=str(x))})
not_call = lambda x: ast.Call(name="not", args=[x])


class EventsSchemaSnapshotMixin:
    snapshot: Any
    team: Any

    def _events_schema_snapshot(self, printed: str):
        self.snapshot.session.pytest_session.config.option.warn_unused_snapshots = True
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA and "events_json" in printed:
            snapshot_index = getattr(self, "_new_events_schema_snapshot_index", 0)
            self._new_events_schema_snapshot_index = snapshot_index + 1
            snapshot_name = "new_events_schema" if snapshot_index == 0 else f"new_events_schema.{snapshot_index}"
            return self.snapshot(name=snapshot_name, extension_class=NewEventsSchemaSnapshotExtension)
        return self.snapshot

    def _assert_response_matches_snapshot(self, response) -> None:
        printed = pretty_print_response_in_tests(response, self.team.pk)
        assert printed == self._events_schema_snapshot(printed)


class TestInCohort(EventsSchemaSnapshotMixin, BaseTest):
    maxDiff = None

    def _create_random_events(self) -> str:
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        _create_person(
            properties={"$os": "Chrome", "random_uuid": random_uuid},
            team=self.team,
            distinct_ids=["bla"],
            is_identified=True,
        )
        _create_event(distinct_id="bla", event=random_uuid, team=self.team)
        return random_uuid

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_dynamic(self):
        random_uuid = self._create_random_events()
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        recalculate_cohortpeople(cohort, pending_version=0, initiating_user_id=None)
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk} AND event='{random_uuid}'",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)
        self.assertEqual(len(response.results or []), 1)
        self.assertEqual((response.results or [])[0][0], random_uuid)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_same_cohort_referenced_twice(self):
        # Two references to the same cohort in one scope must compile to a single LEFT JOIN,
        # not collide on the in_cohort__<id> alias. The snapshot locks in that single join.
        random_uuid = self._create_random_events()
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        recalculate_cohortpeople(cohort, pending_version=0, initiating_user_id=None)
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk} AND event = '{random_uuid}' AND person_id IN COHORT {cohort.pk}",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)
        self.assertEqual(len(response.results or []), 1)
        self.assertEqual((response.results or [])[0][0], random_uuid)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_static(self):
        cohort = Cohort.objects.create(
            team=self.team,
            is_static=True,
        )
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk}",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_strings(self):
        Cohort.objects.create(
            team=self.team,
            name="my cohort",
            is_static=True,
        )
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT 'my cohort'",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_deleted(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="my cohort",
            is_static=True,
        )
        cohort.deleted = True
        cohort.save()

        Cohort.objects.create(
            team=self.team,
            name="my cohort",
            is_static=True,
        )

        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT 'my cohort'",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=True)
    def test_in_cohort_error(self):
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(
                f"SELECT event FROM events WHERE person_id IN COHORT true",
                self.team,
                modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.SUBQUERY),
                pretty=False,
            )
        self.assertEqual(str(e.exception), "cohort() takes exactly one string or integer argument")

        with self.assertRaises(QueryError) as e:
            execute_hogql_query(
                f"SELECT event FROM events WHERE person_id IN COHORT 'blabla'",
                self.team,
                modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.SUBQUERY),
                pretty=False,
            )
        self.assertEqual(str(e.exception), "Could not find a cohort with the name 'blabla'")

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_conjoined_string(self):
        Cohort.objects.create(
            team=self.team,
            name="my cohort",
            is_static=True,
        )
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT 'my cohort'",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN_CONJOINED),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_conjoined_int(self):
        cohort = Cohort.objects.create(
            team=self.team,
            is_static=True,
        )
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk}",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN_CONJOINED),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_in_cohort_conjoined_dynamic(self):
        random_uuid = self._create_random_events()
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        recalculate_cohortpeople(cohort, pending_version=0, initiating_user_id=None)
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk} AND event='{random_uuid}'",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN_CONJOINED),
            pretty=False,
        )
        self._assert_response_matches_snapshot(response)
        self.assertEqual(len(response.results or []), 1)
        self.assertEqual((response.results or [])[0][0], random_uuid)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=True)
    def test_in_cohort_conjoined_error(self):
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(
                f"SELECT event FROM events WHERE person_id IN COHORT true",
                self.team,
                modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN_CONJOINED),
                pretty=False,
            )
        self.assertEqual(str(e.exception), "cohort() takes exactly one string or integer argument")

        with self.assertRaises(QueryError) as e:
            execute_hogql_query(
                f"SELECT event FROM events WHERE person_id IN COHORT 'blabla'",
                self.team,
                modifiers=HogQLQueryModifiers(inCohortVia=InCohortVia.LEFTJOIN_CONJOINED),
                pretty=False,
            )
        self.assertEqual(str(e.exception), "Could not find a cohort with the name 'blabla'")

    @parameterized.expand([(InCohortVia.LEFTJOIN,), (InCohortVia.LEFTJOIN_CONJOINED,)])
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_static_cohort_duplicate_membership_rows_do_not_fan_out(self, in_cohort_via: InCohortVia):
        # person_static_cohort keeps a per-row UUID in its sort key, so ReplacingMergeTree never
        # collapses repeated inserts of the same member. Without dedup in the join, each duplicate
        # row multiplies the matched events.
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        person = _create_person(
            properties={"$os": "Chrome"},
            team=self.team,
            distinct_ids=["person1"],
            is_identified=True,
        )
        _create_event(distinct_id="person1", event=random_uuid, team=self.team)
        flush_persons_and_events()

        cohort = Cohort.objects.create(team=self.team, is_static=True)
        for _ in range(3):
            insert_static_cohort([person.uuid], cohort.pk, team_id=self.team.pk)

        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk} AND event = '{random_uuid}'",
            self.team,
            modifiers=HogQLQueryModifiers(inCohortVia=in_cohort_via),
            pretty=False,
        )
        assert len(response.results or []) == 1


class TestInlineCohortLeftjoin(EventsSchemaSnapshotMixin, QueryMatchingTest, BaseTest):
    maxDiff = None

    def _setup_cohort_with_new_person_after_calculation(self):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        distinct_id1 = f"p1_{random_uuid}"
        distinct_id2 = f"p2_{random_uuid}"
        _create_person(
            properties={"test_prop": random_uuid},
            team=self.team,
            distinct_ids=[distinct_id1],
            is_identified=True,
        )
        _create_event(distinct_id=distinct_id1, event=random_uuid, team=self.team)

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "test_prop", "value": random_uuid, "type": "person"}]}],
        )
        recalculate_cohortpeople(cohort, pending_version=0, initiating_user_id=None)

        _create_person(
            properties={"test_prop": random_uuid},
            team=self.team,
            distinct_ids=[distinct_id2],
            is_identified=True,
        )
        _create_event(distinct_id=distinct_id2, event=random_uuid, team=self.team)
        sync_execute("OPTIMIZE TABLE person FINAL")

        return cohort, random_uuid

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_inline_leftjoin_off_vs_always(self):
        cohort, random_uuid = self._setup_cohort_with_new_person_after_calculation()
        query = f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk} AND event = '{random_uuid}'"

        off_response = execute_hogql_query(
            query,
            self.team,
            modifiers=HogQLQueryModifiers(
                inCohortVia=InCohortVia.LEFTJOIN, inlineCohortCalculation=InlineCohortCalculation.OFF
            ),
            pretty=False,
        )
        assert len(off_response.results or []) == 1
        self._assert_response_matches_snapshot(off_response)

        always_response = execute_hogql_query(
            query,
            self.team,
            modifiers=HogQLQueryModifiers(
                inCohortVia=InCohortVia.LEFTJOIN, inlineCohortCalculation=InlineCohortCalculation.ALWAYS
            ),
            pretty=False,
        )
        assert len(always_response.results or []) == 2
        self._assert_response_matches_snapshot(always_response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_inline_conjoined_off_vs_always(self):
        cohort, random_uuid = self._setup_cohort_with_new_person_after_calculation()
        cohort2 = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "test_prop", "value": random_uuid, "type": "person"}]}],
        )
        recalculate_cohortpeople(cohort2, pending_version=0, initiating_user_id=None)
        query = f"SELECT event FROM events WHERE (person_id IN COHORT {cohort.pk} OR person_id IN COHORT {cohort2.pk}) AND event = '{random_uuid}'"

        off_response = execute_hogql_query(
            query,
            self.team,
            modifiers=HogQLQueryModifiers(
                inCohortVia=InCohortVia.LEFTJOIN_CONJOINED, inlineCohortCalculation=InlineCohortCalculation.OFF
            ),
            pretty=False,
        )
        # person1 matches both cohorts (2 rows) + person2 matches only cohort2 (1 row) = 3
        assert len(off_response.results or []) == 3
        self._assert_response_matches_snapshot(off_response)

        always_response = execute_hogql_query(
            query,
            self.team,
            modifiers=HogQLQueryModifiers(
                inCohortVia=InCohortVia.LEFTJOIN_CONJOINED, inlineCohortCalculation=InlineCohortCalculation.ALWAYS
            ),
            pretty=False,
        )
        # both persons match both cohorts inline: 2 persons × 2 cohorts = 4
        assert len(always_response.results or []) == 4
        self._assert_response_matches_snapshot(always_response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_inline_conjoined_mixed_static_and_dynamic(self):
        cohort, random_uuid = self._setup_cohort_with_new_person_after_calculation()
        static_cohort = Cohort.objects.create(team=self.team, is_static=True)
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE (person_id IN COHORT {cohort.pk} OR person_id IN COHORT {static_cohort.pk}) AND event = '{random_uuid}'",
            self.team,
            modifiers=HogQLQueryModifiers(
                inCohortVia=InCohortVia.LEFTJOIN_CONJOINED, inlineCohortCalculation=InlineCohortCalculation.ALWAYS
            ),
            pretty=False,
        )
        assert len(response.results or []) == 2
        self._assert_response_matches_snapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_inline_static_always_uses_cohortpeople(self):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        person = _create_person(
            properties={"$os": "Chrome"},
            team=self.team,
            distinct_ids=["person1"],
            is_identified=True,
        )
        _create_event(distinct_id="person1", event=random_uuid, team=self.team)

        cohort = Cohort.objects.create(team=self.team, is_static=True)
        flush_persons_and_events()
        insert_static_cohort([person.uuid], cohort.pk, team_id=self.team.pk)
        response = execute_hogql_query(
            f"SELECT event FROM events WHERE person_id IN COHORT {cohort.pk} AND event = '{random_uuid}'",
            self.team,
            modifiers=HogQLQueryModifiers(
                inCohortVia=InCohortVia.LEFTJOIN, inlineCohortCalculation=InlineCohortCalculation.ALWAYS
            ),
            pretty=False,
        )
        assert len(response.results or []) == 1
        self._assert_response_matches_snapshot(response)


class TestInCohortAccessControl(BaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        # ClickHouse keeps rows between tests, so each test reads only the persons that carry its own tag.
        # Each person also gets a random id. The default ids repeat in every test, and the persons table then
        # keeps one row for both tests, which can carry the other test's tag.
        self.tag = str(uuid4())
        hidden_person = _create_person(
            uuid=str(uuid4()),
            properties={"name": "hidden", "tag": self.tag},
            team=self.team,
            distinct_ids=[f"hidden-{self.tag}"],
        )
        visible_person = _create_person(
            uuid=str(uuid4()),
            properties={"name": "visible", "tag": self.tag},
            team=self.team,
            distinct_ids=[f"visible-{self.tag}"],
        )
        flush_persons_and_events()

        self.static_hidden = Cohort.objects.create(team=self.team, name="Static hidden", is_static=True)
        self.static_visible = Cohort.objects.create(team=self.team, name="Static visible", is_static=True)
        insert_static_cohort([hidden_person.uuid], self.static_hidden.pk, team_id=self.team.pk)
        insert_static_cohort([visible_person.uuid], self.static_visible.pk, team_id=self.team.pk)

        self.dynamic_hidden = self._dynamic_cohort("Dynamic hidden", "hidden")
        self.dynamic_visible = self._dynamic_cohort("Dynamic visible", "visible")

        self.hidden_rules = [self._hide(cohort) for cohort in (self.static_hidden, self.dynamic_hidden)]

    def _hide(self, cohort: Cohort | None) -> UUID:
        return create_access_control(
            team_id=self.team.pk,
            resource="cohort",
            resource_id=None if cohort is None else str(cohort.pk),
            access_level="none",
        )

    def _dynamic_cohort(self, name: str, person_name: str) -> Cohort:
        cohort = Cohort.objects.create(
            team=self.team,
            name=name,
            groups=[{"properties": [{"key": "name", "value": person_name, "type": "person"}]}],
            version=0,
        )
        recalculate_cohortpeople(cohort, pending_version=0, initiating_user_id=None)
        cohort.refresh_from_db()
        return cohort

    def _names(self, condition: str, *, user: Any, modifiers: HogQLQueryModifiers | None = None) -> list[str]:
        query = f"SELECT properties.name FROM persons WHERE properties.tag = '{self.tag}' AND ({condition})"
        response = execute_hogql_query(query, self.team, user=user, modifiers=modifiers, pretty=False)
        return sorted(row[0] for row in response.results or [])

    @parameterized.expand(
        [
            ("static_leftjoin", "static", InCohortVia.LEFTJOIN, InlineCohortCalculation.OFF),
            ("static_subquery", "static", InCohortVia.SUBQUERY, InlineCohortCalculation.OFF),
            ("static_conjoined", "static", InCohortVia.LEFTJOIN_CONJOINED, InlineCohortCalculation.OFF),
            ("stored_dynamic_leftjoin", "dynamic", InCohortVia.LEFTJOIN, InlineCohortCalculation.OFF),
            ("inlined_dynamic_leftjoin", "dynamic", InCohortVia.LEFTJOIN, InlineCohortCalculation.ALWAYS),
            ("inlined_dynamic_subquery", "dynamic", InCohortVia.SUBQUERY, InlineCohortCalculation.ALWAYS),
            ("inlined_dynamic_conjoined", "dynamic", InCohortVia.LEFTJOIN_CONJOINED, InlineCohortCalculation.ALWAYS),
        ]
    )
    def test_hidden_cohort_has_no_members(self, _name, kind, in_cohort_via, inline):
        hidden = getattr(self, f"{kind}_hidden")
        visible = getattr(self, f"{kind}_visible")
        modifiers = HogQLQueryModifiers(inCohortVia=in_cohort_via, inlineCohortCalculation=inline)
        for reference in (str(hidden.pk), f"'{hidden.name}'"):
            query = f"id IN COHORT {reference} OR id IN COHORT {visible.pk}"
            assert self._names(query, user=self.user, modifiers=modifiers) == ["visible"]
            assert self._names(query, user=None, modifiers=modifiers) == ["hidden", "visible"]

    @parameterized.expand([("calculated", True), ("uncalculated", False)])
    def test_inlined_cohort_drops_a_hidden_nested_cohort(self, _name, nested_calculated):
        if nested_calculated:
            nested = self.dynamic_hidden
        else:
            nested = Cohort.objects.create(
                team=self.team,
                name="Uncalculated hidden",
                groups=[{"properties": [{"key": "name", "value": "hidden", "type": "person"}]}],
            )
            self._hide(nested)
        outer = Cohort.objects.create(
            team=self.team,
            name="Visible outer",
            groups=[{"properties": [{"key": "id", "value": nested.pk, "type": "cohort"}]}],
        )
        modifiers = HogQLQueryModifiers(inlineCohortCalculation=InlineCohortCalculation.ALWAYS)

        assert self._names(f"id IN COHORT {outer.pk}", user=self.user, modifiers=modifiers) == []

    def test_inlined_cohort_keeps_its_readable_branch_beside_a_hidden_static_cohort(self):
        outer = Cohort.objects.create(
            team=self.team,
            name="Visible or hidden static",
            groups=[
                {"properties": [{"key": "name", "value": "visible", "type": "person"}]},
                {"properties": [{"key": "id", "value": self.static_hidden.pk, "type": "cohort"}]},
            ],
        )
        modifiers = HogQLQueryModifiers(inlineCohortCalculation=InlineCohortCalculation.ALWAYS)

        assert self._names(f"id IN COHORT {outer.pk}", user=self.user, modifiers=modifiers) == ["visible"]

    def test_not_in_hidden_cohort_excludes_nobody(self):
        query = f"id NOT IN COHORT {self.static_hidden.pk}"
        assert self._names(query, user=self.user) == ["hidden", "visible"]

    def test_response_hogql_resolves_a_shared_name_among_the_readers_cohorts(self) -> None:
        Cohort.objects.create(team=self.team, name=self.static_visible.name, is_static=True)
        self._hide(Cohort.objects.get(team=self.team, name=self.static_visible.name, pk__gt=self.static_visible.pk))
        query = parse_select(f"SELECT 1 FROM persons WHERE id IN COHORT '{self.static_visible.name}'")

        printed = to_printed_hogql(query, self.team, user=self.user)

        assert f"equals(cohort_id, {self.static_visible.pk})" in printed

    def test_cached_rows_follow_the_readers_cohort_access(self) -> None:
        # The query names no cohort. The saved expression reads the hidden one, so only the reader's access splits the cache.
        DataWarehouseExpression.objects.unscoped().create(
            team=self.team,
            table_name="persons",
            field_name="in_group",
            expression=f"id IN COHORT {self.static_hidden.pk}",
        )
        admin = User.objects.create_and_join(
            self.organization, f"admin-{self.tag}@example.com", None, level=OrganizationMembership.Level.ADMIN
        )
        query = HogQLQuery(
            query=f"SELECT properties.name FROM persons WHERE properties.tag = '{self.tag}' AND in_group"
        )

        def names(user: User) -> list[str]:
            runner = HogQLQueryRunner(query=query, team=self.team, user=user)
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
            assert isinstance(response, CachedHogQLQueryResponse)
            return [row[0] for row in response.results]

        assert names(admin) == ["hidden"]
        assert names(self.user) == []

    def test_resource_level_deny_leaves_only_created_cohorts(self) -> None:
        for rule in self.hidden_rules:
            delete_access_control(team_id=self.team.pk, access_control_id=rule)
        self._hide(None)
        query = f"id IN COHORT {self.static_visible.pk} OR id IN COHORT {self.static_hidden.pk}"
        assert self._names(query, user=self.user) == []

        self.static_hidden.created_by = self.user
        self.static_hidden.save()
        assert self._names(query, user=self.user) == ["hidden"]

    def test_creator_reads_their_hidden_cohort(self):
        self.static_hidden.created_by = self.user
        self.static_hidden.save()
        query = f"id IN COHORT {self.static_hidden.pk}"
        assert self._names(query, user=self.user) == ["hidden"]

    @parameterized.expand(
        [
            ("static_cohort_people", "static"),
            ("cohort_people", "dynamic"),
            ("raw_cohort_people", "dynamic"),
        ]
    )
    def test_membership_tables_drop_hidden_cohorts(self, table, kind):
        hidden = getattr(self, f"{kind}_hidden")
        visible = getattr(self, f"{kind}_visible")
        response = execute_hogql_query(
            f"SELECT DISTINCT cohort_id FROM {table} WHERE cohort_id IN ({hidden.pk}, {visible.pk})",
            self.team,
            user=self.user,
            pretty=False,
        )
        assert [row[0] for row in response.results or []] == [visible.pk]
        warnings = response.warnings or []
        assert all(isinstance(warning, AccessControlFilterWarning) for warning in warnings)
        assert [warning.resources for warning in warnings if isinstance(warning, AccessControlFilterWarning)] == [
            ["cohort"]
        ]

    def test_hidden_cohort_gives_no_notice_and_loses_name_ties(self):
        same_name = Cohort.objects.create(team=self.team, name=self.static_hidden.name, is_static=True)
        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user)

        by_id = find_cohort(ast.Constant(value=self.static_hidden.pk), context)
        by_name = find_cohort(ast.Constant(value=self.static_hidden.name), context)

        assert (by_id.id, by_name.id) == (self.static_hidden.pk, same_name.pk)
        assert [notice.message for notice in context.notices] == [
            f"Searching for cohort by name. Replace with numeric ID {same_name.pk} to protect against renaming."
        ]
        assert context.access_control_restricted_resources == {"cohort"}

    def test_access_rules_load_once_per_query(self):
        def queries_for(cohorts: list[Cohort]) -> int:
            context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user)
            with CaptureQueriesContext(connection) as captured:
                for cohort in cohorts:
                    find_cohort(ast.Constant(value=cohort.pk), context)
            return len(captured.captured_queries)

        one = queries_for([self.static_hidden])
        three = queries_for([self.static_hidden, self.dynamic_hidden, self.static_visible])
        assert three == one + 2

from datetime import UTC, datetime

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_person, flush_persons_and_events

from django.test import override_settings

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.models.team.team import Team
from posthog.redis import get_client as get_redis_client

from products.cohorts.backend.models.backfill import CohortBackfillKind, CohortBackfillTrigger
from products.cohorts.backend.models.cohort import Cohort, CohortType
from products.cohorts.backend.models.dependencies import cohort_backfill_pending_key
from products.cohorts.backend.models.team_access import (
    RealtimeCohortAccessPurpose,
    RealtimeCohortLevel,
    RealtimeCohortTeamAccess,
)
from products.feature_flags.backend.person_sampling import bounded_memory_settings
from products.workflows.backend.services.batch_audience import get_batch_audience_person_ids_snapshot
from products.workflows.backend.services.blast_radius import get_audience_size

FILTERS = {"properties": [{"key": "subscribed", "type": "person", "value": ["true"], "operator": "exact"}]}
_ON = datetime(2026, 1, 1, tzinfo=UTC)
_SUBSCRIBED = {"key": "subscribed", "type": "person", "value": ["true"], "operator": "exact"}
_PAID = {"key": "plan", "type": "person", "value": ["paid"], "operator": "exact"}
_FREE = {"key": "plan", "type": "person", "value": ["free"], "operator": "exact"}
_BETA_FLAG = {"key": "beta", "type": "flag", "value": "true", "operator": "exact"}
_NOT_CALCULATED = "until it has calculated who's in it"
_NEGATED_GROUPS = [{"type": "AND", "values": [_SUBSCRIBED, {**_FREE, "negation": True}]}]


def _uuid(index: int) -> str:
    # Only the last digit differs, so string ordering and ClickHouse UUID ordering agree.
    return f"01970000-0000-0000-0000-00000000000{index}"


class TestBatchAudience(ClickhouseTestMixin, BaseTest):
    def _create_audience(self, emails: list[str | None]) -> list[str]:
        person_ids = []
        for i, email in enumerate(emails, start=1):
            properties: dict = {"subscribed": "true"}
            if email is not None:
                properties["email"] = email
            _create_person(team=self.team, distinct_ids=[f"user-{i}"], uuid=_uuid(i), properties=properties)
            person_ids.append(_uuid(i))
        flush_persons_and_events()
        return person_ids

    @parameterized.expand(
        [
            # Duplicate emails (case/whitespace variants) collapse to the smallest UUID;
            # persons without an email (missing or empty) each keep their own entry.
            ("email_dedupe", "email", 10, [1, 3, 4, 5]),
            ("no_dedupe", None, 10, [1, 2, 3, 4, 5]),
            # The cap cuts the audience in id order, so the resolver's truncation sees the same first persons.
            ("capped", None, 2, [1, 2]),
        ]
    )
    def test_snapshot_query_returns_the_whole_audience_in_id_order(self, _name, dedupe_key, limit, expected_indices):
        self._create_audience(["Dup@X.com", " dup@x.com ", "b@x.com", None, ""])

        result = get_batch_audience_person_ids_snapshot(
            self.team, FILTERS, dedupe_key=dedupe_key, limit=limit, settings=bounded_memory_settings()
        )

        assert result == [_uuid(i) for i in expected_indices]

    def test_test_account_filters_that_only_apply_to_events_are_left_out(self):
        self.team.test_account_filters = [
            {"key": "$host", "type": "event", "value": "localhost", "operator": "is_not"},
            {"key": "email", "type": "person", "value": "@internal.example.com", "operator": "not_icontains"},
        ]
        self.team.save()
        self._create_audience(["a@example.com", "b@internal.example.com", "c@example.com"])
        filters = {**FILTERS, "filter_test_accounts": True}

        snapshot = get_batch_audience_person_ids_snapshot(
            self.team, filters, dedupe_key=None, limit=10, settings=bounded_memory_settings()
        )
        preview = get_audience_size(
            team_id=self.team.pk, filters=filters, group_type_index=None, dedupe_key=None, sends_email=False
        )

        assert snapshot == [_uuid(1), _uuid(3)]
        assert preview.affected == 2
        assert preview.skipped_test_account_filters == ["$host"]

    @parameterized.expand(
        [
            (f"{name}_{dedupe_key}", sql, dedupe_key)
            for name, sql in [
                ("person_id", f"person_id != '{_uuid(2)}'"),
                ("person_field", f"person.id != '{_uuid(2)}'"),
                ("person_property", "not ifNull(person.properties.email ILIKE '%@internal.example.com', 0)"),
                # The person without an email stays, because a missing value does not match the pattern.
                ("person_property_regex", "person.properties.email !~* '@INTERNAL[.]'"),
                ("after_non_ascii_text", f"'é😀' != 'x' and person_id != '{_uuid(2)}'"),
                ("beside_a_lambda", f"arrayExists(person_id -> person_id = 1, [1]) and person_id != '{_uuid(2)}'"),
                (
                    "person_id_of_a_subquery_stays_its_own",
                    f"person_id NOT IN (SELECT person_id FROM person_distinct_ids WHERE person_id = '{_uuid(2)}')",
                ),
            ]
            for dedupe_key in (None, "email")
        ]
    )
    def test_sql_test_account_filters_on_the_person_apply(self, _name, sql, dedupe_key):
        self.team.test_account_filters = [{"key": sql, "type": "hogql"}]
        self.team.save()
        self._create_audience(["a@example.com", "b@internal.example.com", None])
        filters = {**FILTERS, "filter_test_accounts": True}

        snapshot = get_batch_audience_person_ids_snapshot(
            self.team, filters, dedupe_key=dedupe_key, limit=10, settings=bounded_memory_settings()
        )
        preview = get_audience_size(
            team_id=self.team.pk, filters=filters, group_type_index=None, dedupe_key=dedupe_key, sends_email=False
        )

        assert snapshot == [_uuid(1), _uuid(3)]
        assert preview.affected == 2

    @parameterized.expand(
        [
            ("invalid_regex", {"key": "email", "type": "person", "value": "(@internal", "operator": "not_regex"}),
            ("missing_cohort", {"key": "id", "type": "cohort", "value": 999999999, "operator": "not_in"}),
            ("event_column_in_sql", {"key": "distinct_id != 'user-1'", "type": "hogql"}),
            ("invalid_sql", {"key": "email = (", "type": "hogql"}),
        ]
    )
    def test_a_person_test_account_filter_that_cannot_be_evaluated_fails_the_run(self, _name, test_filter):
        self.team.test_account_filters = [test_filter]
        self.team.save()
        self._create_audience(["a@example.com"])

        with self.assertRaises(ValidationError):
            get_batch_audience_person_ids_snapshot(
                self.team,
                {**FILTERS, "filter_test_accounts": True},
                dedupe_key=None,
                limit=10,
                settings=bounded_memory_settings(),
            )
        with self.assertRaises(ValidationError):
            get_audience_size(
                team_id=self.team.pk,
                filters={**FILTERS, "filter_test_accounts": True},
                group_type_index=None,
                dedupe_key=None,
                sends_email=False,
            )

    @parameterized.expand(
        [
            ("plain_conditions", [{"type": "AND", "values": [_SUBSCRIBED, _PAID]}]),
            ("negated_condition", _NEGATED_GROUPS),
            ("empty_group", [{"type": "AND", "values": [_PAID]}, {"type": "AND", "values": []}]),
            ("empty_value_list", [{"type": "AND", "values": [{**_PAID, "value": []}]}]),
            (
                "is_set_with_empty_value_list",
                [{"type": "AND", "values": [{"key": "plan", "type": "person", "value": [], "operator": "is_set"}]}],
            ),
            ("filters_out_test_accounts", [{"type": "AND", "values": [_SUBSCRIBED]}], {"filter_test_accounts": True}),
            ("declared_as_precalculated", _NEGATED_GROUPS, {"reference_type": "precalculated-cohort"}),
            ("declared_as_static", _NEGATED_GROUPS, {"reference_type": "static-cohort"}),
            ("read_by_a_calculated_cohort", _NEGATED_GROUPS, {"nested": True}),
            (
                "read_by_a_calculated_cohort_as_precalculated",
                _NEGATED_GROUPS,
                {"nested": True, "nested_reference_type": "precalculated-cohort"},
            ),
            ("deleted", _NEGATED_GROUPS, {"deleted": True}),
            ("deleted_and_read_by_a_calculated_cohort", _NEGATED_GROUPS, {"deleted": True, "nested": True}),
            (
                "in_another_environment_read_by_a_calculated_cohort",
                _NEGATED_GROUPS,
                {"other_environment": True, "nested": True},
            ),
            (
                "flag_condition_beside_a_negated_one",
                [{"type": "AND", "values": [{**_FREE, "negation": True}, _BETA_FLAG]}],
                {"snapshot_rejection": "Feature flags can't be used"},
            ),
        ]
    )
    def test_a_dynamic_cohort_is_refused_until_it_has_calculated(self, _name, cohort_groups, options=None):
        options = options or {}
        cohort = Cohort.objects.create(
            team=(
                Team.objects.create(organization=self.organization, project=self.project)
                if options.get("other_environment")
                else self.team
            ),
            name="Plans",
            filters={
                "properties": {"type": "OR", "values": cohort_groups},
                **({"filterTestAccounts": True} if options.get("filter_test_accounts") else {}),
            },
        )
        if options.get("deleted"):
            cohort.deleted = True
            cohort.save()
        if options.get("nested"):
            cohort = Cohort.objects.create(
                team=self.team,
                name="Reads plans",
                last_calculation=_ON,
                filters={
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "id",
                                        "type": options.get("nested_reference_type", "cohort"),
                                        "value": cohort.pk,
                                    }
                                ],
                            }
                        ],
                    }
                },
            )
        reference_type = options.get("reference_type", "cohort")
        filters = {"properties": [{"key": "id", "type": reference_type, "value": cohort.pk, "operator": "in"}]}

        def preview(dedupe_key: str | None) -> int:
            return get_audience_size(
                team_id=self.team.pk, filters=filters, group_type_index=None, dedupe_key=dedupe_key, sends_email=False
            ).affected

        refusal = f"Can't send to cohort {cohort.pk} {_NOT_CALCULATED}"
        with self.assertRaisesMessage(ValidationError, options.get("snapshot_rejection", refusal)):
            get_batch_audience_person_ids_snapshot(
                self.team, filters, dedupe_key=None, limit=10, settings=bounded_memory_settings()
            )
        with self.assertRaisesMessage(ValidationError, refusal):
            preview(None)
        with self.assertRaisesMessage(ValidationError, refusal):
            preview("email")

    def test_a_cached_count_does_not_approve_a_cohort_that_now_reads_an_uncalculated_one(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Subscribed",
            last_calculation=_ON,
            filters={"properties": {"type": "OR", "values": [{"type": "AND", "values": [_SUBSCRIBED]}]}},
        )
        filters = {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk, "operator": "in"}]}

        def preview() -> int:
            return get_audience_size(
                team_id=self.team.pk,
                filters=filters,
                group_type_index=None,
                dedupe_key=None,
                sends_email=False,
                use_cached_counts=True,
            ).affected

        preview()
        new_cohort = Cohort.objects.create(
            team=self.team, name="Plans", filters={"properties": {"type": "OR", "values": _NEGATED_GROUPS}}
        )
        cohort.filters = {
            "properties": {
                "type": "OR",
                "values": [{"type": "AND", "values": [{"key": "id", "type": "cohort", "value": new_cohort.pk}]}],
            }
        }
        cohort.save()

        with self.assertRaisesMessage(ValidationError, _NOT_CALCULATED):
            preview()

    def test_a_static_cohort_sends_to_its_members_whatever_its_source_criteria_read(self):
        self._create_audience(["a@example.com", "b@example.com"])
        uncalculated = Cohort.objects.create(
            team=self.team, name="Plans", filters={"properties": {"type": "OR", "values": _NEGATED_GROUPS}}
        )
        static = Cohort.objects.create(
            team=self.team,
            name="Imported",
            is_static=True,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "AND", "values": [{"key": "id", "type": "cohort", "value": uncalculated.pk}]}],
                }
            },
        )
        static.insert_users_by_list(["user-2"], team_id=self.team.id)
        filters = {"properties": [{"key": "id", "type": "cohort", "value": static.pk, "operator": "in"}]}

        snapshot = get_batch_audience_person_ids_snapshot(
            self.team, filters, dedupe_key=None, limit=10, settings=bounded_memory_settings()
        )

        assert snapshot == [_uuid(2)]

    def test_a_cohort_id_that_is_not_a_number_is_refused_as_invalid(self):
        filters = {"properties": [{"key": "id", "type": "precalculated-cohort", "value": "abc", "operator": "in"}]}

        with self.assertRaises(ValidationError):
            get_audience_size(
                team_id=self.team.pk, filters=filters, group_type_index=None, dedupe_key=None, sends_email=False
            )

    @parameterized.expand(
        [
            ("plain_conditions", [_SUBSCRIBED, _PAID]),
            ("negated_condition", [_SUBSCRIBED, {**_FREE, "negation": True}]),
        ]
    )
    @override_settings(USE_PRECALCULATED_CH_COHORT_PEOPLE=True)
    def test_a_calculated_cohort_reaches_only_its_members(self, _name, conditions):
        for index, plan in [(1, "free"), (2, "paid")]:
            _create_person(
                team=self.team,
                distinct_ids=[f"user-{index}"],
                uuid=_uuid(index),
                properties={"subscribed": "true", "plan": plan},
            )
        flush_persons_and_events()
        cohort = Cohort.objects.create(
            team=self.team,
            name="Subscribed, paid",
            filters={"properties": {"type": "OR", "values": [{"type": "AND", "values": conditions}]}},
        )
        cohort.calculate_people_ch(pending_version=0)
        filters = {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk, "operator": "in"}]}

        snapshot = get_batch_audience_person_ids_snapshot(
            self.team, filters, dedupe_key=None, limit=10, settings=bounded_memory_settings()
        )
        preview = get_audience_size(
            team_id=self.team.pk, filters=filters, group_type_index=None, dedupe_key=None, sends_email=False
        )

        assert snapshot == [_uuid(2)]
        assert preview.affected == 1

    @parameterized.expand(
        [
            ("build_queued", "behavioral", "all", True, "building"),
            ("nothing_building", "behavioral", "all", False, "needs_attention"),
            # The pipeline doesn't run for the team, so the cohort never finishes calculating.
            ("team_off_realtime_allowlist", "behavioral", "none", True, "needs_attention"),
            # A load-test team runs the pipeline, but its users must not see the audience start building.
            (
                "team_granted_processing_only",
                "behavioral",
                "none",
                True,
                "needs_attention",
                RealtimeCohortLevel.PROCESSING,
            ),
            # The cohorts product reports this one as person_properties, which the response doesn't declare.
            ("person_property_cohort_on_a_behavioral_cohort", "person_on_behavioral", "all", False, "building"),
            # A stale debounce key must not make a cohort nobody turned on read as building.
            ("realtime_off", "behavioral", "all", True, "needs_attention", None, None),
        ]
    )
    def test_realtime_cohort_audience_size_estimates_from_the_cohort_count(
        self, _name, shape, allowlist, build_queued, expected_state, access_level=None, realtime_enabled_at=_ON
    ):
        # The send reads realtime membership from a Postgres database Django can't reach, so the
        # preview estimates from the cohort's periodic count and reports no email dedupe.
        self._create_audience(["a@x.com", "a@x.com", "b@x.com"])
        behavioral_leaf = {
            "key": "$pageview",
            "event_type": "events",
            "time_value": 30,
            "time_interval": "day",
            "value": "performed_event",
            "type": "behavioral",
        }
        leaves: list[dict] = [behavioral_leaf]
        if shape == "person_on_behavioral":
            inner = Cohort.objects.create(
                team=self.team,
                name="inner",
                cohort_type=CohortType.REALTIME,
                realtime_enabled_at=_ON,
                filters={"properties": {"type": "AND", "values": [behavioral_leaf]}},
            )
            leaves = [
                {"key": "email", "type": "person", "value": "x.com", "operator": "icontains"},
                {"key": "id", "type": "cohort", "value": inner.pk},
            ]
        cohort = Cohort.objects.create(
            team=self.team,
            name="c",
            cohort_type=CohortType.REALTIME,
            realtime_enabled_at=realtime_enabled_at,
            count=2,
            filters={"properties": {"type": "AND", "values": leaves}},
        )
        if access_level is not None:
            RealtimeCohortTeamAccess.objects.create(
                team=self.team, level=access_level, purpose=RealtimeCohortAccessPurpose.LOAD_TEST
            )
        if build_queued:
            get_redis_client().set(
                cohort_backfill_pending_key(cohort.pk, CohortBackfillKind.BEHAVIORAL),
                CohortBackfillTrigger.COHORT_CREATED,
                ex=300,
            )

        with override_settings(REALTIME_COHORT_TEAM_ALLOWLIST=allowlist):
            size = get_audience_size(
                team_id=self.team.pk,
                filters={"properties": [{"key": "id", "type": "cohort", "value": cohort.pk, "operator": "in"}]},
                group_type_index=None,
                dedupe_key="email",
                sends_email=True,
            )

        assert (size.affected, size.total, size.dedupe_key) == (2, 3, None)
        assert size.realtime_cohort is not None
        assert (size.realtime_cohort.id, size.realtime_cohort.state) == (cohort.pk, expected_state)

    @parameterized.expand(
        [
            ("realtime", True, False, True),
            ("not_realtime", False, False, False),
            # The pickers can only show and clear top-level conditions, so a nested cohort isn't flagged.
            ("realtime_nested_in_a_group", True, True, False),
        ]
    )
    def test_audience_size_flags_a_realtime_cohort_mixed_with_other_conditions(
        self, _name, realtime, nested, expect_flagged
    ):
        self._create_audience(["a@x.com"])
        cohort = Cohort.objects.create(
            team=self.team,
            name="c",
            cohort_type=CohortType.REALTIME if realtime else None,
            last_calculation=_ON,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                            "value": "performed_event",
                            "type": "behavioral",
                        }
                    ],
                }
            },
        )

        conditions = [
            {"key": "id", "type": "cohort", "value": cohort.pk, "operator": "in"},
            {"key": "email", "type": "person", "value": "x.com", "operator": "icontains"},
        ]
        size = get_audience_size(
            team_id=self.team.pk,
            filters={"properties": [{"type": "AND", "values": conditions}] if nested else conditions},
            group_type_index=None,
            dedupe_key=None,
            sends_email=True,
        )

        assert size.realtime_cohort is None
        mixed = size.realtime_cohort_with_other_conditions
        assert (mixed.id if mixed else None) == (cohort.pk if expect_flagged else None)

    @parameterized.expand(
        [
            ("same_audience_cached", True, FILTERS, None, True, (2, 2)),
            ("fresh_count_reused_by_next_preview", False, FILTERS, None, True, (2, 2)),
            ("uncached_caller_counts_again", True, FILTERS, None, False, (3, 3)),
            ("other_filters_count_again", True, {"properties": []}, None, True, (3, 3)),
            ("other_dedupe_key_counts_again", True, FILTERS, "email", True, (3, 3)),
        ]
    )
    def test_audience_size_reuses_a_recent_count_only_for_the_same_audience(
        self, _name, first_use_cached_counts, filters, dedupe_key, use_cached_counts, expected
    ):
        self._create_audience(["a@x.com", "b@x.com"])
        get_audience_size(
            team_id=self.team.pk,
            filters=FILTERS,
            group_type_index=None,
            dedupe_key=None,
            sends_email=True,
            use_cached_counts=first_use_cached_counts,
        )
        _create_person(team=self.team, distinct_ids=["user-3"], uuid=_uuid(3), properties={"subscribed": "true"})
        flush_persons_and_events()

        size = get_audience_size(
            team_id=self.team.pk,
            filters=filters,
            group_type_index=None,
            dedupe_key=dedupe_key,
            sends_email=True,
            use_cached_counts=use_cached_counts,
        )

        assert (size.affected, size.total) == expected

    def test_cached_preview_shows_the_count_a_fresh_check_just_made(self):
        self._create_audience(["a@x.com", "b@x.com"])

        def affected(use_cached_counts: bool) -> int:
            return get_audience_size(
                team_id=self.team.pk,
                filters=FILTERS,
                group_type_index=None,
                dedupe_key=None,
                sends_email=True,
                use_cached_counts=use_cached_counts,
            ).affected

        stale = affected(True)
        _create_person(team=self.team, distinct_ids=["user-3"], uuid=_uuid(3), properties={"subscribed": "true"})
        flush_persons_and_events()

        assert (stale, affected(False), affected(True)) == (2, 3, 3)

    def test_audience_size_counts_again_after_the_test_account_filters_change(self):
        self._create_audience(["a@example.com", "b@internal.example.com"])

        def affected() -> int:
            return get_audience_size(
                team_id=self.team.pk,
                filters={**FILTERS, "filter_test_accounts": True},
                group_type_index=None,
                dedupe_key=None,
                sends_email=True,
                use_cached_counts=True,
            ).affected

        before = affected()
        self.team.test_account_filters = [
            {"key": "email", "type": "person", "value": "@internal.example.com", "operator": "not_icontains"}
        ]
        self.team.save()

        assert (before, affected()) == (2, 1)

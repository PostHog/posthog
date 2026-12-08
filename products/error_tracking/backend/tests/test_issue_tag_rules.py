import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, call, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql.compiler.bytecode import create_bytecode
from posthog.hogql.parser import parse_program
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.query import execute_hogql_query

from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import ActivityLog

from products.access_control.backend.facade.api import upsert_property_access_control
from products.access_control.backend.facade.contracts import (
    PropertyAccessLevel,
    RestrictedPropertyNames,
    UpsertPropertyAccessControlInput,
)
from products.error_tracking.backend.facade import api as issue_facade
from products.error_tracking.backend.logic import team_flags
from products.error_tracking.backend.logic.issue_tags import registry, runner
from products.error_tracking.backend.logic.issue_tags.correction import UnknownIssueTagError, correct_issue_tag
from products.error_tracking.backend.logic.issue_tags.enabled import (
    _reads_restricted_property,
    enabled_issue_tag_definitions,
    readable_issue_tag_keys,
)
from products.error_tracking.backend.logic.issue_tags.flag import ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.registry import IssueTagDefinition, JevTaggerConfig
from products.error_tracking.backend.logic.issue_tags.runner import IssueTaggingSkipReason, TaggerRun, run_issue_taggers
from products.error_tracking.backend.logic.issue_tags.sync import sync_issue_tag_to_clickhouse
from products.error_tracking.backend.logic.issue_tags.taggers.rule import RuleTagger
from products.error_tracking.backend.logic.issue_tags.writer import set_issue_tag
from products.error_tracking.backend.logic.rules import MAX_SEVERITY_RULE_BYTECODE_OPS, compile_filter_bytecode
from products.error_tracking.backend.models import (
    ErrorTrackingIssue,
    ErrorTrackingIssueFingerprintV2,
    ErrorTrackingIssueTag,
    ErrorTrackingIssueTagRule,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.activities import (
    tag_issue_created_activity,
    tag_issue_created_merge_target_activity,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.types import (
    IssueCreatedSnapshot,
    IssueCreatedWorkflowInputs,
)
from products.event_definitions.backend.models import PropertyDefinition, PropertyType
from products.ml_inference.backend.facade.contracts import DecisionQuestion, DecisionResult, NoulAnswer
from products.ml_inference.backend.facade.enums import DecisionQuestionType

Source = ErrorTrackingIssueTag.Source

DECIDE = "products.error_tracking.backend.logic.issue_tags.taggers.jev.ml_inference.decide_when_available"
ACTIVITIES = "products.error_tracking.backend.temporal.lifecycle.issue_created.activities"
FETCH_EVENT_PROPERTIES = f"{ACTIVITIES}.fetch_event_properties"

# No $exception_list, so the event has no stack trace.
BIG_UNHANDLED_ORDER: dict[str, object] = {"revenue": 25, "$exception_handled": False, "$lib": "posthog-python"}
REVENUE = RestrictedProperty(name="revenue", property_type=PropertyDefinition.Type.EVENT)
# A stack trace, so Jev calls the model if it runs on this event.
BIG_UNHANDLED_ORDER_WITH_TRACE: dict[str, object] = {
    **BIG_UNHANDLED_ORDER,
    "$exception_list": [
        {
            "type": "TypeError",
            "value": "cart is undefined",
            "stacktrace": {
                "type": "resolved",
                "frames": [{"resolved_name": "pay", "source": "src/cart.py", "line": 3}],
            },
        }
    ],
}

JEV_TAG = IssueTagDefinition(
    key="cause_in_trace",
    label="Cause in trace",
    description="",
    question_version=1,
    enabled_flag=ISSUE_TAGS_FLAG,
    taggers=(JevTaggerConfig(instructions="Is the cause in the trace?", yes_at=0.7, no_at=0.3),),
)


def _program(source: str) -> list[Any]:
    return create_bytecode(parse_program(source)).bytecode


def _no_event_read(team: Team) -> dict[str, object]:
    raise AssertionError("the event must not be read")


def _event_filter(key: str, operator: str, value: Any) -> dict[str, Any]:
    leaf = {"key": key, "type": "event", "operator": operator, "value": value}
    return {"type": "AND", "values": [{"type": "AND", "values": [leaf]}]}


def _issue_created_inputs(team_id: int, issue_id: str, fingerprint: str = "fingerprint") -> IssueCreatedWorkflowInputs:
    return IssueCreatedWorkflowInputs(
        notification_id=str(uuid4()),
        team_id=team_id,
        issue_id=issue_id,
        issue=IssueCreatedSnapshot(
            name="TypeError", description=None, status="active", created_at="2026-07-21T12:00:00Z"
        ),
        fingerprint=fingerprint,
        event_uuid=str(uuid4()),
        event_timestamp="2026-07-21T12:00:00Z",
    )


class _IssueTagRuleTest(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        for name, property_type in (
            ("revenue", PropertyType.Numeric),
            ("$exception_handled", PropertyType.Boolean),
        ):
            PropertyDefinition.objects.create(
                team=self.team, name=name, type=PropertyDefinition.Type.EVENT, property_type=property_type
            )
        self.big_order = self._rule("Big order", _event_filter("revenue", "gt", 10), order_key=1, version=2)
        self.unhandled = self._rule("Unhandled", _event_filter("$exception_handled", "exact", ["false"]), order_key=2)

    def _restrict_for_the_member(self, property_name: str) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        upsert_property_access_control(
            team_id=self.team.id,
            created_by_id=self.user.id,
            input=UpsertPropertyAccessControlInput(
                property_definition_id=str(PropertyDefinition.objects.get(team=self.team, name=property_name).id),
                access_level=PropertyAccessLevel.NONE,
                organization_member_id=self.organization_membership.id,
            ),
        )

    def _card_declined_rule(self) -> ErrorTrackingIssueTagRule:
        return ErrorTrackingIssueTagRule.objects.for_team(self.team.id).create(
            team=self.team,
            label="Card declined",
            kind=ErrorTrackingIssueTagRule.Kind.DECISION_MODEL,
            question="Did the payment provider decline the card?",
            filters={"type": "AND", "values": []},
            bytecode=[],
            order_key=3,
        )

    def _rule(
        self,
        label: str,
        filters: dict[str, Any],
        *,
        order_key: int,
        version: int = 1,
        bytecode: list[Any] | None = None,
        team: Team | None = None,
    ) -> ErrorTrackingIssueTagRule:
        team = team or self.team
        return ErrorTrackingIssueTagRule.objects.for_team(team.id).create(
            team=team,
            label=label,
            filters=filters,
            bytecode=compile_filter_bytecode(team.id, filters) if bytecode is None else bytecode,
            order_key=order_key,
            version=version,
        )


@patch.object(registry, "ISSUE_TAG_DEFINITIONS", (JEV_TAG,))
@patch.object(team_flags, "feature_enabled_or_false", new=lambda *args, **kwargs: True)
class TestIssueTagRules(_IssueTagRuleTest):
    @parameterized.expand(
        [
            ("both_match", BIG_UNHANDLED_ORDER, ["big_order", "unhandled"]),
            ("neither_matches", {"revenue": 5, "$exception_handled": True}, []),
            ("one_matches", {"revenue": 25, "$exception_handled": True}, ["big_order"]),
        ]
    )
    def test_a_matching_rule_applies_its_label_and_a_miss_writes_nothing(
        self, _name: str, event_properties: dict[str, object], matching_rules: list[str]
    ) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        with patch(DECIDE, side_effect=AssertionError("no model call")):
            result = run_issue_taggers(self.team.id, issue.id, lambda team: event_properties)

        assert result == (TaggerRun(source=Source.RULE), TaggerRun(source=Source.JEV))
        rows = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue)
        rules = [getattr(self, name) for name in matching_rules]
        assert {(row.key, row.value, row.source, row.question_version, row.model) for row in rows} == {
            (rule.key, True, Source.RULE, rule.version, str(rule.id)) for rule in rules
        }

    def test_a_rule_with_an_empty_filter_applies_to_every_issue(self) -> None:
        every_issue = self._rule("Every issue", {"type": "AND", "values": []}, order_key=3)
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        run_issue_taggers(self.team.id, issue.id, lambda team: {})

        assert list(
            ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue).values_list("key", "value")
        ) == [(every_issue.key, True)]

    def test_a_rule_match_does_not_replace_a_manual_removal(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        correct_issue_tag(
            self.team.id, issue.id, self.big_order.key, applied=False, user=self.user, was_impersonated=False
        )

        run_issue_taggers(self.team.id, issue.id, lambda team: BIG_UNHANDLED_ORDER)

        tags = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue)
        assert dict(tags.values_list("key", "source")) == {
            self.big_order.key: Source.MANUAL,
            self.unhandled.key: Source.RULE,
        }
        assert tags.get(key=self.big_order.key).value is False

    def test_a_rule_match_writes_no_activity_and_a_correction_does_not_log_it(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        activity = ActivityLog.objects.filter(team_id=self.team.id, scope="ErrorTrackingIssue", item_id=str(issue.id))

        run_issue_taggers(self.team.id, issue.id, lambda team: BIG_UNHANDLED_ORDER)
        assert not activity.exists()

        correct_issue_tag(
            self.team.id, issue.id, self.big_order.key, applied=False, user=self.user, was_impersonated=False
        )
        assert [change for entry in activity for change in (entry.detail or {}).get("changes", [])] == [
            {
                "type": "ErrorTrackingIssue",
                "action": "created",
                "field": "tag",
                "before": None,
                "after": {"key": self.big_order.key, "value": False, "source": Source.MANUAL},
            }
        ]

    def test_a_rule_applies_to_and_shows_for_its_own_team_only(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        other_issue = ErrorTrackingIssue.objects.create(team=other_team)

        run_issue_taggers(other_team.id, other_issue.id, lambda team: BIG_UNHANDLED_ORDER)

        assert not ErrorTrackingIssueTag.objects.for_team(other_team.id).filter(issue=other_issue).exists()
        code_keys = [definition.key for definition in registry.ISSUE_TAG_DEFINITIONS]
        assert [definition.key for definition in enabled_issue_tag_definitions(self.team.id, self.user)] == [
            *code_keys,
            self.big_order.key,
            self.unhandled.key,
        ]
        assert [definition.key for definition in enabled_issue_tag_definitions(other_team.id, self.user)] == code_keys
        with self.assertRaises(UnknownIssueTagError):
            correct_issue_tag(
                other_team.id, other_issue.id, self.big_order.key, applied=True, user=self.user, was_impersonated=False
            )

    @parameterized.expand(
        [
            ("of_a_property_rule_that_filters_on_it", "revenue", "big_order"),
            ("of_a_decision_model_rule_when_the_model_reads_it", "$current_url", "card_declined"),
        ]
    )
    def test_hides_a_rule_label_from_a_member_who_may_not_read_its_property(
        self, _name: str, restricted_property: str, hidden_rule: str
    ) -> None:
        self.card_declined = self._card_declined_rule()
        PropertyDefinition.objects.create(
            team=self.team, name="$current_url", type=PropertyDefinition.Type.EVENT, property_type=PropertyType.String
        )
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        run_issue_taggers(self.team.id, issue.id, lambda team: BIG_UNHANDLED_ORDER)
        ErrorTrackingIssueTag.objects.for_team(self.team.id).create(
            team=self.team, issue=issue, key=self.card_declined.key, value=True, source=Source.JEV, question_version=1
        )
        other = User.objects.create_and_join(self.organization, "other@example.com", "password")
        outsider = User.objects.create(email="outsider@example.com")
        self._restrict_for_the_member(restricted_property)
        code_keys = {definition.key for definition in registry.ISSUE_TAG_DEFINITIONS}
        hidden = getattr(self, hidden_rule).key
        every = {self.big_order.key, self.unhandled.key, self.card_declined.key}

        def visible(user: User) -> tuple[set[str], set[str]]:
            tags = issue_facade.get_issue(issue.id, self.team.id, with_tags_for=user).tags or []
            listed = issue_facade.list_issue_tag_definitions(self.team.id, user)
            return {tag.key for tag in tags}, {definition.key for definition in listed} - code_keys

        assert visible(self.user) == (every - {hidden}, every - {hidden})
        assert visible(other) == (every, every)
        assert visible(outsider) == (set(), set())
        for user in (self.user, outsider):
            with self.assertRaises(UnknownIssueTagError):
                correct_issue_tag(self.team.id, issue.id, hidden, applied=False, user=user, was_impersonated=False)

    @parameterized.expand(
        [
            (
                "raises_on_this_event",
                lambda team_id: compile_filter_bytecode(
                    team_id, _event_filter("signed_up_at", "is_date_before", "2026-01-01")
                ),
                timedelta(seconds=60),
                timedelta(seconds=60),
                None,
                True,
            ),
            (
                "runs_past_its_timeout",
                lambda team_id: _program("while (true) {}"),
                timedelta(milliseconds=200),
                timedelta(seconds=60),
                None,
                True,
            ),
            (
                "runs_out_the_issue_budget",
                lambda team_id: _program("while (true) {}"),
                timedelta(seconds=60),
                timedelta(milliseconds=200),
                None,
                False,
            ),
            (
                "not_hogvm_bytecode",
                lambda team_id: ["not bytecode"],
                timedelta(seconds=60),
                timedelta(seconds=60),
                "Rule bytecode is not HogVM bytecode",
                True,
            ),
            (
                "bytecode_over_the_size_limit",
                lambda team_id: ["_H", 1, *([None] * MAX_SEVERITY_RULE_BYTECODE_OPS)],
                timedelta(seconds=60),
                timedelta(seconds=60),
                f"Rule bytecode has {MAX_SEVERITY_RULE_BYTECODE_OPS + 2} operations, maximum is {MAX_SEVERITY_RULE_BYTECODE_OPS}",
                True,
            ),
        ]
    )
    def test_disables_a_rule_only_for_a_fault_in_its_bytecode(
        self,
        _name: str,
        bytecode: Callable[[int], list[Any]],
        rule_timeout: timedelta,
        issue_budget: timedelta,
        disabled_message: str | None,
        other_rules_run: bool,
    ) -> None:
        broken = self._rule("Broken", {}, order_key=0, bytecode=bytecode(self.team.id))
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        tagger = RuleTagger(rule_timeout=rule_timeout, issue_budget=issue_budget)

        with patch.object(runner, "TAGGERS", (tagger,)):
            result = run_issue_taggers(self.team.id, issue.id, lambda team: BIG_UNHANDLED_ORDER)

        broken.refresh_from_db()
        applied = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue).values_list("key", flat=True)
        listed = {definition.key for definition in enabled_issue_tag_definitions(self.team.id, self.user)}
        assert result == (TaggerRun(source=Source.RULE),)
        assert ((broken.disabled_data or {}).get("message"), set(applied), broken.key in listed) == (
            disabled_message,
            {self.big_order.key, self.unhandled.key} if other_rules_run else set(),
            disabled_message is None,
        )

    def test_reads_no_rules_while_issue_tags_are_off(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        with patch.object(team_flags, "feature_enabled_or_false", return_value=False), self.assertNumQueries(0):
            definitions = enabled_issue_tag_definitions(self.team.id, self.user)
            result = run_issue_taggers(self.team.id, issue.id, _no_event_read)
            readable_keys = readable_issue_tag_keys(self.team.id, {REVENUE})

        code_keys = frozenset(definition.key for definition in registry.ISSUE_TAG_DEFINITIONS)
        assert (definitions, result, readable_keys) == ((), IssueTaggingSkipReason.DISABLED, code_keys)

    def test_an_exception_that_merges_at_creation_adds_rule_labels_to_the_target_issue(self) -> None:
        target = self._issue_with_fingerprint("merged-in")
        self._issue_with_fingerprint("unrelated")
        correct_issue_tag(
            self.team.id, target.id, self.big_order.key, applied=False, user=self.user, was_impersonated=False
        )

        with patch(FETCH_EVENT_PROPERTIES, return_value=BIG_UNHANDLED_ORDER_WITH_TRACE), patch(DECIDE) as decide:
            tag_issue_created_merge_target_activity(self._merged_inputs("merged-in"))

        decide.assert_not_called()
        tags = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=target)
        assert set(tags.values_list("key", "value", "source")) == {
            (self.big_order.key, False, Source.MANUAL),
            (self.unhandled.key, True, Source.RULE),
        }

    def test_a_merged_exception_reads_no_issue_and_no_event_when_the_team_has_no_rules(self) -> None:
        ErrorTrackingIssueTagRule.objects.for_team(self.team.id).delete()
        self._issue_with_fingerprint("merged-in")

        with patch(FETCH_EVENT_PROPERTIES) as fetch_event_properties, self.assertNumQueries(3):
            tag_issue_created_merge_target_activity(self._merged_inputs("merged-in"))

        fetch_event_properties.assert_not_called()

    def _issue_with_fingerprint(self, fingerprint: str) -> ErrorTrackingIssue:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        ErrorTrackingIssueFingerprintV2.objects.create(team=self.team, issue=issue, fingerprint=fingerprint)
        return issue

    def _merged_inputs(self, fingerprint: str) -> IssueCreatedWorkflowInputs:
        # The merge deleted the issue that cymbal created for the exception, so issue_id names no issue.
        return _issue_created_inputs(self.team.id, str(uuid4()), fingerprint)


@patch.object(team_flags, "feature_enabled_or_false", new=lambda *args, **kwargs: True)
class TestDecisionModelIssueTagRules(_IssueTagRuleTest):
    def setUp(self) -> None:
        super().setUp()
        self.card_declined = self._card_declined_rule()

    @parameterized.expand(
        [
            ("yes_at_the_threshold", 0.7, True),
            ("unsure_below_the_threshold", 0.69, False),
        ]
    )
    def test_each_rule_is_answered_by_the_tagger_of_its_kind_from_one_event_read(
        self, _name: str, probability: float, applied: bool
    ) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        load_event_properties = MagicMock(return_value=BIG_UNHANDLED_ORDER_WITH_TRACE)

        with patch(DECIDE, return_value=self._answer(probability)) as decide:
            result = run_issue_taggers(self.team.id, issue.id, load_event_properties)

        assert result == (TaggerRun(source=Source.RULE), TaggerRun(source=Source.JEV))
        load_event_properties.assert_called_once()
        assert decide.call_args.args[0].questions == {
            self.card_declined.key: DecisionQuestion(
                type=DecisionQuestionType.NOUL, instructions="Did the payment provider decline the card?"
            )
        }
        rows = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue)
        jev_row = {(self.card_declined.key, True, Source.JEV, probability)} if applied else set()
        assert set(rows.values_list("key", "value", "source", "probability")) == {
            (self.big_order.key, True, Source.RULE, None),
            (self.unhandled.key, True, Source.RULE, None),
            *jev_row,
        }
        self.card_declined.refresh_from_db()
        assert self.card_declined.disabled_data is None

    def test_asks_no_model_with_the_jev_flag_off_and_still_runs_the_property_rules(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        with (
            patch.object(
                team_flags, "feature_enabled_or_false", new=lambda flag, *args, **kwargs: flag == ISSUE_TAGS_FLAG
            ),
            patch(DECIDE) as decide,
        ):
            result = run_issue_taggers(self.team.id, issue.id, lambda team: BIG_UNHANDLED_ORDER_WITH_TRACE)

        assert result == (TaggerRun(source=Source.RULE),)
        decide.assert_not_called()
        rows = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue)
        assert set(rows.values_list("key", flat=True)) == {self.big_order.key, self.unhandled.key}

    def test_a_yes_from_the_model_does_not_replace_a_manual_removal(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        correct_issue_tag(
            self.team.id, issue.id, self.card_declined.key, applied=False, user=self.user, was_impersonated=False
        )

        with patch(DECIDE, return_value=self._answer(0.95)) as decide:
            result = run_issue_taggers(self.team.id, issue.id, lambda team: BIG_UNHANDLED_ORDER_WITH_TRACE)

        assert result == (TaggerRun(source=Source.RULE), TaggerRun(source=Source.JEV))
        decide.assert_called_once()
        tag = ErrorTrackingIssueTag.objects.for_team(self.team.id).get(issue=issue, key=self.card_declined.key)
        assert (tag.source, tag.value) == (Source.MANUAL, False)

    def test_another_teams_new_issue_gets_its_rule_tags_while_a_model_call_is_open(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        every_issue = self._rule("Every issue", {"type": "AND", "values": []}, order_key=1, team=other_team)
        waiting = ErrorTrackingIssue.objects.create(team=self.team)
        other = ErrorTrackingIssue.objects.create(team=other_team)
        tag_slots = threading.BoundedSemaphore(1)
        jev_slots = threading.BoundedSemaphore(1)

        def tag_the_other_issue_then_answer(*args: object, **kwargs: object) -> DecisionResult:
            assert not jev_slots.acquire(blocking=False), "the model call must hold a Jev slot"
            tag_issue_created_activity(_issue_created_inputs(other.team_id, str(other.id)))
            return self._answer(0.95)

        with (
            patch(f"{ACTIVITIES}.ISSUE_TAG_WORKER_SLOTS", tag_slots),
            patch(f"{ACTIVITIES}.JEV_CALL_WORKER_SLOTS", jev_slots),
            patch(FETCH_EVENT_PROPERTIES, return_value=BIG_UNHANDLED_ORDER_WITH_TRACE),
            patch(DECIDE, side_effect=tag_the_other_issue_then_answer) as decide,
        ):
            tag_issue_created_activity(_issue_created_inputs(waiting.team_id, str(waiting.id)))

        decide.assert_called_once()
        other_tags = ErrorTrackingIssueTag.objects.for_team(other_team.id).filter(issue=other)
        assert list(other_tags.values_list("key", "source")) == [(every_issue.key, Source.RULE)]
        assert tag_slots.acquire(blocking=False)
        assert jev_slots.acquire(blocking=False)

    def test_a_new_issue_keeps_its_rule_tags_and_skips_its_questions_when_no_model_call_slot_is_free(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        jev_slots = threading.BoundedSemaphore(1)
        jev_slots.acquire()

        with (
            patch(f"{ACTIVITIES}.JEV_CALL_WORKER_SLOTS", jev_slots),
            patch(FETCH_EVENT_PROPERTIES, return_value=BIG_UNHANDLED_ORDER_WITH_TRACE),
            patch(DECIDE) as decide,
            patch(f"{ACTIVITIES}.ERROR_TRACKING_ISSUE_TAGGER_OUTCOMES") as outcomes,
        ):
            tag_issue_created_activity(_issue_created_inputs(issue.team_id, str(issue.id)))

        decide.assert_not_called()
        rows = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue)
        assert set(rows.values_list("key", flat=True)) == {self.big_order.key, self.unhandled.key}
        assert outcomes.labels.call_args_list == [
            call(tagger="rule", outcome="answered"),
            call(tagger="jev", outcome="model_busy"),
        ]

    def test_a_new_issue_skips_its_questions_while_another_issue_stores_its_model_answers(self) -> None:
        storing = ErrorTrackingIssue.objects.create(team=self.team)
        arriving = ErrorTrackingIssue.objects.create(team=self.team)
        jev_slots = threading.BoundedSemaphore(1)

        def tag_the_arriving_issue_then_store(*args: Any) -> bool:
            issue_id, source = args[1], args[4]
            if issue_id == storing.id and source == Source.JEV:
                tag_issue_created_activity(_issue_created_inputs(self.team.id, str(arriving.id)))
            return set_issue_tag(*args)

        with (
            patch(f"{ACTIVITIES}.JEV_CALL_WORKER_SLOTS", jev_slots),
            patch(FETCH_EVENT_PROPERTIES, return_value=BIG_UNHANDLED_ORDER_WITH_TRACE),
            patch(DECIDE, return_value=self._answer(0.95)) as decide,
            patch.object(runner, "set_issue_tag", side_effect=tag_the_arriving_issue_then_store),
            patch(f"{ACTIVITIES}.ERROR_TRACKING_ISSUE_TAGGER_OUTCOMES") as outcomes,
        ):
            tag_issue_created_activity(_issue_created_inputs(self.team.id, str(storing.id)))

        decide.assert_called_once()
        assert call(tagger="jev", outcome="model_busy") in outcomes.labels.call_args_list
        arriving_tags = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=arriving)
        assert set(arriving_tags.values_list("key", flat=True)) == {self.big_order.key, self.unhandled.key}
        assert jev_slots.acquire(blocking=False)

    def _answer(self, probability: float) -> DecisionResult:
        return DecisionResult(
            model="jev-model", answers={self.card_declined.key: NoulAnswer(probability=probability)}, input_tokens=1
        )


class TestIssueTagRowsInHogQL(ClickhouseTestMixin, _IssueTagRuleTest):
    @parameterized.expand(
        [
            ("restricted_member", (JEV_TAG,), True, True, {"code_tag", "unhandled"}),
            (
                "member_without_restrictions",
                (JEV_TAG,),
                False,
                True,
                {"code_tag", "big_order", "unhandled", "deleted_rule"},
            ),
            ("issue_tags_off", (JEV_TAG,), True, False, {"code_tag"}),
            ("issue_tags_off_without_a_code_tag", (), True, False, set()),
        ]
    )
    def test_hides_the_rows_of_a_rule_from_a_member_who_may_not_read_its_property(
        self,
        _name: str,
        code_tags: tuple[IssueTagDefinition, ...],
        restricted: bool,
        issue_tags_on: bool,
        expected: set[str],
    ) -> None:
        keys = {
            "code_tag": JEV_TAG.key,
            "big_order": self.big_order.key,
            "unhandled": self.unhandled.key,
            "deleted_rule": f"rule_{uuid4().hex}",
        }
        issue_id = uuid4()
        for key in keys.values():
            sync_issue_tag_to_clickhouse(
                team_id=self.team.pk, issue_id=issue_id, key=key, value=True, updated_at=datetime.now(UTC)
            )
        self._restrict_for_the_member("revenue")
        member = (
            self.user
            if restricted
            else User.objects.create_and_join(self.organization, "other@example.com", "password")
        )

        with (
            patch.object(registry, "ISSUE_TAG_DEFINITIONS", code_tags),
            patch.object(team_flags, "feature_enabled_or_false", return_value=issue_tags_on),
        ):
            response = execute_hogql_query(
                "SELECT key FROM posthog.raw_error_tracking_issue_tags", self.team, user=member
            )

        names = {key: name for name, key in keys.items()}
        assert {names[key] for (key,) in response.results} == expected


NONE: dict[str, frozenset[str]] = {"event": frozenset(), "person": frozenset()}
PLAN = frozenset({"plan"})
GROUP_PLAN = {"key": "plan", "type": "group", "group_type_index": 0}


def _filter(leaf: dict[str, Any]) -> dict[str, Any]:
    return {"type": "AND", "values": [{"type": "AND", "values": [leaf]}]}


def _events(*names: str) -> RestrictedPropertyNames:
    return RestrictedPropertyNames(event=frozenset(names), person=frozenset())


def _people(*names: str) -> RestrictedPropertyNames:
    return RestrictedPropertyNames(event=frozenset(), person=frozenset(names))


class TestRuleFilterReadsRestrictedProperty(SimpleTestCase):
    @parameterized.expand(
        [
            ("same_name", _event_filter("revenue", "gt", 10), _events("revenue"), True),
            (
                "parent_of_a_restricted_path",
                _event_filter("payload", "is_set", "is_set"),
                _events("payload.secret"),
                True,
            ),
            (
                "child_of_a_restricted_name",
                _event_filter("customer.ssn", "is_set", "is_set"),
                _events("customer"),
                True,
            ),
            ("unrelated_name", _event_filter("revenue", "gt", 10), _events("plan"), False),
            ("person_property", _filter({"key": "email", "type": "person"}), _people("email"), True),
            ("event_name_on_a_person_filter", _filter({"key": "email", "type": "person"}), _events("email"), False),
            ("group_property_of_its_type", _filter(GROUP_PLAN), RestrictedPropertyNames(**NONE, group={0: PLAN}), True),
            (
                "group_property_of_another_type",
                _filter(GROUP_PLAN),
                RestrictedPropertyNames(**NONE, group={1: PLAN}),
                False,
            ),
            ("hogql_filter", _filter({"type": "hogql", "key": "properties.plan"}), _events("x"), True),
            ("filter_without_a_key", _filter({"type": "event", "value": 1}), _events("x"), True),
            ("value_that_is_not_a_filter", {"type": "AND", "values": ["revenue"]}, _events("x"), True),
        ]
    )
    def test_follows_dot_paths_and_fails_closed(
        self, _name: str, filters: dict[str, Any], restricted: RestrictedPropertyNames, expected: bool
    ) -> None:
        assert _reads_restricted_property(filters, restricted) is expected

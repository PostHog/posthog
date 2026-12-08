from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from rest_framework import serializers, status

from posthog.constants import AvailableFeature
from posthog.models import User

from products.access_control.backend.facade.api import upsert_property_access_control
from products.access_control.backend.facade.contracts import PropertyAccessLevel, UpsertPropertyAccessControlInput
from products.error_tracking.backend.logic import team_flags
from products.error_tracking.backend.logic.issue_tags.flag import JEV_ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.registry import JEV_STATE_PROPERTIES, MAX_JEV_RULES_PER_TEAM
from products.error_tracking.backend.logic.issue_tags.rules import (
    MAX_ISSUE_TAG_RULE_FILTERS_BYTES,
    MAX_ISSUE_TAG_RULE_QUESTION_LENGTH,
    MAX_ISSUE_TAG_RULES_PER_TEAM,
    IssueTagRuleQuestionError,
    create_issue_tag_rule,
    update_issue_tag_rule,
)
from products.error_tracking.backend.logic.issue_tags.runner import TaggerRun, run_issue_taggers
from products.error_tracking.backend.logic.issue_tags.sweep import TeamTagRuleSweep, sweep_team_tag_rules
from products.error_tracking.backend.logic.issue_tags.taggers.rule import rule_globals
from products.error_tracking.backend.models import ErrorTrackingIssue, ErrorTrackingIssueTag, ErrorTrackingIssueTagRule
from products.error_tracking.backend.presentation.views.issue_tag_rules import (
    ErrorTrackingIssueTagRuleCreateRequestSerializer,
    ErrorTrackingIssueTagRuleUpdateRequestSerializer,
)
from products.event_definitions.backend.models import PropertyDefinition
from products.ml_inference.backend.facade.contracts import DecisionQuestion, DecisionResult, NoulAnswer
from products.ml_inference.backend.facade.enums import DecisionQuestionType

from common.hogvm.python.execute import execute_bytecode
from common.hogvm.python.utils import MAX_REGEX_PATTERN_LENGTH

Source = ErrorTrackingIssueTag.Source

DECIDE = "products.error_tracking.backend.logic.issue_tags.taggers.jev.ml_inference.decide_when_available"


def _event_filter(key: str, value: Any, *, filter_type: str = "event", operator: str = "exact") -> dict[str, Any]:
    leaf = {"key": key, "type": filter_type, "operator": operator, "value": value}
    return {"type": "AND", "values": [{"type": "AND", "values": [leaf]}]}


ENTERPRISE_PLAN = _event_filter("plan", ["enterprise"])
BIG_ORDER = _event_filter("revenue", 10, operator="gt")
# No filter type, which the compiler reads as an event property.
UNTYPED_PRO_PLAN = {"type": "AND", "values": [{"type": "AND", "values": [{"key": "plan", "value": ["pro"]}]}]}
CHECKOUT_PAGE = _event_filter("$pathname", ["/checkout"])
ENTERPRISE_OR_PRO_PLAN = _event_filter("plan", ["enterprise", "pro"])
DISABLED = {"message": "Rule timed out"}
GATEWAY_QUESTION = "Did this error happen because the payment gateway did not answer in time?"
STOCK_QUESTION = "Did this error happen because an item was out of stock?"
GATEWAY_RULE = {"kind": "decision_model", "question": GATEWAY_QUESTION}
STOCK_RULE = {"kind": "decision_model", "question": STOCK_QUESTION}
NO_FILTERS = {"type": "AND", "values": []}
GATEWAY_TIMEOUT: dict[str, object] = {
    "$exception_list": [
        {
            "type": "TimeoutError",
            "value": "the gateway did not answer",
            "stacktrace": {
                "type": "resolved",
                "frames": [{"resolved_name": "charge", "source": "src/checkout.py", "line": 12}],
            },
        }
    ]
}
# Every property that the decision model reads.
GATEWAY_TIMEOUT_ON_CHECKOUT: dict[str, object] = {
    **GATEWAY_TIMEOUT,
    "$exception_level": "error",
    "$current_url": "https://shop.example.com/checkout",
    "$lib": "web",
}
OVER_THE_LIMIT_QUESTION = "x" * (MAX_ISSUE_TAG_RULE_QUESTION_LENGTH + 1)
PROPERTY = ErrorTrackingIssueTagRule.Kind.PROPERTY
DECISION_MODEL = ErrorTrackingIssueTagRule.Kind.DECISION_MODEL


def _status_and_code(response: Any) -> tuple[int, str | None]:
    return response.status_code, response.json()["code"] if response.status_code >= 400 else None


class TestIssueTagRuleRequestSerializers(SimpleTestCase):
    @parameterized.expand(
        [
            ("create", ErrorTrackingIssueTagRuleCreateRequestSerializer),
            ("update", ErrorTrackingIssueTagRuleUpdateRequestSerializer),
        ]
    )
    def test_a_color_outside_the_set_is_rejected(
        self, _name: str, serializer_class: type[serializers.Serializer]
    ) -> None:
        serializer = serializer_class(data={"color": "grey"})

        assert not serializer.is_valid()
        assert serializer.errors["color"][0].code == "invalid_choice"

    @parameterized.expand(
        [
            (f"{name}_{case}", serializer_class, question, code)
            for name, serializer_class in (
                ("create", ErrorTrackingIssueTagRuleCreateRequestSerializer),
                ("update", ErrorTrackingIssueTagRuleUpdateRequestSerializer),
            )
            for case, question, code in (
                ("blank", "   ", "blank"),
                ("over_the_limit", OVER_THE_LIMIT_QUESTION, "max_length"),
            )
        ]
    )
    def test_a_question_that_is_blank_or_over_the_limit_is_rejected(
        self, _name: str, serializer_class: type[serializers.Serializer], question: str, code: str
    ) -> None:
        serializer = serializer_class(data={"question": question})

        assert not serializer.is_valid()
        assert serializer.errors["question"][0].code == code


@patch.object(team_flags, "feature_enabled_or_false", new=lambda *args, **kwargs: True)
class TestIssueTagRuleQuestionLimit(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "create",
                lambda: create_issue_tag_rule(
                    1, User(), label="Gateway", description="", kind=DECISION_MODEL, question=OVER_THE_LIMIT_QUESTION
                ),
            ),
            ("update", lambda: update_issue_tag_rule(1, str(uuid4()), User(), question=OVER_THE_LIMIT_QUESTION)),
        ]
    )
    def test_a_caller_past_the_serializer_cannot_store_a_question_over_the_limit(self, _name: str, write: Any) -> None:
        with self.assertRaises(IssueTagRuleQuestionError):
            write()


@patch.object(team_flags, "feature_enabled_or_false", new=lambda *args, **kwargs: True)
class TestIssueTagRuleAPI(APIBaseTest):
    def _url(self, rule_id: str | None = None) -> str:
        base = f"/api/projects/{self.team.id}/error_tracking/tag_rules/"
        return f"{base}{rule_id}/" if rule_id else base

    def _create(self, label: str = "Enterprise", filters: dict[str, Any] = ENTERPRISE_PLAN) -> dict[str, Any]:
        response = self.client.post(self._url(), data={"label": label, "filters": filters}, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _create_question_rule(self) -> dict[str, Any]:
        response = self.client.post(self._url(), data={"label": "Gateway", **GATEWAY_RULE}, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _stored_question_rule(self, team: Any = None) -> ErrorTrackingIssueTagRule:
        team = team or self.team
        return ErrorTrackingIssueTagRule.objects.for_team(team.id).create(
            team=team, label="Gateway", **GATEWAY_RULE, filters=NO_FILTERS, bytecode=[], order_key=0
        )

    def _tag(self, rule: dict[str, Any], issue: ErrorTrackingIssue) -> ErrorTrackingIssueTag:
        return ErrorTrackingIssueTag.objects.for_team(self.team.id).create(
            team=self.team, issue=issue, key=rule["key"], value=True, source=Source.RULE, question_version=1
        )

    def test_a_created_rule_labels_a_new_issue_that_matches(self) -> None:
        rule = self._create()
        matching = ErrorTrackingIssue.objects.create(team=self.team)
        other = ErrorTrackingIssue.objects.create(team=self.team)

        run_issue_taggers(self.team.id, matching.id, lambda team: {"plan": "enterprise"})
        run_issue_taggers(self.team.id, other.id, lambda team: {"plan": "free"})

        tags = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(key=rule["key"])
        assert list(tags.values_list("issue_id", "value", "question_version")) == [(matching.id, True, 1)]
        assert (rule["label"], rule["version"], rule["disabled_data"]) == ("Enterprise", 1, None)

    def test_a_created_question_rule_asks_the_decision_model_about_a_new_issue(self) -> None:
        rule = self._create_question_rule()
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        yes = DecisionResult(model="decision-model", answers={rule["key"]: NoulAnswer(probability=0.9)}, input_tokens=1)

        with patch(DECIDE, return_value=yes) as decide:
            run_issue_taggers(self.team.id, issue.id, lambda team: GATEWAY_TIMEOUT)

        assert decide.call_args.args[0].questions == {
            rule["key"]: DecisionQuestion(type=DecisionQuestionType.NOUL, instructions=GATEWAY_QUESTION)
        }
        tags = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue)
        assert list(tags.values_list("key", "value", "source", "question_version")) == [
            (rule["key"], True, Source.JEV, 1)
        ]
        assert (rule["kind"], rule["question"], rule["filters"], rule["version"]) == (
            "decision_model",
            GATEWAY_QUESTION,
            NO_FILTERS,
            1,
        )

    @parameterized.expand(
        [
            ("decision_model_with_filters", {**GATEWAY_RULE, "filters": ENTERPRISE_PLAN}, "filters"),
            ("decision_model_without_a_question", {"kind": "decision_model"}, "question"),
            ("property_with_a_question", {"filters": ENTERPRISE_PLAN, "question": GATEWAY_QUESTION}, "question"),
            ("property_without_filters", {"kind": "property"}, "filters"),
        ]
    )
    def test_create_rejects_fields_that_do_not_fit_the_kind_of_the_rule(
        self, _name: str, fields: dict[str, Any], attr: str
    ) -> None:
        response = self.client.post(self._url(), data={"label": "Gateway", **fields}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == attr
        assert not ErrorTrackingIssueTagRule.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("available", True, True, "available", None),
            (
                "ai_data_processing_not_approved",
                True,
                False,
                "ai_data_processing_not_approved",
                "ai_data_processing_not_approved",
            ),
            ("flag_off", False, True, "unavailable", "decision_model_rules_unavailable"),
            # The flag is checked before the approval.
            (
                "flag_off_and_ai_data_processing_not_approved",
                False,
                False,
                "unavailable",
                "decision_model_rules_unavailable",
            ),
        ]
    )
    def test_a_question_needs_the_decision_model_flag_and_ai_data_processing_approval(
        self, _name: str, flag_on: bool, approved: bool, availability: str, refused_with: str | None
    ) -> None:
        existing = self._stored_question_rule()
        self.organization.is_ai_data_processing_approved = approved
        self.organization.save()

        with patch.object(
            team_flags,
            "feature_enabled_or_false",
            new=lambda flag, *args, **kwargs: flag_on or flag != JEV_ISSUE_TAGS_FLAG,
        ):
            listed = self.client.get(self._url()).json()
            create = self.client.post(self._url(), data={"label": "Stock", **STOCK_RULE}, format="json")
            edit_label_with_the_same_question = self.client.patch(
                self._url(str(existing.id)), data={"label": "Renamed", "question": GATEWAY_QUESTION}, format="json"
            )
            edit_question = self.client.patch(
                self._url(str(existing.id)), data={"question": STOCK_QUESTION}, format="json"
            )

        assert (listed["decision_model_rule_availability"], [rule["id"] for rule in listed["results"]]) == (
            availability,
            [str(existing.id)],
        )
        refused = (400, refused_with)
        assert (_status_and_code(create), _status_and_code(edit_question)) == (
            (refused, refused) if refused_with else ((201, None), (204, None))
        )
        assert edit_label_with_the_same_question.status_code == status.HTTP_204_NO_CONTENT
        rules = ErrorTrackingIssueTagRule.objects.for_team(self.team.id)
        assert set(rules.values_list("label", "question", "version")) == (
            {("Renamed", GATEWAY_QUESTION, 1)}
            if refused_with
            else {("Renamed", STOCK_QUESTION, 2), ("Stock", STOCK_QUESTION, 1)}
        )

    @parameterized.expand(
        [
            ("person_filter", _event_filter("email", ["a@example.com"], filter_type="person")),
            ("cohort_filter", _event_filter("id", 1, filter_type="cohort", operator="in")),
            (
                "hogql_filter",
                {"type": "AND", "values": [{"type": "AND", "values": [{"key": "1 = 1", "type": "hogql"}]}]},
            ),
            (
                "person_filter_beside_an_event_filter",
                {
                    "type": "OR",
                    "values": [
                        ENTERPRISE_PLAN["values"][0],
                        _event_filter("email", ["a@example.com"], filter_type="person")["values"][0],
                    ],
                },
            ),
            ("compile_error", _event_filter("plan", "(", operator="regex")),
            ("oversized_filters", _event_filter("plan", ["x" * MAX_ISSUE_TAG_RULE_FILTERS_BYTES])),
            ("not_a_filter_group", {"not": "valid"}),
            ("no_filters", {"type": "AND", "values": [{"type": "AND", "values": []}]}),
            ("empty_property_key", _event_filter("", "4", operator="icontains")),
            ("empty_filter_beside_an_event_filter", {"type": "OR", "values": [{}, ENTERPRISE_PLAN]}),
            ("date_operator_with_a_number", _event_filter("plan", 5, operator="is_date_exact")),
            ("regex_over_the_vm_limit", _event_filter("plan", "a" * (MAX_REGEX_PATTERN_LENGTH + 1), operator="regex")),
            # The compiler wraps a contains value in two wildcards, which puts this pattern one over the limit.
            (
                "contains_over_the_vm_limit",
                _event_filter("plan", "a" * (MAX_REGEX_PATTERN_LENGTH - 1), operator="icontains"),
            ),
            ("three_levels_of_groups", {"type": "AND", "values": [ENTERPRISE_PLAN]}),
        ]
    )
    def test_create_and_edit_reject_filters_a_rule_cannot_run(self, _name: str, filters: dict[str, Any]) -> None:
        rule = ErrorTrackingIssueTagRule.objects.for_team(self.team.id).create(
            team=self.team, label="Enterprise", filters=ENTERPRISE_PLAN, bytecode=[], order_key=0
        )

        created = self.client.post(self._url(), data={"label": "Enterprise", "filters": filters}, format="json")
        edited = self.client.patch(self._url(str(rule.id)), data={"filters": filters}, format="json")

        for response in (created, edited):
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"] == "filters"
        assert list(ErrorTrackingIssueTagRule.objects.unscoped().values_list("id", "filters")) == [
            (rule.id, ENTERPRISE_PLAN)
        ]

    def test_a_filter_edit_of_a_decision_model_rule_is_refused_and_keeps_its_tags(self) -> None:
        rule = ErrorTrackingIssueTagRule.objects.for_team(self.team.id).create(
            team=self.team,
            label="Card declined",
            kind=ErrorTrackingIssueTagRule.Kind.DECISION_MODEL,
            question="Did the payment provider decline the card?",
            filters={"type": "AND", "values": []},
            bytecode=[],
            order_key=0,
        )
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        ErrorTrackingIssueTag.objects.for_team(self.team.id).create(
            team=self.team, issue=issue, key=rule.key, value=True, source="jev", question_version=1
        )

        edited = self.client.patch(self._url(str(rule.id)), data={"filters": ENTERPRISE_PLAN}, format="json")
        renamed = self.client.patch(self._url(str(rule.id)), data={"label": "Declined card"}, format="json")

        assert (edited.status_code, edited.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "filters")
        assert renamed.status_code == status.HTTP_204_NO_CONTENT
        stored = ErrorTrackingIssueTagRule.objects.for_team(self.team.id).get(id=rule.id)
        assert (stored.key, stored.version, stored.filters) == (rule.key, 1, {"type": "AND", "values": []})
        assert stored.label == "Declined card"
        assert ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(key=rule.key).exists()

    @parameterized.expand(
        [
            ("label", {"label": "Big customer"}, "Big customer", "", 1, DISABLED, True, []),
            ("description", {"description": "Pays yearly"}, "Enterprise", "Pays yearly", 1, DISABLED, True, []),
            ("same_filters", {"filters": ENTERPRISE_PLAN}, "Enterprise", "", 1, None, True, []),
            ("same_property", {"filters": ENTERPRISE_OR_PRO_PLAN}, "Enterprise", "", 2, None, True, []),
            ("new_property", {"filters": CHECKOUT_PAGE}, "Enterprise", "", 2, None, False, [2]),
        ]
    )
    def test_only_a_filter_edit_restarts_the_rule(
        self,
        _name: str,
        payload: dict[str, Any],
        label: str,
        description: str,
        version: int,
        disabled_data: dict[str, Any] | None,
        keeps_key_and_labels: bool,
        checkout_tag_versions: list[int],
    ) -> None:
        rule = self._create()
        tag = self._tag(rule, ErrorTrackingIssue.objects.create(team=self.team))
        ErrorTrackingIssueTagRule.objects.for_team(self.team.id).filter(id=rule["id"]).update(disabled_data=DISABLED)

        response = self.client.patch(self._url(rule["id"]), data=payload, format="json")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.json()
        updated = self.client.get(self._url(rule["id"])).json()
        assert (
            updated["key"] == rule["key"],
            updated["label"],
            updated["description"],
            updated["version"],
            updated["disabled_data"],
        ) == (keeps_key_and_labels, label, description, version, disabled_data)
        assert ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(id=tag.id).exists() == keeps_key_and_labels
        # The issue list filters and shows only the keys in the team's tag definitions, so a key left out matches nothing.
        definitions = self.client.get(f"/api/projects/{self.team.id}/error_tracking/issues/tag_definitions/").json()
        defined_keys = {definition["key"] for definition in definitions["results"]}
        active = disabled_data is None
        assert (rule["key"] in defined_keys, updated["key"] in defined_keys) == (
            keeps_key_and_labels and active,
            active,
        )
        checkout = ErrorTrackingIssue.objects.create(team=self.team)
        run_issue_taggers(self.team.id, checkout.id, lambda team: {"$pathname": "/checkout"})
        checkout_tags = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=checkout)
        assert list(checkout_tags.values_list("question_version", flat=True)) == checkout_tag_versions

    @parameterized.expand(
        [
            ("label", "decision_model", {"label": "Renamed"}, None, 1, GATEWAY_QUESTION),
            ("same_question", "decision_model", {"question": GATEWAY_QUESTION}, None, 1, GATEWAY_QUESTION),
            ("new_question", "decision_model", {"question": STOCK_QUESTION}, None, 2, STOCK_QUESTION),
            ("question_for_a_property_rule", "property", {"question": STOCK_QUESTION}, "question", 1, ""),
        ]
    )
    def test_an_edit_keeps_the_key_and_the_tags_and_only_a_new_question_starts_a_version(
        self, _name: str, kind: str, payload: dict[str, Any], refused_attr: str | None, version: int, question: str
    ) -> None:
        rule = self._create_question_rule() if kind == "decision_model" else self._create()
        tag = self._tag(rule, ErrorTrackingIssue.objects.create(team=self.team))

        response = self.client.patch(self._url(rule["id"]), data=payload, format="json")

        assert response.status_code == (400 if refused_attr else 204)
        assert refused_attr is None or response.json()["attr"] == refused_attr
        updated = self.client.get(self._url(rule["id"])).json()
        assert (updated["key"], updated["filters"], updated["version"], updated["question"]) == (
            rule["key"],
            rule["filters"],
            version,
            question,
        )
        assert ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(id=tag.id).exists()

    @parameterized.expand([("property", {"filters": ENTERPRISE_PLAN}), ("decision_model", GATEWAY_RULE)])
    def test_usage_events_carry_the_kind_of_the_rule(self, kind: str, fields: dict[str, Any]) -> None:
        with patch("posthog.event_usage.posthoganalytics.capture") as capture:
            rule = self.client.post(self._url(), data={"label": "Gateway", **fields}, format="json").json()
            self.client.patch(self._url(rule["id"]), data={"label": "Renamed"}, format="json")
            self.client.delete(self._url(rule["id"]))

        kinds = {
            call.kwargs["event"]: call.kwargs["properties"]["kind"]
            for call in capture.call_args_list
            if str(call.kwargs.get("event")).startswith("error_tracking_tag_rule_")
        }
        assert kinds == {
            "error_tracking_tag_rule_created": kind,
            "error_tracking_tag_rule_edited": kind,
            "error_tracking_tag_rule_deleted": kind,
        }

    def test_a_rule_color_shows_on_its_tag_until_cleared(self) -> None:
        created = self.client.post(
            self._url(), data={"label": "Enterprise", "filters": ENTERPRISE_PLAN, "color": "teal"}, format="json"
        ).json()
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        self._tag(created, issue)

        after_create = self._colors_shown(created, issue)
        self.client.patch(self._url(created["id"]), data={"label": "Big customer"}, format="json")
        after_label_edit = self._colors_shown(created, issue)
        self.client.patch(self._url(created["id"]), data={"color": None}, format="json")
        after_clear = self._colors_shown(created, issue)

        assert [after_create, after_label_edit, after_clear] == [
            ("teal", ["teal"], ["teal"]),
            ("teal", ["teal"], ["teal"]),
            (None, [None], [None]),
        ]

    def test_delete_removes_the_rule_and_only_its_tags(self) -> None:
        deleted, kept = self._create(), self._create("Checkout", CHECKOUT_PAGE)
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        self._tag(deleted, issue)
        kept_tag = self._tag(kept, issue)

        response = self.client.delete(self._url(deleted["id"]))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert [
            str(rule_id) for rule_id in ErrorTrackingIssueTagRule.objects.unscoped().values_list("id", flat=True)
        ] == [kept["id"]]
        assert list(ErrorTrackingIssueTag.objects.unscoped().values_list("id", flat=True)) == [kept_tag.id]

    @parameterized.expand(
        [
            ("of_all_rules", "property", MAX_ISSUE_TAG_RULES_PER_TEAM, {"filters": ENTERPRISE_PLAN}, 400),
            ("of_question_rules", "decision_model", MAX_JEV_RULES_PER_TEAM, STOCK_RULE, 400),
            (
                "of_question_rules_does_not_stop_a_property_rule",
                "decision_model",
                MAX_JEV_RULES_PER_TEAM,
                {"filters": ENTERPRISE_PLAN},
                201,
            ),
            ("of_question_rules_does_not_count_property_rules", "property", MAX_JEV_RULES_PER_TEAM, STOCK_RULE, 201),
        ]
    )
    def test_create_holds_a_project_to_its_rule_limits(
        self, _name: str, existing_kind: str, existing_count: int, fields: dict[str, Any], expected_status: int
    ) -> None:
        ErrorTrackingIssueTagRule.objects.for_team(self.team.id).bulk_create(
            [
                ErrorTrackingIssueTagRule(
                    team=self.team, label=f"Rule {index}", kind=existing_kind, filters={}, bytecode=[], order_key=0
                )
                for index in range(existing_count)
            ]
        )

        response = self.client.post(self._url(), data={"label": "One more", **fields}, format="json")

        assert response.status_code == expected_status, response.json()
        created_count = 1 if expected_status == status.HTTP_201_CREATED else 0
        assert ErrorTrackingIssueTagRule.objects.for_team(self.team.id).count() == existing_count + created_count

    @parameterized.expand(
        [("canonical", str), ("uppercase", str.upper), ("no_hyphens", lambda key: key.replace("-", ""))]
    )
    def test_reorder_sets_the_list_order(self, _name: str, key_form: Any) -> None:
        first, second = self._create(), self._create("Checkout", CHECKOUT_PAGE)

        reorder = self.client.patch(
            self._url("reorder"),
            data={"orders": {key_form(first["id"]): 1, key_form(second["id"]): 0}},
            format="json",
        )

        assert reorder.status_code == status.HTTP_204_NO_CONTENT
        assert [rule["id"] for rule in self.client.get(self._url()).json()["results"]] == [second["id"], first["id"]]

    @parameterized.expand(
        [
            ("order_key_above_the_column", {"order_key": 2**31}),
            ("order_key_below_the_column", {"order_key": -(2**31) - 1}),
            ("description_over_the_limit", {"description": "x" * 1001}),
        ]
    )
    def test_create_and_change_reject_a_value_the_rule_cannot_store(self, _name: str, value: dict[str, Any]) -> None:
        rule = self._create()

        create = self.client.post(
            self._url(), data={"label": "Far", "filters": ENTERPRISE_PLAN, **value}, format="json"
        )
        if "order_key" in value:
            change = self.client.patch(
                self._url("reorder"), data={"orders": {rule["id"]: value["order_key"]}}, format="json"
            )
        else:
            change = self.client.patch(self._url(rule["id"]), data=value, format="json")

        assert (create.status_code, change.status_code) == (status.HTTP_400_BAD_REQUEST, status.HTTP_400_BAD_REQUEST)
        stored = ErrorTrackingIssueTagRule.objects.for_team(self.team.id).get()
        assert (stored.order_key, stored.description) == (0, "")

    def test_a_member_cannot_see_or_change_a_rule_on_a_property_they_may_not_read(self) -> None:
        hidden = ErrorTrackingIssueTagRule.objects.for_team(self.team.id).create(
            team=self.team, label="Big order", filters=BIG_ORDER, bytecode=[], order_key=5
        )
        visible = self._create()
        self._restrict_for_the_user(
            ("revenue", PropertyDefinition.Type.EVENT), ("email", PropertyDefinition.Type.PERSON)
        )

        listed = [rule["id"] for rule in self.client.get(self._url()).json()["results"]]
        statuses = {
            "get": self.client.get(self._url(str(hidden.id))).status_code,
            "edit": self.client.patch(self._url(str(hidden.id)), data={"label": "Mine"}, format="json").status_code,
            "delete": self.client.delete(self._url(str(hidden.id))).status_code,
            "create": self.client.post(
                self._url(), data={"label": "Big order", "filters": BIG_ORDER}, format="json"
            ).status_code,
            "edit_into": self.client.patch(
                self._url(visible["id"]), data={"filters": BIG_ORDER}, format="json"
            ).status_code,
            "reorder": self.client.patch(
                self._url("reorder"), data={"orders": {str(hidden.id): 0}}, format="json"
            ).status_code,
            "create_untyped": self.client.post(
                self._url(), data={"label": "Pro plan", "filters": UNTYPED_PRO_PLAN}, format="json"
            ).status_code,
            "create_on_person_properties_in_set": self.client.post(
                self._url(),
                data={"label": "Acme", "filters": _event_filter("$set", "@acme.com", operator="icontains")},
                format="json",
            ).status_code,
        }

        assert listed == [visible["id"]]
        assert statuses == {
            "get": status.HTTP_404_NOT_FOUND,
            "edit": status.HTTP_404_NOT_FOUND,
            "delete": status.HTTP_404_NOT_FOUND,
            "create": status.HTTP_400_BAD_REQUEST,
            "edit_into": status.HTTP_400_BAD_REQUEST,
            "reorder": status.HTTP_204_NO_CONTENT,
            "create_untyped": status.HTTP_201_CREATED,
            "create_on_person_properties_in_set": status.HTTP_400_BAD_REQUEST,
        }
        rules = ErrorTrackingIssueTagRule.objects.for_team(self.team.id)
        assert {(rule.label, rule.order_key, rule.filters == BIG_ORDER) for rule in rules} == {
            ("Big order", 5, True),
            ("Enterprise", 0, False),
            ("Pro plan", 0, False),
        }
        assert rules.get(label="Pro plan").filters["values"][0]["values"][0]["type"] == "event"

    def test_a_member_who_may_not_read_what_the_decision_model_reads_cannot_see_or_create_a_question_rule(self) -> None:
        self._stored_question_rule()
        self._restrict_for_the_user(("$current_url", PropertyDefinition.Type.EVENT))

        listed = self.client.get(self._url()).json()["results"]
        created = self.client.post(self._url(), data={"label": "Stock", **STOCK_RULE}, format="json")

        assert listed == []
        assert (created.status_code, created.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, "question")
        assert ErrorTrackingIssueTagRule.objects.for_team(self.team.id).count() == 1

    def test_code_that_reads_a_question_rule_as_a_property_rule_tags_nothing(self) -> None:
        self._create_question_rule()
        rules = ErrorTrackingIssueTagRule.objects.for_team(self.team.id)
        # A release without rule kinds reads every rule row as a property rule.
        rules.update(kind=PROPERTY)
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        tagged = run_issue_taggers(self.team.id, issue.id, lambda team: GATEWAY_TIMEOUT_ON_CHECKOUT)
        swept = sweep_team_tag_rules(
            self.team.id, start=datetime(2026, 5, 1, tzinfo=UTC), end=datetime(2026, 5, 2, tzinfo=UTC), dry_run=True
        )

        rule = rules.get()
        assert [
            execute_bytecode(rule.bytecode, rule_globals(event)).result
            for event in (GATEWAY_TIMEOUT_ON_CHECKOUT, GATEWAY_TIMEOUT, {})
        ] == [False, False, False]
        assert tagged == (TaggerRun(source=Source.RULE),)
        assert (rule.disabled_data, ErrorTrackingIssueTag.objects.for_team(self.team.id).count()) == (None, 0)
        assert isinstance(swept, TeamTagRuleSweep)
        assert (swept.rules, swept.rules_skipped) == ((), 1)

    @parameterized.expand([(name,) for name in sorted(JEV_STATE_PROPERTIES)])
    def test_code_that_reads_a_question_rule_as_a_property_rule_hides_it_from_a_restricted_member(
        self, property_name: str
    ) -> None:
        self._create_question_rule()
        # A release without rule kinds reads every rule row as a property rule.
        ErrorTrackingIssueTagRule.objects.for_team(self.team.id).update(kind=PROPERTY)
        self._restrict_for_the_user((property_name, PropertyDefinition.Type.EVENT))

        assert self.client.get(self._url()).json()["results"] == []

    @parameterized.expand(
        [(method, target) for method in ("get", "patch", "delete") for target in ("another_project", "malformed_id")]
    )
    def test_a_rule_outside_the_project_is_not_found(self, method: str, target: str) -> None:
        other_team = self.create_team_with_organization(organization=self.organization)
        other_rule = self._stored_question_rule(other_team)
        rule_id = str(other_rule.id) if target == "another_project" else "not-a-uuid"

        response = getattr(self.client, method)(
            self._url(rule_id), data={"label": "Mine", "question": STOCK_QUESTION}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        stored = ErrorTrackingIssueTagRule.objects.unscoped().get(id=other_rule.id)
        assert (stored.label, stored.question) == ("Gateway", GATEWAY_QUESTION)

    @parameterized.expand(
        [
            ("list", "get", None, None),
            ("retrieve", "get", "rule", None),
            ("create", "post", None, {"label": "Enterprise", "filters": ENTERPRISE_PLAN}),
            ("create_question_rule", "post", None, {"label": "Gateway", **GATEWAY_RULE}),
            ("update", "patch", "rule", {"label": "Big customer"}),
            ("delete", "delete", "rule", None),
            ("reorder", "patch", "reorder", {"orders": {}}),
        ]
    )
    def test_reads_no_rules_while_issue_tags_are_off(
        self, _name: str, method: str, target: str | None, payload: dict[str, Any] | None
    ) -> None:
        rule = ErrorTrackingIssueTagRule.objects.for_team(self.team.id).create(
            team=self.team, label="Enterprise", filters=ENTERPRISE_PLAN, bytecode=[], order_key=0
        )
        url = {None: self._url(), "rule": self._url(str(rule.id)), "reorder": self._url("reorder")}[target]

        with (
            patch.object(team_flags, "feature_enabled_or_false", return_value=False),
            CaptureQueriesContext(connection) as queries,
        ):
            response = getattr(self.client, method)(url, data=payload, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["detail"] == "Issue tags are off for this project."
        assert not [query for query in queries if ErrorTrackingIssueTagRule._meta.db_table in query["sql"]]

    def _colors_shown(self, rule: dict[str, Any], issue: ErrorTrackingIssue) -> tuple[Any, list[Any], list[Any]]:
        issues_url = f"/api/projects/{self.team.id}/error_tracking/issues/"
        definitions = self.client.get(f"{issues_url}tag_definitions/").json()["results"]
        issue_tags = self.client.get(f"{issues_url}{issue.id}/").json()["tags"]
        return (
            self.client.get(self._url(rule["id"])).json()["color"],
            [definition["color"] for definition in definitions if definition["key"] == rule["key"]],
            [tag["color"] for tag in issue_tags],
        )

    def _restrict_for_the_user(self, *properties: tuple[str, PropertyDefinition.Type]) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        for name, property_type in properties:
            definition = PropertyDefinition.objects.create(team=self.team, name=name, type=property_type)
            upsert_property_access_control(
                team_id=self.team.id,
                created_by_id=self.user.id,
                input=UpsertPropertyAccessControlInput(
                    property_definition_id=str(definition.id),
                    access_level=PropertyAccessLevel.NONE,
                    organization_member_id=self.organization_membership.id,
                ),
            )

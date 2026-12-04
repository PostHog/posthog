from typing import cast

from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_field, extend_schema_serializer
from pydantic import BaseModel, ConfigDict
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import EventPropertyFilter, FilterLogicalOperator

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import action
from posthog.event_usage import report_user_action
from posthog.models.user import User

from products.error_tracking.backend.facade import (
    api as error_tracking_api,
    contracts,
)

ISSUE_TAGS_OFF = "Issue tags are off for this project."

KIND_HELP_TEXT = (
    "How the rule decides which issues get the tag. A `property` rule tags issues whose event properties match "
    "`filters`. A `decision_model` rule asks the decision model, an AI model that answers yes/no questions about an "
    "error. It reads the first exception of each new issue, and the issue gets the tag when its answer to `question` "
    "is yes. Existing issues are not checked. A rule keeps the kind it was created with."
)
FILTERS_HELP_TEXT = (
    "Property-group filters on event properties, for a `property` rule. They are checked against the first event of "
    "each new issue, and once a day against the events of the past day. A rule that filters on `$exception_list` is "
    "checked against the first event only. "
    "At least one filter is required. Person, cohort, HogQL and other filter types are rejected."
)
QUESTION_GUIDANCE = (
    'Ask what caused the error, for example "Did this error happen because a network request failed or timed '
    'out?". The decision model is rarely confident about how an error affects a person, so those questions tag few '
    "issues. The decision model reads the error type and message, the stack trace, the error level, the page URL "
    "without query parameters, the SDK, and whether the error was handled. It does not read custom properties or "
    "the person. To tag by those, use a `property` rule. When the decision model is not confident that the answer "
    "is yes, the issue gets no tag."
)
LABEL_HELP_TEXT = "Display name of the tag the rule applies to matching issues."
DESCRIPTION_HELP_TEXT = "What the tag means. Shown with the tag."
COLOR_HELP_TEXT = (
    "Color of the tag, from a fixed set of named colors. Null shows the tag in a color picked from its label."
)
# The bounds of the Postgres integer column that stores the order key.
ORDER_KEY_MIN, ORDER_KEY_MAX = -(2**31), 2**31 - 1


class ErrorTrackingIssueTagRuleFilterGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: FilterLogicalOperator
    values: list[EventPropertyFilter]


class ErrorTrackingIssueTagRuleFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: FilterLogicalOperator
    values: list[ErrorTrackingIssueTagRuleFilterGroup | EventPropertyFilter]


# The schema names only the filter types a rule can run, two levels deep as the filter editor writes them. The full
# property filter union is too large for some MCP clients, which drop a tool whose schema is above their size limit.
# Generated clients cannot express a model that refers to itself, so the schema does not describe deeper nesting.
@extend_schema_field(ErrorTrackingIssueTagRuleFilters)  # type: ignore[arg-type]
class ErrorTrackingIssueTagRuleFiltersField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "nullable": True,
        "properties": {
            "message": {"type": "string"},
            "issue": {"type": "object", "additionalProperties": True},
            "properties": {"type": "object", "additionalProperties": True},
        },
    }
)
class ErrorTrackingIssueTagRuleDisabledDataField(serializers.JSONField):
    pass


class ErrorTrackingIssueTagRuleSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique identifier of the tag rule.")
    key = serializers.CharField(
        read_only=True,
        help_text="Tag key that issues store for this rule's tag. Use it to filter issues by the tag, "
        "or to apply or remove the tag on one issue. It changes when an edit changes which properties the "
        "filters read.",
    )
    label = serializers.CharField(max_length=128, help_text=LABEL_HELP_TEXT)  # type: ignore[assignment]
    description = serializers.CharField(allow_blank=True, help_text=DESCRIPTION_HELP_TEXT)
    color = serializers.ChoiceField(choices=contracts.IssueTagColor.choices, allow_null=True, help_text=COLOR_HELP_TEXT)
    kind = serializers.ChoiceField(choices=contracts.IssueTagRuleKind.choices, read_only=True, help_text=KIND_HELP_TEXT)
    question = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="The yes/no question that a `decision_model` rule asks the decision model about each new issue. "
        "Empty for a `property` rule.",
    )
    filters = ErrorTrackingIssueTagRuleFiltersField(
        help_text=f"{FILTERS_HELP_TEXT} A `decision_model` rule has an empty filter group."
    )
    version = serializers.IntegerField(
        read_only=True, help_text="Starts at 1, and goes up by one each time the filters or the question change."
    )
    order_key = serializers.IntegerField(
        help_text="Position in the list of tag rules. Lower values come first. Every matching rule applies its "
        "tag, whatever its position."
    )
    disabled_data = ErrorTrackingIssueTagRuleDisabledDataField(
        read_only=True,
        allow_null=True,
        help_text="Why the rule was turned off after it failed on an event, or null when the rule is active. "
        "A turned-off rule tags no issues until its filters are saved again.",
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the rule was created.")
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the rule was last updated.")


@extend_schema_serializer(many=False)
class ErrorTrackingIssueTagRuleListResponseSerializer(serializers.Serializer):
    results = ErrorTrackingIssueTagRuleSerializer(many=True, help_text="Tag rules in ascending order key.")
    decision_model_rules = serializers.ChoiceField(
        choices=contracts.DecisionModelRuleAvailability.choices,
        help_text="Whether the project can create `decision_model` rules. `available` means it can. "
        "`ai_data_processing_not_approved` means it can after an organization admin approves AI data processing "
        "in organization settings. `unavailable` means it cannot.",
    )


class ErrorTrackingIssueTagRuleCreateRequestSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=128, help_text=LABEL_HELP_TEXT)  # type: ignore[assignment]
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=1000,
        help_text=f"{DESCRIPTION_HELP_TEXT} Defaults to empty.",
    )
    color = serializers.ChoiceField(
        choices=contracts.IssueTagColor.choices,
        required=False,
        allow_null=True,
        default=None,
        help_text=f"{COLOR_HELP_TEXT} Defaults to null.",
    )
    kind = serializers.ChoiceField(
        choices=contracts.IssueTagRuleKind.choices,
        required=False,
        default=contracts.IssueTagRuleKind.PROPERTY.value,
        help_text=f"{KIND_HELP_TEXT} Defaults to `property`.",
    )
    filters = ErrorTrackingIssueTagRuleFiltersField(
        required=False,
        help_text=f"{FILTERS_HELP_TEXT} Required for a `property` rule. A `decision_model` rule does not take filters.",
    )
    question = serializers.CharField(
        required=False,
        max_length=error_tracking_api.MAX_ISSUE_TAG_RULE_QUESTION_LENGTH,
        help_text="The yes/no question of a `decision_model` rule. Required for that kind. A `property` rule does "
        f"not take a question. {QUESTION_GUIDANCE}",
    )
    order_key = serializers.IntegerField(
        required=False,
        default=0,
        min_value=ORDER_KEY_MIN,
        max_value=ORDER_KEY_MAX,
        help_text="Position in the list of tag rules. Lower values come first. Defaults to 0.",
    )


class ErrorTrackingIssueTagRuleUpdateRequestSerializer(serializers.Serializer):
    label = serializers.CharField(  # type: ignore[assignment]
        required=False,
        max_length=128,
        help_text="Replacement display name for the tag. Omit to keep the existing label.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=1000,
        help_text="Replacement description. Omit to keep the existing description.",
    )
    color = serializers.ChoiceField(
        choices=contracts.IssueTagColor.choices,
        required=False,
        allow_null=True,
        help_text="Replacement color. Null switches to a color picked from the label. Omit to keep the existing color.",
    )
    filters = ErrorTrackingIssueTagRuleFiltersField(
        required=False,
        help_text="Replacement event property filters, with at least one filter. Omit to keep the existing filters. "
        "New filters apply to new issues, and once a day to other issues that had a matching event in the past day. "
        "Existing tags stay when the new filters read the same properties. "
        "When they read different properties, the rule gets a new key and loses its tags. "
        "A `decision_model` rule does not take filters.",
    )
    question = serializers.CharField(
        required=False,
        max_length=error_tracking_api.MAX_ISSUE_TAG_RULE_QUESTION_LENGTH,
        help_text="Replacement yes/no question for a `decision_model` rule. Omit to keep the existing question. "
        "A `property` rule does not take a question. A new question applies to new issues. Issues that already "
        f"have the tag keep it, and the rule keeps its key. {QUESTION_GUIDANCE}",
    )


class ErrorTrackingIssueTagRuleReorderRequestSerializer(serializers.Serializer):
    orders = serializers.DictField(
        child=serializers.IntegerField(min_value=ORDER_KEY_MIN, max_value=ORDER_KEY_MAX),
        help_text="Mapping from tag rule UUID to its new order key.",
    )


class ErrorTrackingIssueTagRuleViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "error_tracking"
    scope_object_write_actions = ["create", "update", "partial_update", "destroy", "reorder"]
    requires_resource_level_access = True
    serializer_class = ErrorTrackingIssueTagRuleSerializer
    pagination_class = None

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, error_tracking_api.IssueTagsDisabledError):
            exc = NotFound(ISSUE_TAGS_OFF)
        elif isinstance(exc, error_tracking_api.IssueTagRuleFiltersError):
            exc = ValidationError({"filters": str(exc)})
        elif isinstance(exc, error_tracking_api.IssueTagRuleQuestionError):
            exc = ValidationError({"question": str(exc)})
        elif isinstance(exc, error_tracking_api.IssueTagRuleLimitError):
            exc = ValidationError(str(exc))
        elif isinstance(exc, error_tracking_api.DecisionModelRulesUnavailableError):
            exc = ValidationError(str(exc), code="decision_model_rules_unavailable")
        elif isinstance(exc, error_tracking_api.AIDataProcessingNotApprovedError):
            exc = ValidationError(str(exc), code="ai_data_processing_not_approved")
        return super().handle_exception(exc)

    @extend_schema(responses={200: OpenApiResponse(response=ErrorTrackingIssueTagRuleListResponseSerializer)})
    def list(self, request: Request, *args, **kwargs) -> Response:
        rule_list = error_tracking_api.list_issue_tag_rules(self.team.id, self._user)
        return Response(ErrorTrackingIssueTagRuleListResponseSerializer(rule_list).data)

    def retrieve(self, request, *args, pk=None, **kwargs) -> Response:
        rule = error_tracking_api.get_issue_tag_rule(self.team.id, pk, self._user)
        if rule is None:
            raise NotFound()
        return Response(self.get_serializer(rule).data)

    @validated_request(
        request_serializer=ErrorTrackingIssueTagRuleCreateRequestSerializer,
        responses={201: OpenApiResponse(response=ErrorTrackingIssueTagRuleSerializer)},
    )
    def create(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        rule = error_tracking_api.create_issue_tag_rule(
            self.team.id,
            self._user,
            label=request.validated_data["label"],
            description=request.validated_data["description"],
            kind=contracts.IssueTagRuleKind(request.validated_data["kind"]),
            filters=request.validated_data.get("filters"),
            question=request.validated_data.get("question"),
            order_key=request.validated_data["order_key"],
            color=request.validated_data["color"],
        )
        self._report("error_tracking_tag_rule_created", request, rule.kind)
        return Response(self.get_serializer(rule).data, status=status.HTTP_201_CREATED)

    def _apply_rule_update(self, request: ValidatedRequest, pk: str) -> Response:
        rule = error_tracking_api.update_issue_tag_rule(
            self.team.id,
            pk,
            self._user,
            label=request.validated_data.get("label"),
            description=request.validated_data.get("description"),
            filters=request.validated_data.get("filters"),
            question=request.validated_data.get("question"),
            color=request.validated_data.get("color", error_tracking_api.UNCHANGED),
        )
        if rule is None:
            raise NotFound()
        self._report("error_tracking_tag_rule_edited", request, rule.kind)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(request_serializer=ErrorTrackingIssueTagRuleUpdateRequestSerializer, responses={204: None})
    def update(self, request: ValidatedRequest, *args, pk=None, **kwargs) -> Response:
        return self._apply_rule_update(request, pk)

    @validated_request(request_serializer=ErrorTrackingIssueTagRuleUpdateRequestSerializer, responses={204: None})
    def partial_update(self, request: ValidatedRequest, *args, pk=None, **kwargs) -> Response:
        return self._apply_rule_update(request, pk)

    def destroy(self, request: Request, *args, pk: str, **kwargs) -> Response:
        kind = error_tracking_api.delete_issue_tag_rule(self.team.id, pk, self._user)
        if kind is None:
            raise NotFound()
        self._report("error_tracking_tag_rule_deleted", request, kind)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(request_serializer=ErrorTrackingIssueTagRuleReorderRequestSerializer, responses={204: None})
    @action(methods=["PATCH"], detail=False)
    def reorder(self, request: ValidatedRequest, **kwargs) -> Response:
        error_tracking_api.reorder_issue_tag_rules(self.team.id, request.validated_data["orders"], self._user)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @property
    def _user(self) -> User:
        return cast(User, self.request.user)

    def _report(self, event: str, request: Request, kind: contracts.IssueTagRuleKind) -> None:
        report_user_action(
            self._user,
            event,
            {"kind": kind.value},
            team=self.team,
            organization=self.team.organization,
            request=request,
        )

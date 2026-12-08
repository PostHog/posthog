from typing import Any
from uuid import UUID, uuid5

from django.db import models

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.pagination import FacadeLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.oauth_provenance import get_oauth_access_token, is_sandbox_oauth_request
from posthog.permissions import PostHogFeatureFlagPermission, scopes_caller_lacks

from products.hogs.backend.facade import api
from products.hogs.backend.facade.contracts import (
    HogFactOrigin,
    HogGoalDirection,
    HogGoalPeriod,
    HogGoalProductEffect,
    HogGoalRole,
    HogReportNextStep,
    HogReportProductChange,
    HogReportStep,
)
from products.hogs.backend.presentation.replica_serializers import (
    HogChatEditSerializer,
    HogCommandReceiptSerializer,
    HogContextSourceSerializer,
    HogFactSerializer,
    HogGoalComparisonSerializer,
    HogGoalSerializer,
    HogGoalTrendSerializer,
    HogNeedResponseSerializer,
    HogNeedWithdrawSerializer,
    HogOpenRequestSerializer,
    HogPermissionGroupSerializer,
    HogProposalResponseSerializer,
    HogRuleSerializer,
    HogScoutSerializer,
    HogStopWorkSerializer,
)
from products.hogs.backend.presentation.scout_access import canonical_scout_access, show_scouts
from products.mcp_store.backend.facade.api import workflow_connector_catalog
from products.signals.backend.facade.source_scouts import cron_schedule_error
from products.tasks.backend.facade import agent_run_starts, contracts
from products.tasks.backend.facade.profiles import TaskRunOptionsError
from products.workflows.backend.facade.api import can_edit_workflows


class HogReportProductChangeSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=400, help_text="The product change and the condition where it applies.")
    effect = serializers.ChoiceField(choices=HogGoalProductEffect.choices, help_text="What the change should do.")
    basis_id = serializers.CharField(max_length=250, help_text="The ID of the report being reviewed.")


class HogReportNextStepSerializer(serializers.Serializer):
    next_step = serializers.ChoiceField(choices=HogReportStep.choices, help_text="Choose one follow-up to suggest.")
    text = serializers.CharField(
        required=False, max_length=200, help_text="For a question or a check, give one short sentence."
    )
    product_change = HogReportProductChangeSerializer(required=False, help_text="Use for a product change.")


class HogReportStepReceiptSerializer(serializers.Serializer):
    accepted = serializers.BooleanField(help_text="Whether the follow-up was accepted for this review.")


class HogsScoutCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    instructions = serializers.CharField(max_length=16000)
    connector_server_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=10,
        help_text="List IDs from the connection status list for services this watch needs. Each must be usable by watches.",
    )
    insight_short_id = serializers.CharField(
        required=False,
        max_length=12,
        help_text="Give the saved insight's short ID if this Scout checks one. Goals already check their own insights.",
    )
    cron = serializers.CharField(
        required=False,
        max_length=100,
        help_text="Optional five-field schedule in the project's timezone. Defaults to the native scout cadence.",
    )

    def validate_cron(self, value: str) -> str:
        if error := cron_schedule_error(value):
            raise serializers.ValidationError(error)
        return value


class HogsScoutStatusSerializer(serializers.Serializer):
    scout_id = serializers.UUIDField()
    enabled = serializers.BooleanField()


class HogsScoutSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    skill_name = serializers.CharField()
    enabled = serializers.BooleanField()


class HogsRoutineBindSerializer(serializers.Serializer):
    workflow_id = serializers.UUIDField(help_text="The ID of the PostHog workflow this topic should show as a routine.")
    name = serializers.CharField(
        max_length=100, help_text="A short name for the routine, shown in the topic's Routines."
    )
    trigger = serializers.CharField(
        max_length=200, help_text="When the routine runs, in plain words, for example 'Every day at 09:00 UTC'."
    )


class HogsContextKind(models.TextChoices):
    MISSION = "mission", "mission"
    GOAL = "goal", "goal"
    FACT = "fact", "fact"
    CONNECTOR = "connector", "connector"
    REPOSITORY_ACCESS = "repository_access", "repository access"
    POSTHOG_ACCESS = "posthog_access", "PostHog access"


class HogsContextAddSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=HogsContextKind.choices,
        help_text="Save context or ask the person for connector, repository, or PostHog access.",
    )
    origin = serializers.ChoiceField(
        choices=HogFactOrigin.choices,
        required=False,
        help_text="Required for a fact. Use owner_said for what the person just told you, or data for what you found.",
    )
    fact_only = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Use true only if the person just shared a fact and asked for nothing else.",
    )
    connector_server_id = serializers.UUIDField(
        required=False, help_text="For a connection request, give the service ID from the Hog's connection status list."
    )
    connector_for = serializers.ChoiceField(
        choices=["chat", "tasks", "watches", "routines"],
        required=False,
        default="chat",
        help_text="Where the connection is needed. Use watches or routines only for work that runs in the background.",
    )
    text = serializers.CharField(
        max_length=500,
        allow_blank=True,
        help_text=(
            "For a mission, name the area to own in one sentence of at most 120 characters. Save limits separately. "
            "For a goal, use one clause of at most 90 characters without numbers. For other kinds, enter the "
            "context sentence or GitHub repository as owner/repository. Leave it empty for a connection request. "
            "For PostHog access, use the write area ID."
        ),
    )
    source_url = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=1000,
        help_text=(
            "Fact only: the link to the evidence for the fact, such as the URL of the insight, experiment, "
            "recording or pull request you read it from."
        ),
    )
    source_label = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=120,
        help_text=(
            "Fact only: the name of the evidence, such as the insight name or a source the person named. "
            "A name without a URL is enough."
        ),
    )
    insight_short_id = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=12,
        help_text="Required for a goal. Find or create a saved insight and give its short ID.",
    )
    better_when = serializers.ChoiceField(
        choices=HogGoalDirection.choices,
        required=False,
        help_text="Required for a goal. Use up if a higher value is better or down if a lower value is better.",
    )
    role = serializers.ChoiceField(
        choices=HogGoalRole.choices, required=False, help_text="Required for a goal. Choose primary or secondary."
    )
    period = serializers.ChoiceField(
        choices=HogGoalPeriod.choices,
        required=False,
        help_text="Goal only: use day, week, or month if the person asked for it. Otherwise omit it.",
    )

    def validate(self, attrs: dict) -> dict:
        if attrs["kind"] != "connector" and not attrs["text"].strip():
            raise serializers.ValidationError({"text": "Enter the context to save."})
        if attrs["kind"] == "fact" and "origin" not in attrs:
            raise serializers.ValidationError("Choose owner_said or data for the fact’s origin.")
        if attrs["kind"] == "goal" and not attrs["insight_short_id"]:
            raise serializers.ValidationError("Choose a saved insight in this project.")
        return attrs


class HogsContextSerializer(serializers.Serializer):
    kind = serializers.CharField()
    id = serializers.UUIDField()
    text = serializers.CharField()


class HogsSourceAddSerializer(serializers.Serializer):
    connection = serializers.RegexField(
        r"^[a-z0-9][a-z0-9_-]{0,63}$",
        help_text=(
            "The service that holds the source, in lowercase: 'posthog', 'github', 'slack', 'linear', 'jira', "
            "'gitlab', or the MCP server name, such as 'notion' or 'sentry'."
        ),
    )
    kind = serializers.RegexField(
        r"^[a-z0-9][a-z0-9_-]{0,39}$",
        help_text=(
            "What the source is, in lowercase: 'dashboard', 'insight', 'flag', 'channel', 'repository', 'project', "
            "'page', 'database' or another short noun."
        ),
    )
    key = serializers.CharField(
        max_length=300,
        help_text="The ID the service uses for it, such as a channel ID, a project key or a page ID.",
    )
    label = serializers.CharField(max_length=200, help_text="The name a person sees, such as '#growth' or 'Pricing'.")


class HogsSourceSerializer(serializers.Serializer):
    connection = serializers.CharField(help_text="The service that holds the source.")
    kind = serializers.CharField(help_text="What the source is.")
    key = serializers.CharField(help_text="The ID the service uses for it.")
    label = serializers.CharField(help_text="The name a person sees.")


class HogsRoutineSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="The topic-local routine key.")
    name = serializers.CharField()
    trigger = serializers.CharField()
    workflow_id = serializers.UUIDField()


class HogsConversationBindingSerializer(serializers.Serializer):
    task_id = serializers.UUIDField()


REQUEST_ID_HELP = (
    "A stable ID for this {}, reused when retrying. Any text up to 200 characters, such as a UUID or a short "
    "name like 'signups-report-1'."
)


def request_id_field(subject: str) -> serializers.CharField:
    return serializers.CharField(max_length=200, help_text=REQUEST_ID_HELP.format(subject))


def request_key(topic_id: UUID, request_id: str) -> UUID:
    try:
        return UUID(request_id)
    except ValueError:
        return uuid5(topic_id, f"request:{request_id}")


class HogsTaskStartSerializer(serializers.Serializer):
    request_id = request_id_field("request")
    title = serializers.CharField(max_length=255, help_text="A short title for the task.")
    brief = serializers.CharField(max_length=16000, help_text="The independent work and expected result.")
    clone = serializers.ListField(
        child=serializers.RegexField(r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$", max_length=200),
        required=False,
        default=list,
        max_length=10,
        help_text=(
            "Linked GitHub repositories, as owner/name, to clone before the task starts. Name only the ones the "
            "task needs. The task can still clone any other linked repository itself."
        ),
    )


class HogsTaskStartStatus(models.TextChoices):
    STARTED = "started", "started"
    NEEDS_APPROVAL = "needs_approval", "needs_approval"
    BUDGET_USED = "budget_used", "budget used"


class HogsTaskStartOutcomeSerializer(serializers.Serializer):
    item_id = serializers.UUIDField(help_text="The created board item ID.")
    task_id = serializers.UUIDField(allow_null=True, help_text="The child task ID, or null while the task waits.")
    run_id = serializers.UUIDField(allow_null=True, help_text="The child run ID, or null while the task waits.")
    status = serializers.ChoiceField(
        choices=HogsTaskStartStatus.choices,
        help_text=(
            "started: the task runs now. needs_approval: the task waits in Needs you for the person's approval. "
            "budget_used: the task waits in Needs you because the weekly budget is used."
        ),
    )
    reason = serializers.CharField(required=False, help_text="Why the task could not start.")


class HogsTaskWaitSerializer(serializers.Serializer):
    request_id = request_id_field("wait")
    item_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        max_length=20,
        help_text="Up to 20 board item IDs to wait for.",
    )


class HogsTaskWaitResultSerializer(serializers.Serializer):
    status = serializers.CharField(
        help_text=(
            "The wait status: waiting, resumed or cancelled. needs_approval means some selected tasks wait for the "
            "person's approval and nothing was registered; item_ids then lists only those tasks."
        )
    )
    item_ids = serializers.ListField(child=serializers.UUIDField(), help_text="The selected board item IDs.")


class HogsFileReadSerializer(serializers.Serializer):
    path = serializers.CharField(
        max_length=1024, help_text="The file path in the Hog, as listed in the topic's context.files."
    )
    offset = serializers.IntegerField(
        required=False, default=0, min_value=0, help_text="Character offset to start reading from."
    )


class HogsFileTextSerializer(serializers.Serializer):
    path = serializers.CharField(help_text="The file path in the Hog.")
    revision = serializers.IntegerField(help_text="The file revision this text comes from.")
    text = serializers.CharField(help_text="Up to 16,000 characters of the file, starting at the offset.")
    next_offset = serializers.IntegerField(
        allow_null=True, help_text="Pass this as offset to read the next part. Null when the file ends here."
    )


class HogsFileWriteSerializer(serializers.Serializer):
    request_id = request_id_field("write")
    path = serializers.CharField(
        max_length=1024,
        help_text=(
            "Where to save the file in the Hog, as folder and file names separated by '/', such as "
            "'notes/summary.md'. A path that already exists gets a new revision with this text."
        ),
    )
    text = serializers.CharField(
        max_length=1_000_000,
        allow_blank=True,
        trim_whitespace=False,
        help_text="The full text of the file, up to 1,000,000 characters.",
    )


class HogsFileWrittenSerializer(serializers.Serializer):
    path = serializers.CharField(help_text="The saved file path.")
    revision = serializers.IntegerField(help_text="The revision this write created.")


def file_text(team_id: int, owner_id: int, topic_id: UUID, path: str, offset: int) -> dict[str, Any]:
    file = api.read_file(team_id, owner_id, topic_id, path, None)
    try:
        text = file.contents.decode()
    except UnicodeDecodeError:
        raise serializers.ValidationError("This file is not text. Open it from the Hog's files.")
    end = offset + 16000
    return {
        "path": path,
        "revision": file.revision,
        "text": text[offset:end],
        "next_offset": end if end < len(text) else None,
    }


class HogsTopicSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    title = serializers.CharField(max_length=255)
    mission = serializers.CharField(allow_blank=True)
    conversation_id = serializers.UUIDField(read_only=True, allow_null=True)
    created_at = serializers.DateTimeField(read_only=True)


class HogsOpenProposalSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the open proposal.")
    step = serializers.CharField(help_text="Change the Hog proposes.")


class HogsGoalStatusProposalSerializer(HogsOpenProposalSerializer):
    status = serializers.CharField(help_text="Current status of the proposal.")
    live_at = serializers.DateTimeField(allow_null=True, help_text="When the change went live.")
    pr_url = serializers.URLField(allow_null=True, help_text="Link to the pull request.")
    outcome_fact = serializers.CharField(allow_null=True, help_text="Saved fact describing the outcome.")


class HogsGoalStatusQuestionSerializer(serializers.Serializer):
    question = serializers.CharField(help_text="Question about this goal.")
    status = serializers.CharField(help_text="Current status of the question.")


class HogsGoalMeasurementSerializer(serializers.Serializer):
    at = serializers.DateTimeField(allow_null=True, help_text="When the outcome was measured.")
    comparison = HogGoalComparisonSerializer(allow_null=True, help_text="Periods measured before and after the change.")
    text = serializers.CharField(allow_blank=True, help_text="Summary of the measured outcome.")
    supersedes_finding = serializers.UUIDField(help_text="Finding this measurement replaces.")
    proposal_id = serializers.UUIDField(help_text="Proposal this measurement checks.")


class HogsGoalStatusSource(models.TextChoices):
    MEASUREMENT = "measurement"
    CHECK = "check"


class HogsGoalStatusSerializer(serializers.Serializer):
    goal = serializers.CharField(help_text="What the goal aims to improve or protect.")
    insight = serializers.CharField(allow_null=True, help_text="Name of the saved insight.")
    current = serializers.ChoiceField(choices=HogsGoalStatusSource.choices, help_text="Latest source of goal status.")
    last_check = HogGoalTrendSerializer(allow_null=True, help_text="Latest goal check.")
    last_measurement = HogsGoalMeasurementSerializer(allow_null=True, help_text="Latest measurement after a change.")
    proposals = HogsGoalStatusProposalSerializer(many=True, help_text="Recent proposals for the goal.")
    questions = HogsGoalStatusQuestionSerializer(many=True, help_text="Recent questions about the goal.")


class HogsLinkedRoutineSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="ID of the routine in this Hog.")
    name = serializers.CharField(help_text="Routine name.")
    backend = serializers.CharField(help_text="System that runs the routine.")
    external_id = serializers.CharField(help_text="ID of the routine in its system.")
    trigger = serializers.CharField(help_text="When the routine runs.")


class HogsGitHubContextSerializer(serializers.Serializer):
    connected = serializers.BooleanField(help_text="Whether the person has a GitHub connection.")
    unavailable = serializers.BooleanField(help_text="Whether GitHub repository lookup failed.")
    repositories = serializers.ListField(child=serializers.CharField(), help_text="Repositories the person can link.")


class HogsMcpServerState(models.TextChoices):
    NOT_ENABLED_IN_PROJECT = "not_enabled_in_project"
    NOT_CONNECTED = "not_connected"
    NEEDS_RECONNECT = "needs_reconnect"
    CONNECTED = "connected"


class HogsMcpServerSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID to use when requesting this service.")
    name = serializers.CharField(help_text="Service name.")
    state = serializers.ChoiceField(
        choices=HogsMcpServerState.choices,
        help_text="Connection status for this person and project.",
    )
    usable_by = serializers.ListField(
        child=serializers.CharField(),
        help_text="Where this Hog can use the connection: chat, tasks, watches, or routines.",
    )
    href = serializers.CharField(help_text="Link to the service connection settings.")


class HogsWorkflowMcpToolSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Exact name of the tool.")
    input_schema = serializers.JSONField(help_text="JSON Schema for the tool arguments.")
    status = serializers.CharField(help_text="Whether the workflow agent has approval to call this tool.")


class HogsWorkflowMcpServerSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Service name.")
    gateway_server_id = serializers.UUIDField(help_text="ID to use in the workflow step.")
    status = serializers.CharField(help_text="Whether the workflow agent can use the service.")
    tools = HogsWorkflowMcpToolSerializer(many=True, required=False, help_text="Available tools and their approvals.")


class HogsWorkflowMcpSerializer(serializers.Serializer):
    servers = HogsWorkflowMcpServerSerializer(many=True, help_text="Workflow access for the selected service.")


class HogsTopicContextSerializer(serializers.Serializer):
    goals = HogGoalSerializer(many=True, help_text="Goals saved for this Hog.")
    facts = HogFactSerializer(many=True, help_text="Facts saved for this Hog.")
    rules = HogRuleSerializer(many=True, help_text="Compatibility list of saved permissions.")
    permissions = HogPermissionGroupSerializer(
        many=True, help_text="Current permissions and the keys used to set them."
    )
    context_sources = HogContextSourceSerializer(many=True, help_text="Resources linked to this Hog.")
    mcp_servers = HogsMcpServerSerializer(many=True, help_text="External service connection status.")
    goal_status = HogsGoalStatusSerializer(many=True, help_text="Latest status for each goal.")
    open_proposals = HogsOpenProposalSerializer(many=True, help_text="Proposals waiting for a decision.")
    open_requests = HogOpenRequestSerializer(many=True, help_text="Requests waiting for the person, in queue order.")
    routines = HogsLinkedRoutineSerializer(many=True, help_text="Workflows linked to this Hog.")
    routine_results = serializers.ListField(
        child=serializers.CharField(), help_text="Paths to recent routine results, newest first."
    )
    files = serializers.ListField(child=serializers.CharField(), help_text="Paths to files saved in this Hog.")
    scouts = HogScoutSerializer(many=True, help_text="Watches and their recent reports.")
    github = HogsGitHubContextSerializer(required=False, help_text="Repositories available to the Hog conversation.")
    workflow_mcp = HogsWorkflowMcpSerializer(required=False, help_text="Workflow tools for the requested service.")
    routine_result = HogsFileTextSerializer(required=False, help_text="Text of the requested routine result.")


class HogsTopicDetailsSerializer(HogsTopicSerializer):
    context = HogsTopicContextSerializer(read_only=True)


class TopicViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "hogs"
    permission_classes = [IsAuthenticated, PostHogFeatureFlagPermission]
    posthog_feature_flag = "hogs"
    serializer_class = HogsTopicSerializer
    path_parameters = {"pk": UUID}
    records_have_object_access_rules = False

    def dangerously_get_required_scopes(self, request: Request, view: viewsets.ViewSet) -> list[str] | None:
        if self.action != "scout_status":
            return None
        if is_sandbox_oauth_request(request):
            return ["hogs_scout:write"]
        return ["hogs:write", "signal_scout:write"]

    def _conversation(self, request: Request) -> UUID | None:
        if is_sandbox_oauth_request(request):
            key = getattr(get_oauth_access_token(request), "sandbox_task_id", None)
            if key is None:
                raise PermissionDenied("The task credential must identify its task.")
            return key
        return None

    def _delegating_run(self, request: Request) -> contracts.SandboxRunStarter:
        task_id = self._conversation(request)
        token = get_oauth_access_token(request)
        starter = agent_run_starts.resolve_sandbox_run_starter(
            self.team_id,
            sandbox_task_id=task_id,
            token_id=getattr(token, "id", None),
            user_id=request.user.pk,
        )
        if starter == contracts.SandboxRunStartDenial.NO_ACTOR:
            raise PermissionDenied("Only the active Hog conversation can start follow-up tasks.")
        if starter == contracts.SandboxRunStartDenial.NESTED:
            raise PermissionDenied("A follow-up task cannot start another follow-up task.")
        return starter

    def list(self, request: Request, **kwargs: Any) -> Response:
        return FacadeLimitOffsetPagination().get_paginated_facade_response(
            request,
            self,
            lambda page: api.list_topics(self.team_id, request.user.pk, self._conversation(request), page),
            HogsTopicSerializer,
        )

    @extend_schema(
        responses=HogsTopicDetailsSerializer,
        parameters=[
            OpenApiParameter("result_path", str, description="Read a routine result file from this Hog."),
            OpenApiParameter("offset", int, description="Character offset in the requested routine result."),
            OpenApiParameter(
                "workflow_server_id",
                UUID,
                description="Include this workflow server's tools, argument schemas and workflow approval states.",
            ),
        ],
    )
    def retrieve(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        topic = api.read_topic(self.team_id, request.user.pk, pk, self._conversation(request))
        detail = dict(HogsTopicSerializer(topic).data)
        detail["context"] = api.topic_context(
            self.team_id, request.user.pk, pk, self._conversation(request), include_scouts=show_scouts(self)
        )
        path = request.query_params.get("result_path")
        server = request.query_params.get("workflow_server_id")
        if (
            not path
            and server
            and not scopes_caller_lacks(request, ["project:read", "hog_flow:read"])
            and can_edit_workflows(team_id=self.team_id, user_id=request.user.pk)
        ):
            selected = serializers.UUIDField().run_validation(server)
            if any(
                row["id"] == str(selected) and "routines" in row["usable_by"]
                for row in detail["context"]["mcp_servers"]
            ):
                detail["context"]["workflow_mcp"] = {
                    "servers": [
                        row
                        for row in workflow_connector_catalog(self.team_id, selected)["servers"]
                        if row["gateway_server_id"] == str(selected)
                    ]
                }
        if path:
            if not path.startswith("Routine results/"):
                raise serializers.ValidationError("Choose a routine result from this Hog.")
            offset = serializers.IntegerField(min_value=0).run_validation(request.query_params.get("offset", 0))
            detail["context"]["routine_result"] = file_text(self.team_id, request.user.pk, topic.id, path, offset)
        return Response(detail)

    def create(self, request: Request, **kwargs: Any) -> Response:
        if is_sandbox_oauth_request(request):
            raise PermissionDenied("Only a person can create a Hog.")
        data = HogsTopicSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        topic = api.create_topic(self.team_id, request.user.pk, **data.validated_data)
        return Response(HogsTopicSerializer(topic).data, status=201)

    @extend_schema(request=HogsConversationBindingSerializer, responses=HogsTopicSerializer)
    @action(methods=["post"], detail=True, required_scopes=["hogs:write", "task:read"])
    def conversation(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        if is_sandbox_oauth_request(request):
            raise PermissionDenied("Only a person can bind a task.")
        data = HogsConversationBindingSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        topic = api.bind_conversation(self.team_id, request.user.pk, pk, data.validated_data["task_id"])
        return Response(HogsTopicSerializer(topic).data)

    @extend_schema(
        operation_id="hogs_topics_report_next_step",
        request=HogReportNextStepSerializer,
        responses=HogReportStepReceiptSerializer,
    )
    @action(methods=["post"], detail=True, url_path="reports/next-step", required_scopes=["hogs:read"])
    def report_next_step(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        actor = self._delegating_run(request)
        payload = HogReportNextStepSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        change = data.get("product_change")
        step = HogReportNextStep(
            next_step=HogReportStep(data["next_step"]),
            text=data.get("text"),
            product_change=HogReportProductChange(
                text=change["text"], effect=HogGoalProductEffect(change["effect"]), basis_id=change["basis_id"]
            )
            if change is not None
            else None,
        )
        api.submit_report_next_step(self.team_id, request.user.pk, pk, actor, step)
        return Response(HogReportStepReceiptSerializer({"accepted": True}).data)

    @extend_schema(
        operation_id="hogs_topics_start_task", request=HogsTaskStartSerializer, responses=HogsTaskStartOutcomeSerializer
    )
    @action(methods=["post"], detail=True, url_path="tasks/start", required_scopes=["hogs_task:write"])
    def start_task(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        starter = self._delegating_run(request)
        payload = HogsTaskStartSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            result = api.spawn_child(
                team=self.team,
                user=request.user,
                parent_task_id=starter.parent_task_id,
                parent_run_id=starter.parent_run_id,
                topic_id=pk,
                request_id=request_key(pk, payload.validated_data["request_id"]),
                title=payload.validated_data["title"],
                instructions=payload.validated_data["brief"],
                clone=tuple(payload.validated_data["clone"]),
            )
        except TaskRunOptionsError as error:
            raise serializers.ValidationError(str(error)) from error
        return Response(HogsTaskStartOutcomeSerializer(result).data)

    @extend_schema(
        operation_id="hogs_topics_wait_tasks", request=HogsTaskWaitSerializer, responses=HogsTaskWaitResultSerializer
    )
    @action(methods=["post"], detail=True, url_path="tasks/wait", required_scopes=["hogs_task:write"])
    def wait_tasks(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        starter = self._delegating_run(request)
        payload = HogsTaskWaitSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        result = api.wait_for_children(
            team=self.team,
            user=request.user,
            parent_task_id=starter.parent_task_id,
            parent_run_id=starter.parent_run_id,
            topic_id=pk,
            request_id=request_key(pk, payload.validated_data["request_id"]),
            item_ids=payload.validated_data["item_ids"],
        )
        return Response(HogsTaskWaitResultSerializer(result).data)

    @extend_schema(
        operation_id="hogs_topics_create_scout",
        request=HogsScoutCreateSerializer,
        responses={200: HogsScoutSerializer, 201: HogsScoutSerializer},
    )
    @action(methods=["post"], detail=True, url_path="scouts", required_scopes=["hogs_scout:write"])
    def create_scout(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        task_id = self._conversation(request)
        if task_id is None or not canonical_scout_access(self):
            raise PermissionDenied("Create this scout from the Hog it belongs to in a project you can access.")
        payload = HogsScoutCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        scout, created = api.create_topic_scout(
            team=self.team,
            user=request.user,
            task_id=task_id,
            topic_id=pk,
            name=payload.validated_data["name"],
            instructions=payload.validated_data["instructions"],
            cron=payload.validated_data.get("cron"),
            request=request,
            insight_short_id=payload.validated_data.get("insight_short_id"),
            connector_server_ids=tuple(map(str, payload.validated_data.get("connector_server_ids", []))),
        )
        return Response(HogsScoutSerializer(scout).data, status=201 if created else 200)

    @extend_schema(
        operation_id="hogs_topics_set_scout_enabled", request=HogsScoutStatusSerializer, responses=HogsScoutSerializer
    )
    @action(methods=["post"], detail=True)
    def scout_status(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        return self._scout_status(request, pk, self._conversation(request))

    @extend_schema(
        operation_id="hogs_topics_set_scout_enabled_from_chat",
        request=HogsScoutStatusSerializer,
        responses=HogsScoutSerializer,
    )
    @action(methods=["post"], detail=True, url_path="scouts/status", required_scopes=["hogs_scout:write"])
    def scout_status_from_chat(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        task_id = self._conversation(request)
        if task_id is None:
            raise PermissionDenied("Use this tool from a Hogs run.")
        return self._scout_status(request, pk, task_id)

    def _scout_status(self, request: Request, pk: UUID, task_id: UUID | None) -> Response:
        if not canonical_scout_access(self):
            raise PermissionDenied("Manage this scout from the Hog it belongs to in a project you can access.")
        payload = HogsScoutStatusSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        scout = api.set_topic_scout_enabled(
            team=self.team,
            user=request.user,
            task_id=task_id,
            topic_id=pk,
            scout_id=payload.validated_data["scout_id"],
            enabled=payload.validated_data["enabled"],
            request=request,
        )
        return Response(HogsScoutSerializer(scout).data)

    @extend_schema(
        operation_id="hogs_topics_bind_routine", request=HogsRoutineBindSerializer, responses=HogsRoutineSerializer
    )
    @action(methods=["post"], detail=True, url_path="routines", required_scopes=["hogs_scout:write"])
    def bind_routine(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        task_id = self._conversation(request)
        if task_id is None or not canonical_scout_access(self):
            raise PermissionDenied("Link this routine from the Hog it belongs to in a project you can access.")
        payload = HogsRoutineBindSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        routine = api.bind_topic_routine(
            team=self.team,
            user=request.user,
            task_id=task_id,
            topic_id=pk,
            workflow_id=payload.validated_data["workflow_id"],
            name=payload.validated_data["name"],
            trigger=payload.validated_data["trigger"],
        )
        return Response(HogsRoutineSerializer(routine).data)

    @extend_schema(
        operation_id="hogs_topics_add_source", request=HogsSourceAddSerializer, responses=HogsSourceSerializer
    )
    @action(methods=["post"], detail=True, url_path="sources", required_scopes=["hogs_scout:write"])
    def add_source(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        task_id = self._conversation(request)
        if task_id is None:
            raise PermissionDenied("Add this from the Hog it belongs to.")
        payload = HogsSourceAddSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        source = api.add_topic_source(
            team=self.team, user=request.user, task_id=task_id, topic_id=pk, **payload.validated_data
        )
        return Response(HogsSourceSerializer(source).data)

    @extend_schema(
        operation_id="hogs_topics_add_context", request=HogsContextAddSerializer, responses=HogsContextSerializer
    )
    @action(methods=["post"], detail=True, url_path="context", required_scopes=["hogs_scout:write"])
    def add_context(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        task_id = self._conversation(request)
        if task_id is None:
            raise PermissionDenied("Add this from the Hog it belongs to.")
        payload = HogsContextAddSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        if data["kind"] == "goal" and scopes_caller_lacks(request, ["insight:read"]):
            raise PermissionDenied("You need permission to read the insight.")
        result = api.add_topic_context(
            team=self.team,
            user=request.user,
            task_id=task_id,
            topic_id=pk,
            kind=data["kind"],
            text=data["text"],
            insight_short_id=data["insight_short_id"],
            better_when=data.get("better_when"),
            role=data.get("role"),
            period=data.get("period"),
            effect="ask",
            action="",
            source_url=data["source_url"],
            source_label=data["source_label"],
            origin=data.get("origin", "data"),
            fact_only=data["fact_only"],
            connector_server_id=str(data["connector_server_id"]) if "connector_server_id" in data else None,
            connector_for=data["connector_for"],
            requesting_run_id=self._delegating_run(request).parent_run_id if data["kind"] == "posthog_access" else None,
            scout_request=self._scout_request(request) if data["kind"] == "goal" else None,
        )
        return Response(HogsContextSerializer(result).data)

    def _scout_request(self, request: Request) -> Request | None:
        if not scopes_caller_lacks(request, ["signal_scout:write", "llm_skill:write"]) and canonical_scout_access(self):
            return request
        return None

    @extend_schema(
        operation_id="hogs_topics_edit_in_chat", request=HogChatEditSerializer, responses=HogCommandReceiptSerializer
    )
    @action(methods=["post"], detail=True, url_path="context/edit", required_scopes=["hogs_scout:write"])
    def edit_in_chat(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        task_id = self._conversation(request)
        if task_id is None:
            raise PermissionDenied("Edit this from its Hog conversation.")
        payload = HogChatEditSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        if data["command"].get("kind") == "EditGoal" and scopes_caller_lacks(request, ["insight:read"]):
            raise PermissionDenied("You need permission to read the insight.")
        result = api.edit_topic_from_chat(
            team=self.team,
            user=request.user,
            task_id=task_id,
            topic_id=pk,
            request_id=data["request_id"],
            command=data["command"],
            scout_request=self._scout_request(request),
        )
        return Response(HogCommandReceiptSerializer(result).data)

    @extend_schema(
        operation_id="hogs_topics_respond_to_proposal",
        request=HogProposalResponseSerializer,
        responses=HogCommandReceiptSerializer,
    )
    @action(methods=["post"], detail=True, url_path="proposals/respond", required_scopes=["hogs_task:write"])
    def respond_to_proposal(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        starter = self._delegating_run(request)
        payload = HogProposalResponseSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        result = api.respond_to_proposal(
            team=self.team,
            user=request.user,
            topic_id=pk,
            parent_task_id=starter.parent_task_id,
            parent_run_id=starter.parent_run_id,
            **payload.validated_data,
        )
        return Response(HogCommandReceiptSerializer(result).data)

    @extend_schema(
        operation_id="hogs_topics_respond_to_need",
        request=HogNeedResponseSerializer,
        responses=HogCommandReceiptSerializer,
    )
    @action(methods=["post"], detail=True, url_path="needs/respond", required_scopes=["hogs_task:write"])
    def respond_to_need(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        starter = self._delegating_run(request)
        payload = HogNeedResponseSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        result = api.respond_to_need(
            team=self.team,
            user=request.user,
            topic_id=pk,
            parent_task_id=starter.parent_task_id,
            parent_run_id=starter.parent_run_id,
            **payload.validated_data,
        )
        return Response(HogCommandReceiptSerializer(result).data)

    @extend_schema(
        operation_id="hogs_topics_withdraw_need",
        request=HogNeedWithdrawSerializer,
        responses=HogCommandReceiptSerializer,
    )
    @action(methods=["post"], detail=True, url_path="needs/withdraw", required_scopes=["hogs_task:write"])
    def withdraw_need(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        starter = self._delegating_run(request)
        payload = HogNeedWithdrawSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        result = api.withdraw_need(
            team=self.team,
            user=request.user,
            topic_id=pk,
            parent_task_id=starter.parent_task_id,
            parent_run_id=starter.parent_run_id,
            **payload.validated_data,
        )
        return Response(HogCommandReceiptSerializer(result).data)

    @extend_schema(
        operation_id="hogs_topics_stop_work",
        request=HogStopWorkSerializer,
        responses=HogCommandReceiptSerializer,
    )
    @action(methods=["post"], detail=True, url_path="work/stop", required_scopes=["hogs_task:write"])
    def stop_work(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        starter = self._delegating_run(request)
        payload = HogStopWorkSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        result = api.stop_work_from_chat(
            team=self.team,
            user=request.user,
            topic_id=pk,
            parent_task_id=starter.parent_task_id,
            parent_run_id=starter.parent_run_id,
            **payload.validated_data,
        )
        return Response(HogCommandReceiptSerializer(result).data)

    @extend_schema(
        operation_id="hogs_topics_read_file", parameters=[HogsFileReadSerializer], responses=HogsFileTextSerializer
    )
    @action(methods=["get"], detail=True, url_path="files", required_scopes=["hogs:read"])
    def read_file(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        query = HogsFileReadSerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        api.read_topic(self.team_id, request.user.pk, pk, self._conversation(request))
        text = file_text(
            self.team_id, request.user.pk, pk, query.validated_data["path"], query.validated_data["offset"]
        )
        return Response(HogsFileTextSerializer(text).data)

    @extend_schema(
        operation_id="hogs_topics_write_file", request=HogsFileWriteSerializer, responses=HogsFileWrittenSerializer
    )
    @action(methods=["post"], detail=True, url_path="files/write", required_scopes=["hogs_scout:write"])
    def write_file(self, request: Request, pk: UUID, **kwargs: Any) -> Response:
        task_id = self._conversation(request)
        if task_id is None:
            raise PermissionDenied("Save this from the Hog it belongs to.")
        payload = HogsFileWriteSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        file = api.write_topic_file(
            team=self.team,
            user=request.user,
            task_id=task_id,
            topic_id=pk,
            request_id=payload.validated_data["request_id"],
            path=payload.validated_data["path"],
            text=payload.validated_data["text"],
        )
        return Response(
            HogsFileWrittenSerializer({"path": payload.validated_data["path"], "revision": file.revision}).data
        )

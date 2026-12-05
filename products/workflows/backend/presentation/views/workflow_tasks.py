import uuid
from typing import Any, cast

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.auth import InternalAPIUser
from posthog.models.team.team import Team

from products.tasks.backend.facade.workflow_tasks import (
    MAX_ATTACHED_SKILLS,
    OUTPUT_FIELD_TYPES,
    WorkflowTaskAICreditsExhausted,
    WorkflowTaskConnectorsInvalid,
    WorkflowTaskLimitExceeded,
    WorkflowTaskOriginKeyConflict,
    WorkflowTaskOutputFieldsInvalid,
    WorkflowTaskOwnerIneligible,
    WorkflowTaskRateCapped,
    WorkflowTaskRateLimits,
    WorkflowTaskSandboxEnvironmentInvalid,
    WorkflowTaskSlackContext,
    WorkflowTaskTeamRateCapped,
    WorkflowTaskUsageLimited,
    build_output_schema,
    create_workflow_task,
)
from products.workflows.backend.facade.api import (
    WorkflowNotFound,
    get_workflow_owner_id,
    get_workflow_task_daily_limits,
)
from products.workflows.backend.facade.service_jwt import TASKS_CREATE_PURPOSE
from products.workflows.backend.presentation.views.hog_flow import REPOSITORY_SHAPE
from products.workflows.backend.presentation.views.workflow_step_auth import WorkflowStepJWTAuthentication

logger = structlog.get_logger(__name__)


class WorkflowTasksJWTAuthentication(WorkflowStepJWTAuthentication):
    purpose = TASKS_CREATE_PURPOSE


class WorkflowTaskSlackContextSerializer(serializers.Serializer):
    integration_id = serializers.IntegerField(
        help_text="PostHog Slack integration that received the triggering message."
    )
    channel = serializers.CharField(max_length=64, help_text="Slack channel ID of the triggering message.")
    thread_ts = serializers.CharField(max_length=64, help_text="Slack thread timestamp the task replies under.")
    message_ts = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        help_text="Timestamp of the triggering message itself. Differs from thread_ts when a reply started the run.",
    )
    slack_user_id = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        help_text="Slack user who posted the triggering message. Empty when a bot posted it.",
    )
    slack_team_id = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        help_text="Slack workspace ID, the fallback for resolving the integration when the stamped ID is stale.",
    )
    is_ext_shared_channel = serializers.BooleanField(
        required=False,
        help_text="Whether the channel is shared with another Slack workspace. Such a channel needs an approval on file before the task replies in it.",
    )


class WorkflowTaskCreateSerializer(serializers.Serializer):
    prompt = serializers.CharField(help_text="Instructions for the agent.")
    event = serializers.DictField(
        required=False,
        help_text="The event that triggered the workflow run. Rendered into the agent's prompt as data.",
    )
    slack_context = WorkflowTaskSlackContextSerializer(
        required=False,
        help_text="Slack thread that triggered the workflow. The task posts its updates there.",
    )
    title = serializers.CharField(
        max_length=255, required=False, allow_blank=True, help_text="Task title. Derived from the prompt when omitted."
    )
    repository = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text="Deprecated: use `repositories`. One GitHub repository as organization/repo.",
    )
    repositories = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=20,
        help_text="GitHub repositories the agent can work in, each as organization/repo. Omit for a task with no code access.",
    )
    channel = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        help_text=(
            "Space the task is filed into, as its id, optionally followed by '|' and the space name. "
            "A space the workflow owner cannot see, or one that no longer exists, files the task in no space "
            "rather than failing the create."
        ),
    )
    model = serializers.CharField(
        max_length=128, required=False, allow_blank=True, help_text="Model ID from the task model catalogue."
    )
    reasoning_effort = serializers.CharField(
        max_length=32, required=False, allow_blank=True, help_text="Reasoning effort the chosen model supports."
    )
    connectors = serializers.ListField(
        child=serializers.CharField(max_length=64),
        required=False,
        help_text="MCP gateway server IDs the run may mount. Each must be a server shared with everyone in the project.",
    )
    sandbox_environment = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "Cloud environment whose network access the agent's sandbox gets. It must be shared with the "
            "whole project and hold no environment variables. Omit to allow only PostHog and trusted package sources."
        ),
    )
    skills = serializers.ListField(
        child=serializers.CharField(max_length=64),
        required=False,
        max_length=MAX_ATTACHED_SKILLS,
        help_text=(
            "Skills store skill names to name in the agent's prompt. Each resolves to its latest version when the "
            "task is created, and the agent reads a body with skill-get over MCP. A name that no longer resolves "
            "is skipped rather than failing the create."
        ),
    )
    posthog_mcp_scopes = serializers.ChoiceField(
        choices=["read_only", "full"],
        default="read_only",
        help_text="What the PostHog MCP inside the sandbox may do.",
    )
    max_parallel_tasks = serializers.IntegerField(
        min_value=1,
        max_value=100,
        default=5,
        help_text="Reject the create while this workflow already has this many runs in flight.",
    )
    idempotency_key = serializers.CharField(
        max_length=128,
        required=False,
        help_text="Stable key for this invocation. A retried request with the same key returns the existing task.",
    )
    output_fields = serializers.DictField(
        child=serializers.ChoiceField(choices=OUTPUT_FIELD_TYPES),
        required=False,
        allow_null=True,
        help_text=(
            "Fields the agent must return, as {name: string|number|boolean|json}. They come back on the step "
            "result as `output.<name>`; text fields are cut at 1500 characters, and a json field holds an "
            "object or a list."
        ),
    )
    output_field_descriptions = serializers.DictField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=True),
        required=False,
        allow_null=True,
        help_text=(
            "What the agent should put in each output field, as {name: description}. Shown to the agent, "
            "cut at 500 characters."
        ),
    )

    def validate_repository(self, value: str) -> str:
        if value and not REPOSITORY_SHAPE.fullmatch(value):
            raise serializers.ValidationError("Repository must be an organization/repo name.")
        return value

    def validate_repositories(self, value: list[str]) -> list[str]:
        repositories = [self.validate_repository(repository).lower() for repository in value]
        if len(set(repositories)) != len(repositories):
            raise serializers.ValidationError("Repositories must be unique.")
        return repositories

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        descriptions = attrs.pop("output_field_descriptions", None)
        if attrs.get("output_fields") is not None:
            try:
                attrs["output_fields"] = build_output_schema(attrs["output_fields"], descriptions)
            except WorkflowTaskOutputFieldsInvalid as exc:
                raise serializers.ValidationError({"output_fields": str(exc)})
        return attrs


class WorkflowTaskResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Task ID.")
    run_id = serializers.UUIDField(allow_null=True, help_text="Run started for the task.")


class WorkflowTaskRejectedSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Why the task was not created.")


class WorkflowTaskViewSet(viewsets.GenericViewSet):
    """Create AI tasks from a workflow's "Create AI task" action. Authenticated by a scoped
    service JWT minted by the plugin server, never by a user credential."""

    authentication_classes = [WorkflowTasksJWTAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowTaskCreateSerializer

    @extend_schema(
        request=WorkflowTaskCreateSerializer,
        responses={
            201: WorkflowTaskResponseSerializer,
            200: OpenApiResponse(
                response=WorkflowTaskResponseSerializer,
                description="The idempotency key was already used; this is the task it created",
            ),
            409: OpenApiResponse(
                response=WorkflowTaskRejectedSerializer,
                description=(
                    "The task was not created: the workflow is at its in-flight or daily limit, "
                    "the project is at its daily limit of workflow-created tasks, "
                    "the owner is over the AI usage limit, or the idempotency key belongs to another workflow"
                ),
            ),
            422: OpenApiResponse(
                response=WorkflowTaskRejectedSerializer,
                description="The workflow no longer exists or has no usable owner",
            ),
        },
        summary="Create an AI task from a workflow",
    )
    def create(self, request: Request, **kwargs: Any) -> Response:
        # Both from the verified token, not the URL or body.
        user = cast(InternalAPIUser, request.user)
        team_id = cast(int, user.current_team_id)
        hog_flow_id = cast(uuid.UUID, request.auth)

        serializer = WorkflowTaskCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        owner_id = _resolve_workflow_owner(team_id, hog_flow_id)
        if owner_id is None:
            return _rejected("Workflow has no owner who can run tasks.", status.HTTP_422_UNPROCESSABLE_ENTITY)

        daily_limits = get_workflow_task_daily_limits(team_id=team_id)
        rate_limits = WorkflowTaskRateLimits(per_workflow=daily_limits.per_workflow, per_team=daily_limits.per_team)

        try:
            result = create_workflow_task(
                team=Team.objects.get(id=team_id),
                hog_flow_id=hog_flow_id,
                owner_id=owner_id,
                prompt=data["prompt"].strip(),
                title=data.get("title"),
                channel_ref=data.get("channel") or None,
                repositories=data.get("repositories") or ([data["repository"]] if data.get("repository") else None),
                model=data.get("model") or None,
                reasoning_effort=data.get("reasoning_effort") or None,
                connector_ids=data.get("connectors"),
                skill_names=data.get("skills"),
                posthog_mcp_scopes=data["posthog_mcp_scopes"],
                max_parallel_tasks=data["max_parallel_tasks"],
                origin_key=data.get("idempotency_key"),
                event=data.get("event"),
                slack_context=(
                    WorkflowTaskSlackContext(**data["slack_context"]) if data.get("slack_context") else None
                ),
                rate_limits=rate_limits,
                output_schema=data.get("output_fields"),
                sandbox_environment_id=str(data["sandbox_environment"]) if data.get("sandbox_environment") else None,
            )
        except WorkflowTaskSandboxEnvironmentInvalid as error:
            raise serializers.ValidationError({"sandbox_environment": str(error)})
        except WorkflowTaskConnectorsInvalid as error:
            raise serializers.ValidationError(
                {"connectors": f"MCP server(s) not shared with the project or disabled: {error.invalid_ids}"}
            )
        except WorkflowTaskOwnerIneligible:
            return _rejected("Workflow has no owner who can run tasks.", status.HTTP_422_UNPROCESSABLE_ENTITY)
        except WorkflowTaskOriginKeyConflict:
            return _rejected("Idempotency key is already used by another workflow.", status.HTTP_409_CONFLICT)
        except WorkflowTaskLimitExceeded as error:
            logger.info(
                "workflow_task_create_throttled",
                team_id=team_id,
                hog_flow_id=str(hog_flow_id),
                in_flight=error.in_flight,
            )
            return _rejected(
                f"Workflow already has {error.in_flight} tasks in flight (limit {error.limit}).",
                status.HTTP_409_CONFLICT,
            )
        except WorkflowTaskRateCapped as error:
            logger.info(
                "workflow_task_create_rate_capped",
                team_id=team_id,
                hog_flow_id=str(hog_flow_id),
                cap=error.cap,
            )
            detail = (
                "Task creation is paused for this workflow. "
                "The event was skipped. Raise the daily limit in project settings to resume it."
                if error.cap == 0
                else f"This workflow reached its daily limit of {error.cap} tasks. "
                "The event was skipped. Task creation resumes automatically within 24 hours."
            )
            return _rejected(detail, status.HTTP_409_CONFLICT)
        except WorkflowTaskTeamRateCapped as error:
            logger.info(
                "workflow_task_create_team_rate_capped",
                team_id=team_id,
                hog_flow_id=str(hog_flow_id),
                cap=error.cap,
            )
            detail = (
                "Task creation from workflows is paused for this project. "
                "The event was skipped. Raise the daily limit in project settings to resume it."
                if error.cap == 0
                else f"This project reached its daily limit of {error.cap} tasks created by workflows. "
                "The event was skipped. Task creation resumes automatically within 24 hours."
            )
            return _rejected(detail, status.HTTP_409_CONFLICT)
        except WorkflowTaskUsageLimited:
            logger.info(
                "workflow_task_create_usage_limited",
                team_id=team_id,
                hog_flow_id=str(hog_flow_id),
            )
            return _rejected(
                "The workflow owner is over the AI usage limit, so no task was created. "
                "Task creation resumes when the limit resets.",
                status.HTTP_409_CONFLICT,
            )
        except WorkflowTaskAICreditsExhausted:
            logger.info(
                "workflow_task_create_ai_credits_exhausted",
                team_id=team_id,
                hog_flow_id=str(hog_flow_id),
            )
            return _rejected(
                "This project has used its monthly PostHog AI credits, so no task was created. "
                "Raise the AI credit limit in billing settings, or wait for the next billing period.",
                status.HTTP_409_CONFLICT,
            )

        return Response(
            WorkflowTaskResponseSerializer({"id": result.task_id, "run_id": result.run_id}).data,
            status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
        )


def _rejected(detail: str, http_status: int) -> Response:
    return Response(WorkflowTaskRejectedSerializer({"detail": detail}).data, status=http_status)


def _resolve_workflow_owner(team_id: int, hog_flow_id: uuid.UUID) -> int | None:
    """The workflow's creator, who the run executes as. Read from the row rather than the
    request so a token can never assert a different user. Eligibility (active account,
    current project access) is enforced in-transaction by the tasks service."""
    try:
        return get_workflow_owner_id(team_id=team_id, workflow_id=hog_flow_id)
    except WorkflowNotFound:
        return None

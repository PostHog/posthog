from typing import Any

from django.conf import settings

import structlog
import posthoganalytics
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers, viewsets
from rest_framework.exceptions import ValidationError

from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.egress.limiter.policies import Priority
from posthog.event_usage import groups
from posthog.integrations import IntegrationKind, IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.integrations.fields import IntegrationReferenceField
from posthog.models.integration import GitHubIntegration, GitLabIntegration, JiraIntegration, LinearIntegration

from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.models.session_recording_external_reference import (
    SessionRecordingExternalReference,
)

logger = structlog.get_logger(__name__)


_EXTERNAL_ISSUE_INTEGRATIONS = IntegrationManager.kinds(
    IntegrationKind.LINEAR, IntegrationKind.GITHUB, IntegrationKind.GITLAB, IntegrationKind.JIRA, auth_types="any"
)


class SessionRecordingExternalReferenceIntegrationSerializer(serializers.Serializer):
    """Read-only serializer for Integration info embedded in external references"""

    id = serializers.IntegerField(read_only=True)
    kind = serializers.CharField(read_only=True, help_text="The provider of the integration, for example 'github'.")
    display_name = serializers.CharField(read_only=True)


@extend_schema_serializer(component_name="SessionRecordingExternalRef")
class SessionRecordingExternalReferenceSerializer(serializers.ModelSerializer):
    """
    Serializer for linking session recordings to external issue trackers.
    Reuses error tracking's integration infrastructure
    """

    config = serializers.JSONField(write_only=True)
    session_recording_id = serializers.CharField(write_only=True)
    integration = serializers.SerializerMethodField()
    integration_id = IntegrationReferenceField(
        kinds=[
            IntegrationKind.LINEAR,
            IntegrationKind.GITHUB,
            IntegrationKind.GITLAB,
            IntegrationKind.JIRA,
        ],
        write_only=True,
        source="integration",
    )
    external_url = serializers.SerializerMethodField()
    title = serializers.SerializerMethodField()
    issue_id = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField(required=False)

    class Meta:
        model = SessionRecordingExternalReference
        fields = [
            "id",
            "integration",
            "integration_id",
            "config",
            "session_recording_id",
            "external_url",
            "title",
            "issue_id",
            "metadata",
        ]
        read_only_fields = ["external_url", "title", "issue_id", "metadata"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._integration_cache: dict[int, IntegrationRecord | None] = {}

    def _get_integration(self, reference: SessionRecordingExternalReference) -> IntegrationRecord | None:
        cache = self._integration_cache
        if reference.integration_id not in cache:
            try:
                cache[reference.integration_id] = _EXTERNAL_ISSUE_INTEGRATIONS.get(
                    self.context["get_team"]().id, reference.integration_id
                )
            except IntegrationNotFound:
                cache[reference.integration_id] = None
        return cache[reference.integration_id]

    @extend_schema_field(SessionRecordingExternalReferenceIntegrationSerializer(allow_null=True))
    def get_integration(self, reference: SessionRecordingExternalReference) -> dict[str, Any] | None:
        integration = self._get_integration(reference)
        if integration is None:
            return None
        return SessionRecordingExternalReferenceIntegrationSerializer(integration).data

    def get_external_url(self, reference: SessionRecordingExternalReference) -> str:
        external_context = self._get_external_context(reference)
        integration = self._get_integration(reference)
        if integration is None:
            return ""

        if integration.kind == IntegrationKind.LINEAR:
            url_key = LinearIntegration(integration).url_key()
            return f"https://linear.app/{url_key}/issue/{external_context['id']}"
        elif integration.kind == IntegrationKind.GITHUB:
            org = GitHubIntegration(
                integration, source="replay_external_references", priority=Priority.NORMAL
            ).organization()
            repository = external_context.get("repository", "")
            issue_number = external_context.get("id", "").lstrip("#")
            return f"https://github.com/{org}/{repository}/issues/{issue_number}"
        elif integration.kind == IntegrationKind.GITLAB:
            gitlab = GitLabIntegration(integration)
            issue_id = external_context.get("issue_id", "")
            return f"{gitlab.hostname}/{gitlab.project_path}/-/issues/{issue_id}" if issue_id else ""
        elif integration.kind == IntegrationKind.JIRA:
            site_url = JiraIntegration(integration).site_url()
            issue_key = external_context.get("id", "")
            return f"{site_url}/browse/{issue_key}"
        else:
            return ""

    def _get_external_context(self, reference: SessionRecordingExternalReference) -> dict[str, str]:
        return reference.external_context or {}

    def get_title(self, reference: SessionRecordingExternalReference) -> str:
        return self._get_external_context(reference).get("title", "")

    def get_issue_id(self, reference: SessionRecordingExternalReference) -> str:
        """Get the external issue ID (e.g., POST-123) from the issue tracker"""
        return self._get_external_context(reference).get("id", "")

    def get_metadata(self, reference: SessionRecordingExternalReference) -> dict[str, str]:
        """Get provider-specific metadata (e.g. repository for GitHub, project for Jira)"""
        external_context = self._get_external_context(reference)

        integration = self._get_integration(reference)
        if integration is None:
            return {}

        if integration.kind == IntegrationKind.GITHUB:
            return {"repository": external_context.get("repository", "")}
        elif integration.kind == IntegrationKind.JIRA:
            return {"project": external_context.get("project", "")}

        return {}

    def validate(self, data):
        """Ensure both session recording and integration belong to the same team"""
        team = self.context["get_team"]()
        integration = data["integration"]
        session_recording_id = data.get("session_recording_id")

        # recordings are created lazily
        session_recording, _ = SessionRecording.objects.get_or_create(
            session_id=session_recording_id,
            team=team,
        )

        data["session_recording"] = session_recording

        if integration.team_id != team.id:
            raise serializers.ValidationError("Integration does not belong to this team.")

        return data

    def _build_recording_url(self, team_id: int, session_id: str, config: dict[str, Any]) -> str:
        """Build session recording URL with optional timestamp"""
        recording_url = f"{settings.SITE_URL}/project/{team_id}/replay/{session_id}"

        if "timestamp" in config:
            timestamp_seconds = int(config.get("timestamp", 0))
            minutes = timestamp_seconds // 60
            seconds = timestamp_seconds % 60
            recording_url += f"?t={minutes}m{seconds}s"

        return recording_url

    def create(self, validated_data) -> SessionRecordingExternalReference:
        """
        Create external reference by calling provider-specific integration to create the issue.
        Auto-appends session recording URL (with timestamp) to the issue description.
        """
        team = self.context["get_team"]()
        session_recording: SessionRecording = validated_data.get("session_recording")
        integration: IntegrationRecord = validated_data.get("integration")
        config: dict[str, Any] = validated_data.get("config")

        recording_url = self._build_recording_url(team.pk, session_recording.session_id, config)

        if integration.kind == IntegrationKind.LINEAR:
            title = config.get("title", "")
            config["description"] = f"{config.get('description', '')}\n\nPostHog recording: {recording_url}"
            external_context = LinearIntegration(integration).create_issue(recording_url, config)
            external_context["title"] = title
        elif integration.kind == IntegrationKind.GITHUB:
            title = config.get("title", "")
            config["body"] = f"{config.get('body', '')}\n\n**PostHog recording:** {recording_url}"
            response = GitHubIntegration(
                integration, source="replay_external_references", priority=Priority.CRITICAL
            ).create_issue(config)
            external_context = {
                "id": f"#{response.get('number', '')}",
                "title": title,
                "repository": response.get("repository", ""),
            }
        elif integration.kind == IntegrationKind.GITLAB:
            title = config.get("title", "")
            config["body"] = f"{config.get('body', '')}\n\n**PostHog recording:** {recording_url}"
            response = GitLabIntegration(integration).create_issue(config)
            if not response.get("issue_id"):
                raise ValidationError("Failed to create GitLab issue")
            external_context = {
                "id": f"#{response.get('issue_id', '')}",
                "title": title,
                "issue_id": response.get("issue_id", ""),
            }
        elif integration.kind == IntegrationKind.JIRA:
            title = config.get("title", "")
            project_key = config.get("project_key", "")
            config["description"] = f"{config.get('description', '')}\n\nPostHog recording: {recording_url}"
            response = JiraIntegration(integration).create_issue(config)
            external_context = {
                "id": response.get("key", ""),
                "title": title,
                "project": project_key,
            }
        else:
            raise ValidationError(f"Integration kind '{integration.kind}' not supported")

        instance = SessionRecordingExternalReference.objects.create(
            session_recording=session_recording,
            integration_id=integration.id,
            external_context=external_context,
        )

        posthoganalytics.capture(
            distinct_id=str(team.pk),
            event="session_replay_external_issue_created",
            groups=groups(team.organization, team),
            properties={
                "session_recording_id": session_recording.session_id,
                "integration_kind": integration.kind,
            },
        )

        return instance


class SessionRecordingExternalReferenceViewSet(TeamAndOrgViewSetMixin, ForbidDestroyModel, viewsets.ModelViewSet):
    """
    ViewSet for managing external references to session recordings.
    Supports creating issues in Linear, GitHub, and Gitlab from session replays.
    """

    scope_object = "INTERNAL"
    queryset = SessionRecordingExternalReference.objects.all()
    serializer_class = SessionRecordingExternalReferenceSerializer

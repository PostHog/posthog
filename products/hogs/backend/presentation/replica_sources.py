from rest_framework import serializers
from rest_framework_dataclasses.serializers import DataclassSerializer

from products.hogs.backend.facade.contracts import (
    RoutineDetails,
    ServerSearch,
    SourceCandidate,
    SourceProvider,
    SourceServer,
)


class HogSourceSearchQuerySerializer(serializers.Serializer):
    q = serializers.CharField(
        max_length=200, allow_blank=True, required=False, default="", help_text="Text to search for."
    )


class HogPostHogSourceQuerySerializer(HogSourceSearchQuerySerializer):
    kinds = serializers.CharField(
        allow_blank=True, required=False, default="", help_text="Comma-separated kinds, such as 'dashboard,insight'."
    )


class RoutineDetailsSerializer(DataclassSerializer):
    manual_run_allowed = serializers.BooleanField(help_text="Whether the person may run the routine now.")
    enabled = serializers.BooleanField(help_text="Whether the workflow runs on its trigger.")
    trigger = serializers.CharField(help_text="When the workflow runs.")

    class Meta:
        dataclass = RoutineDetails


class SourceCandidateSerializer(DataclassSerializer):
    connection = serializers.CharField(help_text="Connection that owns the source.")
    kind = serializers.CharField(help_text="Kind of source.")
    key = serializers.CharField(help_text="Identifier of the source in its connection.")
    label = serializers.CharField(help_text="Display name of the source.")
    detail = serializers.CharField(allow_blank=True, help_text="Extra detail, such as a path.")

    class Meta:
        dataclass = SourceCandidate


class SourceProviderSerializer(DataclassSerializer):
    id = serializers.IntegerField(help_text="Integration ID.")
    provider = serializers.CharField(help_text="Integration kind: 'slack', 'linear', 'jira' or 'gitlab'.")
    name = serializers.CharField(help_text="Display name of the integration.")

    class Meta:
        dataclass = SourceProvider


class SourceServerSerializer(DataclassSerializer):
    host = serializers.CharField(help_text="Host of the connected app.")
    name = serializers.CharField(help_text="Display name of the app.")
    connection = serializers.CharField(help_text="Connection kind.")
    installation_id = serializers.CharField(help_text="Installation ID of the app.")
    tool = serializers.CharField(allow_null=True, help_text="Search tool of the app, if any.")

    class Meta:
        dataclass = SourceServer


class ServerSearchSerializer(DataclassSerializer):
    status = serializers.CharField(
        help_text="Search status: 'ok', 'no_search', 'unreadable', 'upstream_error', or the tool call status, such as 'needs_approval'."
    )
    detail = serializers.CharField(allow_blank=True, help_text="Why the search did not return items.")
    tool = serializers.CharField(allow_null=True, help_text="Tool that ran the search, if any.")
    items = SourceCandidateSerializer(many=True, help_text="Matching sources.")

    class Meta:
        dataclass = ServerSearch

"""Endpoint for the table and column descriptions that an agent takes from a project's source code."""

from __future__ import annotations

import uuid
from typing import Any, cast

import posthoganalytics
from drf_spectacular.utils import OpenApiResponse
from rest_framework import serializers
from rest_framework.exceptions import NotFound, Throttled, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from posthog.api.fields import BatchListField, refused_items_message
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.utils import action
from posthog.event_usage import report_user_action
from posthog.models.user import User
from posthog.rate_limit import BurstRateThrottle, PersonalApiKeyRateThrottle, SustainedRateThrottle

from products.warehouse_sources.backend.facade.catalog_hints import (
    MAX_DESCRIPTION_LENGTH,
    MAX_HINTS_PER_CALL,
    DescriptionHint,
    HintsRefused,
    TooManyHints,
    resolved_table_names,
    save_description_hints,
)
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.tasks import apply_catalog_hints_to_synced_tables

from . import base

CATALOG_HINTS_SAVED_EVENT = "data warehouse catalog hints saved"
# The MCP tool shows behind the same flag, and nothing applies the hints before the whole feature ships.
CATALOG_HINTS_FLAG = "warehouse-catalog-hints"


class CatalogHintsSourceThrottle(SimpleRateThrottle):
    """One bucket per source, because each call can replace descriptions that every later agent query reads."""

    scope = "warehouse_catalog_hints_source"
    rate = "30/hour"

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        # The project in the key keeps a caller from charging another project's source, and the parsed UUID gives
        # every spelling of an id the same bucket.
        try:
            source_id = uuid.UUID(str(view.kwargs.get("pk")))
        except ValueError:
            return None
        team_id = PersonalApiKeyRateThrottle.safely_get_team_id_from_view(view)
        return self.cache_format % {"scope": self.scope, "ident": f"{team_id}:{source_id}"}

    def give_back(self) -> None:
        """Remove the call that ``allow_request`` just counted, for a batch that stored nothing.

        Only a stored batch replaces descriptions. A caller who sends batches that are refused still meets the
        per-user limits of the endpoint.
        """
        if self.key is None or not self.history:
            return
        self.history.pop(0)
        _, duration = self.parse_rate(self.rate)
        self.cache.set(self.key, self.history, duration)


class CatalogDescriptionHintSerializer(serializers.Serializer):
    table_name = serializers.CharField(
        max_length=400,
        trim_whitespace=False,
        help_text="The table, named exactly as external-data-sources-db-schema lists it for this source.",
    )
    column_name = serializers.CharField(
        max_length=400,
        trim_whitespace=False,
        required=False,
        allow_blank=True,
        default="",
        help_text="The column, named exactly as the source lists it. Leave it empty to describe the whole table.",
    )
    description = serializers.CharField(
        max_length=MAX_DESCRIPTION_LENGTH,
        help_text=(
            "One or two sentences that state only what the code states, such as the meaning of each stored enum "
            "value, the unit of an amount, or a soft-delete filter. Do not guess. Do not copy values from .env "
            "files, fixtures or seed data."
        ),
    )


class CatalogHintsRequestSerializer(serializers.Serializer):
    descriptions = BatchListField(
        child=CatalogDescriptionHintSerializer(),
        allow_empty=False,
        max_length=MAX_HINTS_PER_CALL,
        help_text=(
            f"Up to {MAX_HINTS_PER_CALL} descriptions. A description for a table or column that already has one "
            "replaces it."
        ),
    )


class CatalogHintsResponseSerializer(serializers.Serializer):
    saved = serializers.IntegerField(help_text="How many descriptions the call stored.")


class ExternalDataSourceCatalogHintsMixin(base.ExternalDataSourceViewSetBase):
    @validated_request(
        request_serializer=CatalogHintsRequestSerializer,
        responses={
            200: OpenApiResponse(response=CatalogHintsResponseSerializer, description="The descriptions are stored.")
        },
        summary="Send table and column descriptions taken from the project's code",
        description=(
            "Stores descriptions of this source's tables and columns that an agent took from the project's source "
            "code, such as ORM models and enums. Each description names its table and column the way the source "
            "lists them, so the tables do not need to have synced. After a table syncs, each description replaces "
            "an AI-written one, but never a curated or user-written one. The call stores nothing when any "
            "description names a table or column that the source does not have, or holds text that looks like a "
            "credential."
        ),
    )
    @action(
        methods=["POST"],
        detail=True,
        # Applied hints become column descriptions, which the annotations API guards with warehouse_table:write.
        required_scopes=["external_data_source:write", "warehouse_table:write"],
        throttle_classes=[BurstRateThrottle, SustainedRateThrottle],
    )
    def catalog_hints(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        if not self._catalog_hints_enabled(cast(User, request.user)):
            raise NotFound()
        source: ExternalDataSource = self.get_object()
        hints = [DescriptionHint(**hint) for hint in request.validated_data["descriptions"]]
        # Editor access on the source does not cover a table locked below it, so check each named table.
        # The project route also serves a child environment's sources, whose tables keep the environment's team.
        # A name that matches no table loads none, so it gets the 400 for an unknown table, not a 403.
        self._assert_can_write_schemas(
            ExternalDataSchema.objects.filter(
                team_id=source.team_id,
                source_id=source.id,
                deleted=False,
                name__in=resolved_table_names(source.team_id, source.id, (hint.table_name for hint in hints)),
            ).select_related("table", "source")
        )
        # DRF runs `throttle_classes` before the access checks above, so a caller without access could use up the
        # bucket that the source's editors share.
        throttle = CatalogHintsSourceThrottle()
        if not throttle.allow_request(request, self):
            raise Throttled(wait=throttle.wait())
        try:
            saved = save_description_hints(
                team_id=source.team_id, source_id=source.id, hints=hints, user=cast(User, request.user)
            )
        except HintsRefused as refused:
            throttle.give_back()
            raise ValidationError({"descriptions": [refused_items_message("descriptions", refused.reasons)]})
        except TooManyHints as error:
            throttle.give_back()
            raise ValidationError({"descriptions": [str(error)]})
        # The tables of the batch that synced before the hints arrived get them now. The others get them after their sync.
        apply_catalog_hints_to_synced_tables.delay(
            source.team_id,
            str(source.id),
            sorted(resolved_table_names(source.team_id, source.id, (hint.table_name for hint in hints))),
        )
        report_user_action(
            cast(User, request.user),
            CATALOG_HINTS_SAVED_EVENT,
            {"source_type": source.source_type, "descriptions": saved},
            team=self.team,
            request=request,
        )
        return Response(CatalogHintsResponseSerializer({"saved": saved}).data)

    def _catalog_hints_enabled(self, user: User) -> bool:
        organization_id = str(self.team.organization_id)
        return bool(
            posthoganalytics.feature_enabled(
                CATALOG_HINTS_FLAG,
                str(user.distinct_id),
                groups={"organization": organization_id, "project": str(self.team.id)},
                group_properties={"organization": {"id": organization_id}, "project": {"id": str(self.team.id)}},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )

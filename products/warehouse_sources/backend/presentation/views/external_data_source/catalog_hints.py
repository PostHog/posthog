"""Endpoint for the table and column descriptions that an agent takes from a project's source code."""

from __future__ import annotations

import uuid
from typing import Any, cast

from drf_spectacular.utils import OpenApiResponse
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from posthog.api.fields import LengthFirstListField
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
    candidate_table_names,
    save_description_hints,
)
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource

from . import base

CATALOG_HINTS_SAVED_EVENT = "data warehouse catalog hints saved"
MAX_LISTED_REFUSALS = 20


class CatalogHintsSourceThrottle(SimpleRateThrottle):
    """One bucket per source, because each call can replace descriptions that every later agent query reads."""

    scope = "warehouse_catalog_hints_source"
    rate = "30/hour"

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        # The throttle runs before the source lookup. The project in the key keeps a caller from charging
        # another project's source, and the parsed UUID gives every spelling of an id the same bucket.
        try:
            source_id = uuid.UUID(str(view.kwargs.get("pk")))
        except ValueError:
            return None
        team_id = PersonalApiKeyRateThrottle.safely_get_team_id_from_view(view)
        return self.cache_format % {"scope": self.scope, "ident": f"{team_id}:{source_id}"}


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
    code_path = serializers.CharField(
        max_length=512,
        help_text="The repository-relative path of the file that states the fact, such as app/models/order.py.",
    )
    code_line = serializers.IntegerField(
        min_value=1,
        max_value=2_147_483_647,
        required=False,
        allow_null=True,
        default=None,
        help_text="The line in that file where the fact starts.",
    )
    commit_sha = serializers.RegexField(
        r"^[0-9a-f]{7,40}$",
        required=False,
        allow_blank=True,
        default="",
        help_text="The commit that the agent read, as a lowercase hex SHA of 7 to 40 characters.",
    )


class CatalogHintsRequestSerializer(serializers.Serializer):
    descriptions = LengthFirstListField(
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


def _refusal_message(reasons: dict[int, str]) -> str:
    # The API error response carries only the first error it finds, so every refusal goes into one message.
    # Without that, an agent learns about one bad description per call.
    listed = [f"descriptions[{index}]: {reason}" for index, reason in sorted(reasons.items())[:MAX_LISTED_REFUSALS]]
    if len(reasons) > MAX_LISTED_REFUSALS:
        listed.append(f"{len(reasons) - MAX_LISTED_REFUSALS} more descriptions are refused.")
    return f"Nothing was stored. Fix or remove these descriptions and send the batch again. {' '.join(listed)}"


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
        throttle_classes=[BurstRateThrottle, SustainedRateThrottle, CatalogHintsSourceThrottle],
    )
    def catalog_hints(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        source: ExternalDataSource = self.get_object()
        hints = [DescriptionHint(**hint) for hint in request.validated_data["descriptions"]]
        # Editor access on the source does not cover a table locked below it, so check each named table.
        # The project route also serves a child environment's sources, whose tables keep the environment's team.
        self._assert_can_write_schemas(
            ExternalDataSchema.objects.filter(
                team_id=source.team_id,
                source_id=source.id,
                deleted=False,
                name__in=candidate_table_names(hint.table_name for hint in hints),
            ).select_related("table", "source")
        )
        try:
            saved = save_description_hints(
                team_id=source.team_id, source_id=source.id, hints=hints, user=cast(User, request.user)
            )
        except HintsRefused as refused:
            raise ValidationError({"descriptions": [_refusal_message(refused.reasons)]})
        except TooManyHints as error:
            raise ValidationError({"descriptions": [str(error)]})
        report_user_action(
            cast(User, request.user),
            CATALOG_HINTS_SAVED_EVENT,
            {"source_type": source.source_type, "descriptions": saved},
            team=self.team,
            request=request,
        )
        return Response(CatalogHintsResponseSerializer({"saved": saved}).data)

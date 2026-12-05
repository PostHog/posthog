from typing import cast

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_serializer
from rest_framework import request, response, serializers, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated

from posthog.api.fields import JSONTolerantListField, RepeatedOrCommaSeparatedListField
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.auth import PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.models import Team
from posthog.paging import PageRequest
from posthog.permissions import (
    APIScopePermission,
    IsStaffUser,
    UnscopedPersonalAPIKeyPermission,
    reject_query_string_personal_api_key,
)

from products.data_modeling.backend.facade.api import diagnose_materialization_eligibility, missing_saved_query_ids
from products.data_modeling.backend.facade.contracts import ModeEligibilityStatus

logger = structlog.get_logger(__name__)

MAX_SAVED_QUERY_IDS = 200


class SavedQueryIdsField(RepeatedOrCommaSeparatedListField, JSONTolerantListField):
    """Repeated keys, one comma-joined value or one JSON array, which is how the MCP client sends a list.

    JSONTolerantListField must read a JSON array before RepeatedOrCommaSeparatedListField splits on commas.
    """


class MaterializationEligibilityQuerySerializer(serializers.Serializer):
    team_id = serializers.IntegerField(min_value=1, help_text="ID of the project whose views to check.")
    saved_query_ids = SavedQueryIdsField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_SAVED_QUERY_IDS,
        help_text=(
            f"Saved query (view) IDs to check, at most {MAX_SAVED_QUERY_IDS}. Leave out to check every view of the "
            "project, ordered by name."
        ),
    )
    limit = serializers.IntegerField(
        min_value=1, max_value=100, default=20, help_text="How many views to check in this page."
    )
    offset = serializers.IntegerField(min_value=0, default=0, help_text="How many views to skip, for paging.")


class ModeEligibilitySerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=ModeEligibilityStatus.choices,
        help_text=(
            "`eligible`: every rule passed. `not_eligible`: at least one blocker. `not_fully_checked`: no blocker, "
            "but some rules could not run (see `unchecked`), so this is neither a yes nor a no for those rules."
        ),
    )
    blockers = serializers.ListField(
        child=serializers.CharField(), help_text="Why the view cannot use this mode, as the product would say it."
    )
    warnings = serializers.ListField(
        child=serializers.CharField(), help_text="Problems that do not block this mode but may give wrong results."
    )
    unchecked = serializers.ListField(
        child=serializers.CharField(),
        help_text="Rules that could not run for lack of data, such as stored column types before the first run.",
    )
    next_step = serializers.CharField(help_text="What to do next, or empty when the blockers say it.")


class ViewMaterializationEligibilitySerializer(serializers.Serializer):
    saved_query_id = serializers.UUIDField(help_text="ID of the saved query (view).")
    name = serializers.CharField(help_text="Name of the view.")
    is_materialized = serializers.BooleanField(help_text="Whether the view is materialized now.")
    has_incremental_config = serializers.BooleanField(
        help_text="Whether the view has an incremental key and unique key set."
    )
    standard = ModeEligibilitySerializer(help_text="Eligibility for materialization with a full refresh.")
    incremental = ModeEligibilitySerializer(help_text="Eligibility for incremental refresh.")


@extend_schema_serializer(many=False)
class MaterializationEligibilityResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="How many views match, across all pages.")
    results = ViewMaterializationEligibilitySerializer(many=True, help_text="The views of this page.")
    missing_saved_query_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="Requested IDs that match no live view of the project: deleted, in another project, or unknown.",
    )


# The MCP tool sits beside the other view tools in products/data_warehouse/mcp/tools.yaml, and the MCP codegen
# reads only operations whose x-product names that product. data_modeling stays first so the frontend client stays here.
@extend_schema(extensions={"x-product": ["data_modeling", "data_warehouse"]})
class MaterializationEligibilitySupportViewSet(viewsets.ViewSet):
    """
    Staff-only, cross-team dry run of the materialization rules for a project's saved views.

    Support and the data modeling team use it to tell a customer which views can be materialized,
    and which incrementally, without impersonating them. It only reads: it runs the same rule
    functions as the materialize and incremental-config writes, and never schedules anything.

    Access requires ALL of:
    - a staff user (`is_staff`), for both session and personal API key auth;
    - for token auth, an unscoped personal API key that explicitly carries `warehouse_view_support:read`,
      sent in the Authorization header. The scope is OAuth-hidden, and `scope_object = "INTERNAL"`
      blocks full-access (`*`) keys, so only a key minted for this works. Browser sessions bypass the
      scope layer and rely on `is_staff`.

    To mint a key: create one in the UI with `user:read`, then add `warehouse_view_support:read` to its
    scopes in Django admin. MCP tool discovery reads `/api/users/@me/` to confirm the user is staff,
    so the key needs `user:read`, and the MCP server hides the tool when it cannot confirm it.
    """

    scope_object = "INTERNAL"
    required_scopes = ["warehouse_view_support:read"]
    permission_classes = [IsAuthenticated, IsStaffUser, APIScopePermission, UnscopedPersonalAPIKeyPermission]
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication]

    def initial(self, request: request.Request, *args, **kwargs) -> None:
        reject_query_string_personal_api_key(request)
        super().initial(request, *args, **kwargs)

    @validated_request(
        query_serializer=MaterializationEligibilityQuerySerializer,
        responses={
            200: OpenApiResponse(response=MaterializationEligibilityResponseSerializer),
            404: OpenApiResponse(description="No project has this ID."),
        },
        summary="Check which views of a project can be materialized (PostHog staff only)",
        description=(
            "For each saved view of a project, whether it can be materialized with a full refresh and with "
            "incremental refresh, with blockers, warnings, rules that could not run, and a next step. Reads only. "
            "PostHog staff only."
        ),
    )
    def list(self, request: ValidatedRequest) -> response.Response:
        query = request.validated_query_data
        team_id: int = query["team_id"]
        saved_query_ids = tuple(dict.fromkeys(query["saved_query_ids"]))
        logger.info(
            "data_modeling_materialization_eligibility_api_request",
            staff_user_id=cast(int, request.user.pk),
            team_id=team_id,
            saved_query_ids=[str(saved_query_id) for saved_query_id in saved_query_ids],
            limit=query["limit"],
            offset=query["offset"],
        )
        if not Team.objects.filter(pk=team_id).exists():
            raise NotFound(f"No project has the ID {team_id}.")
        page = diagnose_materialization_eligibility(
            team_id, PageRequest(limit=query["limit"], offset=query["offset"]), saved_query_ids
        )
        missing = missing_saved_query_ids(team_id, saved_query_ids) if saved_query_ids else ()
        return response.Response(
            MaterializationEligibilityResponseSerializer(
                {"count": page.count, "results": page.results, "missing_saved_query_ids": missing}
            ).data
        )

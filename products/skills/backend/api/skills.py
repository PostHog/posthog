"""The skills API: the catalog endpoints, and the viewset that composes the rest.

Each group of endpoints lives in its own module as a mixin: versions, lifecycle, files, transfer,
marketplace, and community. This module wires them together with the DRF plumbing that has to sit on
the concrete viewset, which is the renderers, throttles, scopes and serializer context.
"""

import hashlib
from collections.abc import Sequence
from typing import Any, cast
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import QuerySet
from django.http import HttpResponseBase
from django.utils.cache import get_conditional_response, patch_cache_control, patch_vary_headers

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.renderers import BaseRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer
from rest_framework.throttling import BaseThrottle

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.monitoring import monitor
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.dataclasses import frozen
from posthog.git import get_git_commit_short
from posthog.models import User
from posthog.permissions import AccessControlPermission, is_scout_sandbox_request
from posthog.rate_limit import BurstRateThrottle, SustainedRateThrottle
from posthog.renderers import SafeJSONRenderer

from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.skills.backend.api.metrics import skills_track_latency

from ..models.skills import LLMSkill, LLMSkillFile
from .skill_analytics import record_skill_event, skill_analytics_props
from .skill_catalog import list_queryset, skills_named
from .skill_manifest import build_skill_manifests
from .skill_permissions import CommunityPublishFeatureFlagPermission, CommunityPublishOwnerPermission
from .skill_search import SkillSearchTimeout, search_skills
from .skill_serializers import (
    LLMSkillCreateSerializer,
    LLMSkillListQuerySerializer,
    LLMSkillListSerializer,
    LLMSkillManifestListQuerySerializer,
    LLMSkillManifestSerializer,
    LLMSkillNamedLookupRequestSerializer,
    LLMSkillNamedLookupResponseSerializer,
    LLMSkillSearchErrorSerializer,
    LLMSkillSearchQuerySerializer,
    LLMSkillSearchResponseSerializer,
    LLMSkillSerializer,
)
from .skill_services import (
    get_active_skill_queryset,
    resolve_skill_owners_for_names,
    skill_access_row,
    team_skills_version,
)
from .skill_throttles import (
    CommunityPublishBurstThrottle,
    CommunityPublishSustainedThrottle,
    SkillBundleBurstThrottle,
    SkillBundleSustainedThrottle,
    SkillListBurstThrottle,
    SkillListSustainedThrottle,
    SkillNamedLookupBurstThrottle,
    SkillNamedLookupSustainedThrottle,
    SkillSearchBurstThrottle,
    SkillSearchSustainedThrottle,
)
from .skill_view_community import SkillCommunityPublishMixin
from .skill_view_files import SkillFileActionsMixin
from .skill_view_lifecycle import SkillLifecycleActionsMixin
from .skill_view_marketplace import SkillMarketplaceActionsMixin
from .skill_view_transfer import ZIP_ACTIONS, SkillTransferActionsMixin, ZipRenderer
from .skill_view_versions import SkillVersionActionsMixin


@frozen
class SkillsListValidators:
    version: str
    etag: str


class LLMSkillViewSet(
    TeamAndOrgViewSetMixin,
    AccessControlViewSetMixin,
    SkillVersionActionsMixin,
    SkillLifecycleActionsMixin,
    SkillFileActionsMixin,
    SkillTransferActionsMixin,
    SkillMarketplaceActionsMixin,
    SkillCommunityPublishMixin,
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "llm_skill"
    queryset = LLMSkill.objects.all()
    serializer_class = LLMSkillSerializer
    permission_classes = [
        AccessControlPermission,
        CommunityPublishFeatureFlagPermission,
        CommunityPublishOwnerPermission,
    ]

    def safely_get_queryset(self, queryset: QuerySet[LLMSkill]) -> QuerySet[LLMSkill]:
        return get_active_skill_queryset(self.team)

    def safely_get_object(self, queryset: QuerySet[LLMSkill]) -> LLMSkill | None:
        # Only the access rule endpoints read a skill by row id. They read and write the rules on the
        # skill's first version, whichever version the id names. See `skill_access_row`.
        try:
            skill = queryset.filter(pk=self.kwargs["pk"]).first()
        except ValidationError:
            return None
        return skill and (skill_access_row(self.team, skill.name) or skill)

    def get_renderers(self) -> list[BaseRenderer]:
        renderers = super().get_renderers()
        if self.action in ZIP_ACTIONS:
            return [*renderers, ZipRenderer()]
        return renderers

    def get_throttles(self) -> list[BaseThrottle]:
        if self.action == "publish_to_community":
            return [CommunityPublishBurstThrottle(), CommunityPublishSustainedThrottle()]
        if self.action == "bundle":
            return [SkillBundleBurstThrottle(), SkillBundleSustainedThrottle()]
        if self.action == "search":
            return [SkillSearchBurstThrottle(), SkillSearchSustainedThrottle()]
        if self.action == "by_names":
            return [SkillNamedLookupBurstThrottle(), SkillNamedLookupSustainedThrottle()]
        if self.action in ["list", "manifests"]:
            return [SkillListBurstThrottle(), SkillListSustainedThrottle()]
        if self.action in ["update_by_name", "get_by_name", "resolve_by_name", "manifest"]:
            return [BurstRateThrottle(), SustainedRateThrottle()]
        return super().get_throttles()

    # Differentiates read vs write scopes for GET/PATCH on the shared /name/<slug> URL
    def dangerously_get_required_scopes(self, request: Request, view) -> list[str] | None:
        super_method = getattr(super(), "dangerously_get_required_scopes", None)
        if callable(super_method):
            mixin_result = super_method(request, view)
            if mixin_result is not None:
                return mixin_result

        if view.action in ["get_by_name", "update_by_name"]:
            return ["llm_skill:write"] if request.method == "PATCH" else ["llm_skill:read"]
        # get_file and delete_file share a URL via @get_file.mapping.delete. We deliberately do
        # NOT set required_scopes on get_file's @action — see the note there. Resolve per-method:
        # GET (and HEAD, which DRF auto-routes to GET handlers) → read, DELETE → write.
        if view.action in ["get_file", "delete_file"]:
            if request.method == "DELETE":
                return ["llm_skill:write"]
            if request.method in ("GET", "HEAD"):
                return ["llm_skill:read"]
        # marketplace_command (GET, read state) and issue_marketplace_command (POST, mint/rotate the
        # credential) share a URL via @marketplace_command.mapping.post. Resolve per-method.
        if view.action in ["marketplace_command", "issue_marketplace_command"]:
            return ["llm_skill:write"] if request.method == "POST" else ["llm_skill:read"]
        return None

    def _is_scout_sandbox_caller(self) -> bool:
        """Whether the request is authenticated with a Signals scout sandbox token.

        The scout harness's sandbox token is the only issuer of `signal_scout_internal:*`
        scopes, so their presence identifies a scout run. Session auth and ordinary API
        keys never carry them.
        """
        return is_scout_sandbox_request(self.request)

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        if self._is_scout_sandbox_caller():
            context["scout_sandbox_caller"] = True
        return context

    @extend_schema(
        parameters=[LLMSkillSearchQuerySerializer],
        responses={
            200: LLMSkillSearchResponseSerializer,
            503: OpenApiResponse(
                response=LLMSkillSearchErrorSerializer,
                description="The bounded skill search exceeded its database timeout.",
            ),
        },
    )
    @action(
        methods=["GET"],
        detail=False,
        url_path="search",
        required_scopes=["llm_skill:read"],
        pagination_class=None,
    )
    @skills_track_latency("llma_skills_search")
    @monitor(feature=None, endpoint="llma_skills_search", method="GET")
    def search(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query = cast(str, self._validated_query(LLMSkillSearchQuerySerializer, request)["query"])
        try:
            results = search_skills(self.team, self.user_access_control, query)
        except SkillSearchTimeout:
            return Response(
                {"detail": "Skill search timed out. Use a more specific query and try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response({"count": len(results), "results": results})

    @validated_request(
        LLMSkillNamedLookupRequestSerializer,
        responses={200: OpenApiResponse(response=LLMSkillNamedLookupResponseSerializer)},
        summary="Look up skills by exact name",
    )
    @action(
        methods=["POST"],
        detail=False,
        url_path="by_names",
        required_scopes=["llm_skill:read"],
        pagination_class=None,
    )
    @skills_track_latency("llma_skills_by_names")
    @monitor(feature=None, endpoint="llma_skills_by_names", method="POST")
    def by_names(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        results = skills_named(self.team, self.user_access_control, request.validated_data["names"])
        return Response({"count": len(results), "results": results})

    def get_serializer_class(self):
        if self.action == "list":
            return LLMSkillListSerializer
        if self.action == "create":
            return LLMSkillCreateSerializer
        return super().get_serializer_class()

    def perform_create(self, serializer: BaseSerializer[Any]) -> None:
        instance = cast(LLMSkill, serializer.save())

        props = {
            **skill_analytics_props(instance),
            "version_description_set": instance.version_description is not None,
        }
        record_skill_event(
            log_event="llma_skill_created",
            action="llma skill created",
            user=cast(User, self.request.user),
            team=self.team,
            request=self.request,
            props=props,
        )

    @extend_schema(
        parameters=[LLMSkillListQuerySerializer],
        responses={
            200: LLMSkillListSerializer,
            304: OpenApiResponse(
                description="Not modified. The client sent an If-None-Match that matches the current list."
            ),
        },
    )
    @skills_track_latency("llma_skills_list")
    @monitor(feature=None, endpoint="llma_skills_list", method="GET")
    def list(self, request: Request, *args, **kwargs) -> HttpResponseBase:
        version = team_skills_version(self.team)
        return self._conditional_list_response(request, self._list_response(request), version)

    @extend_schema(
        parameters=[LLMSkillManifestListQuerySerializer],
        responses={
            200: LLMSkillManifestSerializer(many=True),
            304: OpenApiResponse(
                description="Not modified. The client sent an If-None-Match that matches the current manifests."
            ),
        },
    )
    @action(methods=["GET"], detail=False, url_path="manifests", required_scopes=["llm_skill:read"])
    @skills_track_latency("llma_skills_manifests")
    @monitor(feature=None, endpoint="llma_skills_manifests", method="GET")
    def manifests(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:
        """The resource manifest of the latest version of each skill, paged and filtered like the list."""
        version = team_skills_version(self.team)
        return self._conditional_list_response(request, self._manifests_response(request), version)

    def _manifests_response(self, request: Request) -> Response:
        params = self._validated_query(LLMSkillManifestListQuerySerializer, request)
        queryset = self.filter_queryset(
            list_queryset(
                team=self.team,
                user_access_control=self.user_access_control,
                params=params,
                query_params=request.query_params,
            )
        ).defer("body")
        if "exclude_category" in params:
            queryset = queryset.exclude(category=params["exclude_category"])

        page = self.paginate_queryset(queryset)
        skills = [self._apply_trial_skill(request, skill) for skill in (queryset if page is None else page)]
        data = LLMSkillManifestSerializer(instance=build_skill_manifests(skills), many=True).data
        if page is not None:
            return self.get_paginated_response(data)
        return Response({"count": len(data), "results": data})

    def _conditional_list_response(self, request: Request, list_response: Response, version: str) -> HttpResponseBase:
        validators = self._list_validators(request, list_response, version)
        # Validate and apply access rules before a conditional response can reuse a cached body.
        response = get_conditional_response(request._request, etag=validators.etag) or list_response
        response["ETag"] = validators.etag
        response["X-Skills-Version"] = validators.version
        patch_cache_control(response, private=True, no_cache=True)
        patch_vary_headers(response, ["Authorization", "Cookie"])
        return response

    def _list_response(self, request: Request) -> Response:
        params = self._validated_query(LLMSkillListQuerySerializer, request)
        queryset = self.filter_queryset(
            list_queryset(
                team=self.team,
                user_access_control=self.user_access_control,
                params=params,
                query_params=request.query_params,
            )
        )
        page = self.paginate_queryset(queryset)
        if page is not None:
            page = [self._apply_trial_skill(request, skill) for skill in page]
            context = self._list_context_with_owners(page)
            serializer = self.get_serializer(page, many=True, context=context)
            return self.get_paginated_response(serializer.data)

        skills = [self._apply_trial_skill(request, skill) for skill in queryset]
        context = self._list_context_with_owners(skills)
        serializer = self.get_serializer(skills, many=True, context=context)
        data = serializer.data
        return Response({"count": len(data), "results": data})

    def _list_validators(self, request: Request, response: Response, version: str) -> SkillsListValidators:
        seed = urlencode(
            [
                ("rev", get_git_commit_short() or ""),
                ("user", request.user.pk),
                *sorted(request.query_params.lists()),
            ],
            doseq=True,
        )
        body = SafeJSONRenderer().render(response.data)
        # A weak ETag identifies the data across renderer formatting and content encodings.
        return SkillsListValidators(
            version=version,
            etag='W/"' + hashlib.sha256(seed.encode() + b"\0" + body).hexdigest() + '"',
        )

    # `Sequence`, not `list[...]`: the viewset defines a `list` method that shadows the builtin in the
    # class body where this annotation is evaluated.
    def _list_context_with_owners(self, skills: Sequence[LLMSkill]) -> dict[str, Any]:
        """Serializer context carrying the per-page owners and bundled-file paths, one query each.

        The list drops the file manifest but still reports `spec_problems`, which the paths decide.
        """
        file_paths_by_skill_id: dict[Any, list[str]] = {}
        for skill_id, path in (
            LLMSkillFile.objects.filter(skill__in=skills).order_by("path").values_list("skill_id", "path")
        ):
            file_paths_by_skill_id.setdefault(skill_id, []).append(path)
        return {
            **self.get_serializer_context(),
            "owners_by_skill_name": resolve_skill_owners_for_names(self.team, [skill.name for skill in skills]),
            "file_paths_by_skill_id": file_paths_by_skill_id,
        }

    # Explicit response schema: the request serializer (`LLMSkillCreateSerializer`) exposes `owners`
    # write-only as a UUID list, but the view returns `_serialize_skill` (`LLMSkillSerializer`) with
    # `owners` as `UserBasic[]`. Without this, drf-spectacular would infer the response from the
    # create serializer and the generated `llmSkillsCreate` / MCP `skill-create` types would drop
    # (or mistype) the returned owners.
    @extend_schema(request=LLMSkillCreateSerializer, responses={201: LLMSkillSerializer})
    @skills_track_latency("llma_skills_create")
    @monitor(feature=None, endpoint="llma_skills_create", method="POST")
    def create(self, request, *args, **kwargs):
        auth_error = self._ensure_web_authenticated(request)
        if auth_error is not None:
            return auth_error

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            self.perform_create(serializer)
        except IntegrityError as err:
            err_str = str(err)
            if any(
                constraint_name in err_str
                for constraint_name in ["unique_llm_skill_latest_per_team", "unique_llm_skill_version_per_team"]
            ):
                raise serializers.ValidationError({"name": "A skill with this name already exists."}, code="unique")
            if "unique_skill_file_path" in err_str:
                raise serializers.ValidationError({"files": "Duplicate file paths are not allowed."}, code="unique")
            raise
        return Response(self._serialize_skill(cast(LLMSkill, serializer.instance)), status=status.HTTP_201_CREATED)

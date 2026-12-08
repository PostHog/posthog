from typing import Any, cast

from django.db.models import Count, Exists, OuterRef, Prefetch, Q, QuerySet

import structlog
import posthoganalytics
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.event_usage import report_user_action
from posthog.models import User
from posthog.permissions import _FORCE_ENABLED_FLAGS, get_organization_from_view, request_subject
from posthog.rate_limit import PersonalApiKeyOrUserRateThrottle

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType

from ..models.community_skills import CommunitySkill, CommunitySkillFile, CommunitySkillVote
from .community_skill_serializers import (
    CommunitySkillInstallSerializer,
    CommunitySkillListQuerySerializer,
    CommunitySkillListSerializer,
    CommunitySkillRenderResponseSerializer,
    CommunitySkillRenderSerializer,
    CommunitySkillSerializer,
    CommunitySkillVoteResponseSerializer,
)
from .community_skill_services import (
    CommunitySkillInvalidPayloadError,
    CommunitySkillNotFoundError,
    CommunitySkillNotInstallableError,
    install_community_skill,
    render_community_skill,
    toggle_community_skill_vote,
)
from .skill_serializers import LLMSkillSerializer
from .skill_services import LLMSkillDuplicateNameConflictError, LLMSkillFileLimitError, LLMSkillFilePathConflictError
from .skill_template_services import (
    MissingTemplateVariableError,
    TemplateRenderTooLargeError,
    TemplateVariableTooLargeError,
    UnknownSuppliedVariableError,
    UnknownTemplatePlaceholderError,
)

logger = structlog.get_logger(__name__)

COMMUNITY_SKILL_FEATURE_FLAG = "llm-analytics-community-skills"


class CommunitySkillBurstThrottle(PersonalApiKeyOrUserRateThrottle):
    # Web-aware burst throttle: this endpoint is session-authenticated, so the default
    # PersonalApiKeyRateThrottle (personal-API-key only) would leave it unthrottled.
    scope = "burst"
    rate = "480/minute"


class CommunitySkillSustainedThrottle(PersonalApiKeyOrUserRateThrottle):
    scope = "sustained"
    rate = "4800/hour"


class CommunitySkillFeatureFlagPermission(BasePermission):
    def has_permission(self, request, view) -> bool:
        user = cast(User, request.user)
        organization = get_organization_from_view(view)
        org_id = str(organization.id)
        distinct_id = user.distinct_id or str(user.uuid)

        groups: dict[str, str] = {"organization": org_id}
        group_properties: dict[str, dict[str, str]] = {"organization": {"id": org_id}}
        # Match in-app flag evaluation: posthog-js carries project (team) context, so a per-project
        # rollout evaluates True in the UI but would 403 here if we only sent the organization group.
        try:
            team_for_flag = view.team
        except (ValueError, KeyError, AttributeError):
            team_for_flag = None
        if team_for_flag is not None:
            project_id = str(team_for_flag.id)
            groups["project"] = project_id
            group_properties["project"] = {"id": project_id}

        # Honor POSTHOG_FEATURE_FLAGS_FORCE_ENABLED so self-hosted deployments can enable the
        # marketplace without a round-trip to PostHog Cloud, matching the canonical permission.
        if COMMUNITY_SKILL_FEATURE_FLAG in _FORCE_ENABLED_FLAGS:
            return True

        return bool(
            posthoganalytics.feature_enabled(
                COMMUNITY_SKILL_FEATURE_FLAG,
                distinct_id,
                groups=groups,
                group_properties=group_properties,
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )


class CommunitySkillViewSet(
    TeamAndOrgViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    # The community catalog is instance-global, so this endpoint is web-app only and not
    # exposed for personal-API-key scoping. Team context comes from the URL for install/vote.
    scope_object = "INTERNAL"
    serializer_class = CommunitySkillSerializer
    permission_classes = [CommunitySkillFeatureFlagPermission]
    lookup_field = "slug"

    def get_throttles(self):
        if self.action in ("install", "vote", "render"):
            return [CommunitySkillBurstThrottle(), CommunitySkillSustainedThrottle()]
        return super().get_throttles()

    def dangerously_get_queryset(self) -> QuerySet[CommunitySkill]:
        # Deliberately bypasses team/parent filtering: CommunitySkill is a shared, instance-global
        # catalog with no team_id. Access is gated by the feature-flag permission above.
        user = cast(User, self.request.user)
        queryset = CommunitySkill.objects.filter(deleted=False).annotate(
            vote_count=Count("votes", distinct=True),
            has_voted=Exists(CommunitySkillVote.objects.filter(skill=OuterRef("pk"), user=user)),
        )
        if self.action == "list":
            # The list serializer omits body; bodies run up to 1 MB, so don't haul a page of them
            # out of Postgres only to discard them.
            return queryset.defer("body")
        # Detail renders the files manifest (path + content_type) but never file content — prefetch
        # only those columns so a skill with dozens of 1 MB files doesn't load megabytes we discard.
        return queryset.prefetch_related(
            Prefetch("files", queryset=CommunitySkillFile.objects.only("path", "content_type", "skill_id"))
        )

    def get_serializer_class(self):
        if self.action == "list":
            return CommunitySkillListSerializer
        return super().get_serializer_class()

    @extend_schema(
        parameters=[CommunitySkillListQuerySerializer], responses={200: CommunitySkillListSerializer(many=True)}
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        params = CommunitySkillListQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)

        queryset = self.get_queryset()
        search = params.validated_data.get("search", "").strip()
        if search:
            # Substring-match name/description; tags is a JSONField array of lowercased slugs, so
            # match a tag exactly (case-folded) rather than substring-matching the serialized JSON.
            queryset = queryset.filter(
                Q(name__icontains=search) | Q(description__icontains=search) | Q(tags__contains=[search.lower()])
            )
        # Tags are stored lowercased at sync, so case-fold the query to keep the filter case-insensitive.
        tag = params.validated_data.get("tag", "").strip().lower()
        if tag:
            queryset = queryset.filter(tags__contains=[tag])
        trust_tier = params.validated_data.get("trust_tier")
        if trust_tier:
            queryset = queryset.filter(trust_tier=trust_tier)
        kind = params.validated_data.get("kind")
        if kind:
            queryset = queryset.filter(kind=kind)

        # order_by is a ChoiceField over ALLOWED_LIST_ORDERINGS, so is_valid() already guarantees a
        # valid key. Secondary "-id" keeps pagination stable when the primary key ties.
        order_by = params.validated_data["order_by"]
        queryset = queryset.order_by(order_by, "-id")

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response({"count": len(serializer.data), "results": serializer.data})

    def _report_install_failed(self, request: Request, slug: str, reason: str) -> None:
        # One event per failed install path so the dashboard can track the install failure rate and
        # its causes. reason is a short stable code, not the user-facing message.
        report_user_action(
            cast(User, request.user),
            "community skill install failed",
            {"community_skill_slug": slug, "reason": reason},
            team=self.team,
            request=request,
        )

    @extend_schema(request=CommunitySkillInstallSerializer, responses={201: LLMSkillSerializer})
    @action(methods=["POST"], detail=True)
    def install(self, request: Request, slug: str = "", **kwargs) -> Response:
        # Installing creates a durable LLMSkill in the team, so it must require the same write
        # access as LLMSkillViewSet's create (resource-level "editor" on llm_skill). The viewset
        # is scope_object="INTERNAL", so the shared AccessControlPermission only checks project
        # membership — enforce skill-write access imperatively here. Catalog reads (list/retrieve)
        # stay global and unaffected, and we avoid object-level AC checks against CommunitySkill
        # (which has no team and is not an LLMSkill).
        if not authorization.check(
            resource=Resource(type=ResourceType.LLM_SKILL, project_id=self.team_id),
            action=Action.EDIT,
            subject=request_subject(request),
        ):
            raise PermissionDenied("You do not have permission to install skills in this project.")

        payload = CommunitySkillInstallSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        try:
            installed = install_community_skill(
                team=self.team,
                user=cast(User, request.user),
                slug=slug,
                new_name=payload.validated_data.get("new_name"),
                variables=payload.validated_data.get("variables"),
            )
        except CommunitySkillNotFoundError:
            self._report_install_failed(request, slug, "not_found")
            return Response(
                {"detail": f"Community skill '{slug}' not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except CommunitySkillNotInstallableError as err:
            # Its own reason code rather than "invalid_payload": the entry is fine, the caller just
            # took the wrong route in, and the two want different follow-ups on the dashboard.
            self._report_install_failed(request, slug, "wrong_kind")
            return Response({"detail": err.detail}, status=status.HTTP_400_BAD_REQUEST)
        except (
            MissingTemplateVariableError,
            TemplateRenderTooLargeError,
            TemplateVariableTooLargeError,
            UnknownSuppliedVariableError,
        ) as err:
            # All four are fixable by the caller (supply the value / shorter values / fix the key),
            # so they're 400s against the field that carried them.
            self._report_install_failed(request, slug, "missing_variable")
            raise ValidationError({"variables": str(err)}) from err
        except UnknownTemplatePlaceholderError as err:
            # The template body references a variable it never declared — a content-repo bug the
            # caller can't fix, so surface it as a server-side fault, not a bad request. Returning a
            # hand-built 500 skips DRF's exception handler, so log it here or a broken catalog entry
            # fails every install with no server-side signal.
            logger.exception(
                "Community skill template references an undeclared placeholder",
                slug=slug,
                placeholder=err.placeholder,
            )
            self._report_install_failed(request, slug, "undeclared_placeholder")
            return Response(
                {"detail": str(err)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        except LLMSkillDuplicateNameConflictError:
            # Only blame the new_name field when the caller actually supplied it — otherwise the
            # conflicting name is the skill's own slug, so a generic message is accurate.
            self._report_install_failed(request, slug, "name_conflict")
            if payload.validated_data.get("new_name"):
                return Response(
                    {"attr": "new_name", "detail": "A skill with this name already exists in your project."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return Response(
                {
                    "detail": f"A skill named '{slug}' is already installed in your project. "
                    "Pass new_name to install it under a different name."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except CommunitySkillInvalidPayloadError as err:
            self._report_install_failed(request, slug, "invalid_payload")
            return Response({"detail": err.detail}, status=status.HTTP_400_BAD_REQUEST)
        except (LLMSkillFileLimitError, LLMSkillFilePathConflictError):
            # The synced community payload violates the skill limits (too many files / bad paths).
            self._report_install_failed(request, slug, "invalid_files")
            return Response(
                {"detail": "This community skill can't be installed because its bundled files are invalid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        report_user_action(
            cast(User, request.user),
            "community skill installed",
            {
                "community_skill_slug": slug,
                "installed_skill_name": installed.name,
                "installed_as_template": "instantiated_from" in (installed.metadata or {}),
            },
            team=self.team,
            request=request,
        )
        return Response(
            cast(dict[str, Any], LLMSkillSerializer(installed, context=self.get_serializer_context()).data),
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(request=CommunitySkillRenderSerializer, responses={200: CommunitySkillRenderResponseSerializer})
    @action(methods=["POST"], detail=True)
    def render(self, request: Request, slug: str = "", **kwargs) -> Response:
        """Bind a catalog entry's template variables and return the text a create form starts from.

        Persists nothing, so it needs no more access than reading the catalog already does — the
        result is prefill, and the caller creates the skill or scout through its own product's path.
        """
        payload = CommunitySkillRenderSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        try:
            rendered = render_community_skill(slug=slug, variables=payload.validated_data.get("variables"))
        except CommunitySkillNotFoundError:
            return Response(
                {"detail": f"Community skill '{slug}' not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except (
            MissingTemplateVariableError,
            TemplateRenderTooLargeError,
            TemplateVariableTooLargeError,
            UnknownSuppliedVariableError,
        ) as err:
            raise ValidationError({"variables": str(err)}) from err
        except UnknownTemplatePlaceholderError as err:
            # A content-repo bug the caller can't fix, so it is a server-side fault. The hand-built
            # 500 skips DRF's exception handler, so log it here or a broken entry fails silently.
            logger.exception(
                "Community skill template references an undeclared placeholder",
                slug=slug,
                placeholder=err.placeholder,
            )
            return Response({"detail": str(err)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        except CommunitySkillInvalidPayloadError as err:
            return Response({"detail": err.detail}, status=status.HTTP_400_BAD_REQUEST)

        # Serialized rather than hand-assembled so the wire shape can't drift from the schema the
        # generated frontend types and MCP tools are built from.
        return Response(cast(dict[str, Any], CommunitySkillRenderResponseSerializer(rendered).data))

    @extend_schema(request=None, responses={200: CommunitySkillVoteResponseSerializer})
    @action(methods=["POST"], detail=True)
    def vote(self, request: Request, slug: str = "", **kwargs) -> Response:
        # A vote mutates instance-global catalog state (it feeds default ordering for every team), so
        # it takes the same skill-write access as install rather than the project membership that
        # scope_object="INTERNAL" alone would check.
        if not authorization.check(
            resource=Resource(type=ResourceType.LLM_SKILL, project_id=self.team_id),
            action=Action.EDIT,
            subject=request_subject(request),
        ):
            raise PermissionDenied("You do not have permission to vote on community skills.")

        try:
            vote_count, has_voted = toggle_community_skill_vote(slug=slug, user=cast(User, request.user))
        except CommunitySkillNotFoundError:
            return Response(
                {"detail": f"Community skill '{slug}' not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        report_user_action(
            cast(User, request.user),
            "community skill voted",
            {"community_skill_slug": slug, "voted": has_voted, "vote_count": vote_count},
            team=self.team,
            request=request,
        )
        return Response({"vote_count": vote_count, "has_voted": has_voted})

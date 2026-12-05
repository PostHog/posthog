import re
import concurrent.futures
from collections.abc import Iterable
from datetime import timedelta
from typing import Any, Optional, cast
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

import structlog
import posthoganalytics
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, mixins, permissions, request, response, serializers, status, viewsets

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.utils import action
from posthog.constants import INVITE_DAYS_VALIDITY
from posthog.email import is_email_available
from posthog.event_usage import report_bulk_invited, report_team_member_invited
from posthog.helpers.email_utils import (
    EmailLookupHandler,
    EmailNormalizer,
    reject_lookalike_email_characters,
    reject_plus_addressed_email,
    validate_display_name,
    validate_message_body,
)
from posthog.models import OrganizationDomain, OrganizationInvite, OrganizationMembership
from posthog.models.onboarding_delegation import (
    get_existing_pending_delegation_invite,
    schedule_delegation_side_effects,
    set_delegated_state,
)
from posthog.models.organization import Organization
from posthog.models.team.team import Team
from posthog.models.user import User, UserType
from posthog.permissions import (
    APIScopePermission,
    OrganizationMemberPermissions,
    TimeSensitiveActionPermission,
    UserCanInvitePermission,
    request_subject,
)
from posthog.rate_limit import (
    OnboardingDelegationThrottle,
    OrganizationInviteBurstThrottle,
    OrganizationInviteSustainedThrottle,
)
from posthog.tasks.email import send_invite

from products.access_control.backend.facade.user_access_control import ordered_access_levels
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource
from products.authorization.backend.facade.enums import Action

logger = structlog.get_logger(__name__)

# Module-level executor for the feature-flag eval timeout. A single shared pool with a
# small bounded worker count caps the number of orphaned eval threads under sustained
# flag-service degradation. Per-request executor instantiation would otherwise leak a
# zombie thread per slow eval.
_DELEGATION_FLAG_MAX_WORKERS = 4
_DELEGATION_FLAG_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=_DELEGATION_FLAG_MAX_WORKERS, thread_name_prefix="delegation-flag"
)
# Bound the executor's task queue so a sustained flag-service outage can't grow it
# unbounded — every queued task corresponds to a worker that's blocked on a slow upstream
# call, so once the queue is full additional submits should fail-open immediately rather
# than wait their turn behind work the caller has already abandoned via `.result(timeout=...)`.
_DELEGATION_FLAG_MAX_QUEUE = _DELEGATION_FLAG_MAX_WORKERS * 2


class OrganizationInviteManager:
    @staticmethod
    def combine_invites(validated_data: dict[str, Any], existing_invites: list[OrganizationInvite]) -> dict[str, Any]:
        """Combines the given pending invites for the same email address into the new invite."""
        if not existing_invites:
            return validated_data

        validated_data["level"] = OrganizationInviteManager._get_highest_level(
            existing_invites=existing_invites,
            new_level=validated_data.get("level", OrganizationMembership.Level.MEMBER),
        )

        validated_data["private_project_access"] = OrganizationInviteManager._combine_project_access(
            existing_invites=existing_invites, new_access=validated_data.get("private_project_access", [])
        )

        return validated_data

    @staticmethod
    def _get_invites_for_user_org(
        organization_id: UUID | str, target_email: str, include_expired: bool = False
    ) -> QuerySet:
        filters: dict[str, Any] = {
            "organization_id": organization_id,
            "target_email__iexact": target_email,
        }

        if not include_expired:
            filters["created_at__gt"] = timezone.now() - timedelta(days=INVITE_DAYS_VALIDITY)

        return OrganizationInvite.objects.filter(**filters).order_by("-created_at")

    @staticmethod
    def _get_highest_level(existing_invites: Iterable[OrganizationInvite], new_level: int) -> int:
        levels = [invite.level for invite in existing_invites]
        levels.append(new_level)
        return max(levels)

    @staticmethod
    def _combine_project_access(existing_invites: Iterable[OrganizationInvite], new_access: list[dict]) -> list[dict]:
        combined_access: dict[int, int] = {}

        # Add new access first
        for access in new_access:
            combined_access[access["id"]] = access["level"]

        # Combine with existing access, keeping highest levels
        for invite in existing_invites:
            if not invite.private_project_access:
                continue

            for access in invite.private_project_access:
                project_id = access["id"]
                if project_id not in combined_access or access["level"] > combined_access[project_id]:
                    combined_access[project_id] = access["level"]

        return [{"id": project_id, "level": level} for project_id, level in combined_access.items()]

    @staticmethod
    def delete_invites(organization_id: UUID | str, invites: list[OrganizationInvite]) -> None:
        OrganizationInvite.objects.filter(
            organization_id=organization_id, id__in=[invite.id for invite in invites]
        ).delete()


def _project_access_level_exceeds(*, requested_level: str, granted_level: Optional[str]) -> bool:
    levels: list[str] = [*ordered_access_levels("project")]
    granted_rank = levels.index(granted_level) if granted_level in levels else 0
    requested_rank = levels.index(requested_level) if requested_level in levels else 0
    return requested_rank > granted_rank


# TODO: once only OpenFGA remains, replace these level lookups with one SDK action such as Action.INVITE_MEMBER.
_LEVEL_ACTIONS = {
    OrganizationMembership.Level.MEMBER: Action.VIEW,
    OrganizationMembership.Level.ADMIN: Action.EDIT,
    OrganizationMembership.Level.OWNER: Action.MANAGE_OWNERS,
}


def _highest_level_held(
    http_request: request.Request, organization_id: UUID | str
) -> Optional[OrganizationMembership.Level]:
    """The highest membership level the user holds in the organization, or None for a non-member."""
    organization = Resource.organization(organization_id)
    subject = request_subject(http_request)
    held = authorization.check(
        [CheckRequest(resource=organization, action=action, subject=subject) for action in _LEVEL_ACTIONS.values()]
    )
    return max((level for level, allowed in zip(_LEVEL_ACTIONS, held, strict=True) if allowed), default=None)


def _project_access_level(http_request: request.Request, team: Team) -> str:
    """The user's access level on the project, as one of the project access levels."""
    project = Resource.project(team.pk)
    subject = request_subject(http_request)
    can_view, can_edit = authorization.check(
        [
            CheckRequest(resource=project, action=Action.VIEW, subject=subject),
            CheckRequest(resource=project, action=Action.EDIT, subject=subject),
        ]
    )
    if can_edit:
        return "admin"
    return "member" if can_view else "none"


def first_bulk_invite_error(errors: list[Any]) -> exceptions.ValidationError:
    """
    A many=True error is a list of per-row dicts the exception handler can't flatten — clients would
    see the raw dict. Re-raise the first error so bulk invite matches single invite error.
    """
    for row_errors in errors:
        if row_errors:
            return exceptions.ValidationError(row_errors)
    return exceptions.ValidationError(errors)


def parse_invite_source(source: Optional[str]) -> Optional[str]:
    """
    The UI entry point that opened the invite form (e.g. `dashboard_sharing`), for analytics only.
    Anything that isn't a short snake_case key is dropped instead of rejected, so it never blocks an invite.
    """
    if source and re.fullmatch(r"[a-z0-9_]{1,64}", source):
        return source
    return None


def parse_invite_access_configured(value: Optional[str]) -> Optional[bool]:
    """
    Whether the inviter configured the invitees' access before sending, for analytics only.
    `None` when the form offered no access step, so the property is left off the events.
    """
    if value == "true":
        return True
    if value == "false":
        return False
    return None


def validate_invite_target_email_domain(organization: Organization, email: str) -> None:
    """
    When an organization requires a verified email domain, invites may only go to emails on one of
    the org's verified domains. No-op otherwise.
    """
    if OrganizationDomain.objects.is_email_blocked_by_domain_enforcement(email, organization):
        raise exceptions.ValidationError(
            "This organization only allows invites to email addresses on a verified domain.",
            code="verified_domain_required",
        )


class OrganizationInviteSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True)
    send_email = serializers.BooleanField(write_only=True, default=True)
    combine_pending_invites = serializers.BooleanField(write_only=True, default=False)

    class Meta:
        model = OrganizationInvite
        fields = [
            "id",
            "target_email",
            "first_name",
            "emailing_attempt_made",
            "email_suppressed",
            "level",
            "is_expired",
            "created_by",
            "created_at",
            "updated_at",
            "message",
            "private_project_access",
            "send_email",
            "combine_pending_invites",
        ]
        read_only_fields = [
            "id",
            "emailing_attempt_made",
            "email_suppressed",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {
            "target_email": {"required": True, "allow_null": False},
            "message": {"max_length": 1000, "help_text": "Optional personal message in the invite email."},
        }

    def validate_target_email(self, email: str):
        email = EmailNormalizer.normalize(email)
        reject_plus_addressed_email(email)
        reject_lookalike_email_characters(email)
        validate_invite_target_email_domain(self.context["get_organization"](), email)
        # Validation runs for every bulk row before any row saves, so one existing member
        # rejects the batch without a partial set of sent invites.
        if OrganizationMembership.objects.filter(
            organization_id=self.context["organization_id"], user__email__iexact=email
        ).exists():
            raise exceptions.ValidationError(
                "A user with this email address already belongs to the organization.", code="existing_member"
            )
        # Service accounts cannot accept invites.
        if EmailLookupHandler.users_matching_email(email).exclude(type=UserType.HUMAN).exists():
            raise exceptions.ValidationError(
                "This email address belongs to an account that can't be invited.", code="not_human"
            )
        return email

    def validate_first_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate_message(self, value: str | None) -> str | None:
        return validate_message_body(value)

    def validate_level(self, level: int) -> int:
        highest_level = _highest_level_held(self.context["request"], self.context["organization_id"])
        if highest_level is None:
            # This should not happen in normal operation, but we'll handle it just in case
            raise exceptions.PermissionDenied("You must be a member of the organization to send invites.")
        # Validate that the user can't invite someone with a higher permission level than their own
        if level > highest_level:
            raise exceptions.PermissionDenied("You cannot invite a user with a higher permission level than your own.")

        return level

    def validate_private_project_access(
        self, private_project_access: Optional[list[dict[str, Any]]]
    ) -> Optional[list[dict[str, Any]]]:
        team_error = "Project does not exist on this organization, or it is private and you do not have access to it."
        if not private_project_access:
            return None

        # Note: this validation is checking if the inviting user has permission to invite others to the project with the specified access level, not whether the project itself has access controls enabled.
        # checking if the inviting user has permission to invite a user to the project with the given level
        for item in private_project_access:
            # Validate the level field
            level = item.get("level")
            if level not in ["member", "admin"]:
                import posthoganalytics

                request = self.context.get("request")
                user = request.user if request else None

                posthoganalytics.capture_exception(
                    Exception("Invalid access level used in private_project_access"),
                    properties={
                        "field": "private_project_access.level",
                        "value": str(level),
                        "user_id": user.id if user else None,
                        "organization_id": self.context.get("organization_id"),
                    },
                )

                raise exceptions.ValidationError('The "level" field must be a valid access level.')
            # if the project is private, if user is not an admin of the team, they can't invite to it
            organization: Organization = Organization.objects.get(id=self.context["organization_id"])
            if not organization:
                raise exceptions.ValidationError("Organization not found.")
            teams = organization.teams.all()
            try:
                team: Team = teams.get(id=item["id"])
            except Team.DoesNotExist:
                raise exceptions.ValidationError(team_error)

            # Org admins/owners can invite with any level
            if authorization.check(
                resource=Resource.organization(organization.id),
                action=Action.EDIT,
                subject=request_subject(self.context["request"]),
            ):
                continue

            access_level = self._inviter_project_access_level(team)
            if access_level == "none":
                raise exceptions.ValidationError(team_error)

            # Check if user is trying to invite with a higher level than their own
            if _project_access_level_exceeds(requested_level=level, granted_level=access_level):
                raise exceptions.ValidationError(
                    "You cannot invite to a restricted project with a higher level than your own."
                )

        return private_project_access

    def _inviter_project_access_level(self, team: Team) -> str:
        return _project_access_level(self.context["request"], team)

    def _inviter_can_grant(self, invite: OrganizationInvite, inviter_level: OrganizationMembership.Level) -> bool:
        # Combining or replacing a pending invite carries its grants into the new invite, or removes them.
        # The field validators check only the request, so the inviter may only combine or replace an invite
        # whose level and project access they could have granted themselves.
        if invite.level > inviter_level:
            return False
        if inviter_level >= OrganizationMembership.Level.ADMIN:
            return True
        for item in invite.private_project_access or []:
            team = Team.objects.filter(organization_id=self.context["organization_id"], id=item["id"]).first()
            if team is None:
                return False
            access_level = self._inviter_project_access_level(team)
            if access_level == "none" or _project_access_level_exceeds(
                requested_level=item["level"], granted_level=access_level
            ):
                return False
        return True

    def create(self, validated_data: dict[str, Any], *args: Any, **kwargs: Any) -> OrganizationInvite:
        combine_pending_invites = validated_data.pop("combine_pending_invites", False)
        send_email = validated_data.pop("send_email", True)
        inviter_level = _highest_level_held(self.context["request"], self.context["organization_id"])
        if inviter_level is None:
            raise exceptions.PermissionDenied("You must be a member of the organization to send invites.")

        replaceable_invites = [
            invite
            for invite in OrganizationInviteManager._get_invites_for_user_org(
                organization_id=self.context["organization_id"],
                target_email=validated_data["target_email"],
                include_expired=True,
            )
            if self._inviter_can_grant(invite, inviter_level)
        ]

        # Handle invite combination if requested
        if combine_pending_invites:
            validated_data = OrganizationInviteManager.combine_invites(
                validated_data=validated_data,
                existing_invites=[invite for invite in replaceable_invites if not invite.is_expired()],
            )

        # Delete existing invites for this email
        OrganizationInviteManager.delete_invites(self.context["organization_id"], replaceable_invites)

        # Create new invite
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            organization_id=self.context["organization_id"],
            created_by=self.context["request"].user,
            **validated_data,
        )

        if is_email_available(with_absolute_urls=True) and send_email:
            invite.emailing_attempt_made = True
            # The send waits on the email provider, so it runs in a worker rather than in this request.
            send_invite.delay(invite_id=str(invite.id))
            # A full-row save would overwrite the `email_suppressed` that `send_invite` sets when the provider refuses the address.
            invite.save(update_fields=["emailing_attempt_made", "updated_at"])

        report_team_member_invited(
            self.context["request"].user,
            invite_id=str(invite.id),
            name_provided=bool(validated_data.get("first_name")),
            current_invite_count=invite.organization.active_invites.count(),
            current_member_count=OrganizationMembership.objects.filter(
                organization_id=self.context["organization_id"],
            ).count(),
            is_bulk=self.context.get("bulk_create", False),
            email_available=is_email_available(with_absolute_urls=True),
            current_url=self.context.get("current_url"),
            session_id=self.context.get("session_id"),
            invite_source=self.context.get("invite_source"),
            invite_access_configured=self.context.get("invite_access_configured"),
        )

        return invite


class OrganizationInviteDelegateSerializer(serializers.Serializer):
    target_email = serializers.EmailField(
        required=True,
        help_text=(
            "Email of the teammate who should complete setup on the inviter's behalf. Receives a "
            "PostHog-branded delegation invite granting admin-level membership on accept."
        ),
    )
    message = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=1000,
        help_text="Optional personal message included in the delegation email (up to 1000 characters).",
    )
    step_at_delegation = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=64,
        help_text="Onboarding step key the delegator was on when delegating, for analytics only.",
    )

    def validate_target_email(self, email: str) -> str:
        email = EmailNormalizer.normalize(email)
        reject_plus_addressed_email(email)
        reject_lookalike_email_characters(email)
        return email

    def validate_message(self, value: str | None) -> str | None:
        # Mirror the standard invite serializer's body validation so URLs / control chars
        # are rejected at the API boundary. Without this the invite still commits but
        # `send_invite` silently bails at task time, leaving the delegator stuck on the
        # "waiting for teammate" screen with no email ever delivered.
        return validate_message_body(value)


@extend_schema(extensions={"x-product": "core"})
class OrganizationInviteViewSet(
    TeamAndOrgViewSetMixin,
    mixins.DestroyModelMixin,
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "organization_member"
    serializer_class = OrganizationInviteSerializer
    queryset = OrganizationInvite.objects.all()
    lookup_field = "id"
    ordering = "-created_at"

    def dangerously_get_permissions(self):
        if self.action in ["create", "bulk", "delegate", "update", "partial_update"]:
            write_permissions = [
                permission()
                for permission in [
                    permissions.IsAuthenticated,
                    OrganizationMemberPermissions,
                    UserCanInvitePermission,
                    TimeSensitiveActionPermission,
                    APIScopePermission,
                ]
            ]
            return write_permissions

        if self.action == "destroy":
            # Only admins and owners can delete invites
            from posthog.permissions import OrganizationAdminWritePermissions

            delete_permissions = [
                permission()
                for permission in [
                    permissions.IsAuthenticated,
                    OrganizationMemberPermissions,
                    OrganizationAdminWritePermissions,
                    TimeSensitiveActionPermission,
                    APIScopePermission,
                ]
            ]
            return delete_permissions

        raise NotImplementedError()

    def safely_get_queryset(self, queryset):
        queryset = queryset.select_related("created_by").order_by(self.ordering)

        if self.action != "list":
            return queryset

        user = self.request.user
        if not user.is_authenticated:
            return queryset.none()

        highest_level = _highest_level_held(self.request, self.organization_id)
        if highest_level is None:
            return queryset.none()

        if highest_level < OrganizationMembership.Level.ADMIN and not self.organization.members_can_invite:
            return queryset.none()

        return queryset.filter(level__lte=highest_level)

    def get_throttles(self):
        # Apply invite-specific throttles only to actions that create invites,
        # so listing/deleting stays under the default throttles.
        base_throttles = super().get_throttles()
        if self.action in ("create", "bulk"):
            return [*base_throttles, OrganizationInviteBurstThrottle(), OrganizationInviteSustainedThrottle()]
        return base_throttles

    def create(self, request: request.Request, **kwargs) -> response.Response:
        data = cast(Any, request.data.copy())

        serializer = OrganizationInviteSerializer(
            data=data,
            context={**self.get_serializer_context()},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return response.Response(serializer.data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _delegation_flag_enabled(user: User) -> Optional[bool]:
        # Wrap feature_enabled in a short timeout so a slow/down flag service can't block
        # every delegation request. Timeout or exception → fail-open (None). Explicit False
        # disables the flow. The shared module-level executor caps total in-flight eval
        # threads — per-request executor creation would orphan one thread per slow eval
        # under sustained flag-service degradation.
        def _eval() -> Optional[bool]:
            return posthoganalytics.feature_enabled(
                "onboarding-delegation",
                str(user.distinct_id) if user.distinct_id else str(user.uuid),
                send_feature_flag_events=False,
            )

        # If the executor's queue is already saturated, every worker is blocked on a slow
        # upstream call. Skip the eval and fail-open immediately rather than queue more
        # work that the caller will abandon at the 1s timeout — that pattern grows the
        # queue without bound under sustained flag-service degradation.
        # noqa: SLF001 — accessing _work_queue is the documented way to introspect depth.
        try:
            queue_depth = _DELEGATION_FLAG_EXECUTOR._work_queue.qsize()
        except Exception:
            queue_depth = 0
        if queue_depth >= _DELEGATION_FLAG_MAX_QUEUE:
            return None

        try:
            return _DELEGATION_FLAG_EXECUTOR.submit(_eval).result(timeout=1.0)
        except Exception:
            # Includes concurrent.futures.TimeoutError, network errors, and any
            # internal posthoganalytics exception. Fail open — delegation should not
            # block on a degraded flag service.
            return None

    @extend_schema(
        request=OrganizationInviteDelegateSerializer,
        responses=OrganizationInviteSerializer,
    )
    @action(
        methods=["POST"],
        detail=False,
        required_scopes=["organization_member:write"],
        # Layer the per-user delegation cap (10/hour) on top of the standard invite burst /
        # sustained throttles so a tenant with N admin sessions can't bypass per-org caps
        # by hitting the delegation path instead of the regular invite path.
        throttle_classes=[
            OnboardingDelegationThrottle,
            OrganizationInviteBurstThrottle,
            OrganizationInviteSustainedThrottle,
        ],
    )
    def delegate(self, request: request.Request, **kwargs) -> response.Response:
        """
        Create an onboarding delegation invite: an admin-level invite flagged as a setup delegation.
        Sends a single dedicated delegation email and records the inviting user as having delegated.
        """
        user = cast(User, self.request.user)

        # Validate input first so malformed requests fail fast without paying the remote
        # feature-flag lookup latency. Email is normalized and message is body-validated
        # at the serializer layer (so URL/control-char rejection mirrors the regular invite path).
        input_serializer = OrganizationInviteDelegateSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        target_email = input_serializer.validated_data["target_email"]
        message = input_serializer.validated_data.get("message") or ""
        step_at_delegation = input_serializer.validated_data.get("step_at_delegation") or ""

        # Kill switch for the delegation flow. Wrapped in a tight timeout so a slow/down
        # flag service doesn't block every delegation request; a None or timeout result
        # means fail-open (delegation still works). Only an explicit False disables it.
        flag_enabled = self._delegation_flag_enabled(user)
        if flag_enabled is False:
            raise exceptions.PermissionDenied(
                "Onboarding delegation is currently disabled. Please finish setup yourself, or contact "
                "PostHog support if you need help.",
                code="delegation_disabled",
            )

        # Delegation invites grant ADMIN-level access on accept, so the caller must themselves
        # hold ADMIN or higher. Without this check, regular members could escalate an unrelated
        # account to admin via a delegation invite on orgs that allow members to invite.
        resource, subject = Resource.organization(self.organization.id), request_subject(request)
        if not authorization.check(resource=resource, action=Action.VIEW, subject=subject):
            raise exceptions.PermissionDenied("You must be a member of the organization to delegate setup.")
        if not authorization.check(resource=resource, action=Action.EDIT, subject=subject):
            raise exceptions.PermissionDenied(
                "Only organization admins can delegate setup, as delegation grants admin access."
            )

        # Self-delegation guard. `user.email == target_email` is sufficient: `target_email`
        # has been normalized and the comparison is case-insensitive via the normalizer.
        if bool(user.email) and EmailNormalizer.normalize(user.email) == target_email:
            raise exceptions.ValidationError("You cannot delegate setup to yourself.", code="self_delegation")

        # Delegation grants admin, so it must respect the same verified-domain rule as a normal invite.
        validate_invite_target_email_domain(self.organization, target_email)

        # Server-side gate: delegation only makes sense while the *target organization* is
        # still in onboarding. `user.team` points at the caller's current_team (which could
        # be in any org), so we query the teams of the organization we're delegating to.
        # Use exists() so Postgres can short-circuit instead of materializing every team row.
        target_already_onboarded = Team.objects.filter(
            Q(ingested_event=True) | Q(completed_snippet_onboarding=True),
            organization_id=self.organization_id,
        ).exists()
        if target_already_onboarded:
            raise exceptions.ValidationError(
                "Setup has already been completed — delegation is only available during initial onboarding.",
                code="onboarding_complete",
            )

        # Require email to be configured; otherwise the delegation quietly strands the
        # delegator on the "waiting for teammate" screen forever.
        if not is_email_available(with_absolute_urls=True):
            raise exceptions.ValidationError(
                "Email isn't configured on this instance, so we can't send a delegation invite.",
                code="email_not_configured",
            )

        # Idempotency: catch double-submits, tab re-plays, and TOCTOU races on the existing-invite
        # check by locking the delegator's row and re-reading their state inside the atomic block.
        # If a delegation is already in flight for this user, return the existing invite rather
        # than creating a duplicate (and emitting a second email).
        with transaction.atomic():
            # Serialize delegation decisions per organization so two admins can't concurrently
            # create competing setup-delegation invites for the same target email.
            Organization.objects.select_for_update().get(id=self.organization_id)
            locked_user = User.objects.select_for_update().get(pk=user.pk)

            existing_invite = get_existing_pending_delegation_invite(
                locked_user=locked_user, organization_id=self.organization_id
            )
            if existing_invite is not None:
                # If the previous delegation committed its DB rows but the email failed to
                # enqueue (broker outage at the time), emailing_attempt_made stays False.
                # Retry the email dispatch instead of silently returning the same invite
                # with no email ever having been sent.
                if not existing_invite.emailing_attempt_made:
                    schedule_delegation_side_effects(
                        invite_id=existing_invite.id,
                        distinct_id=str(user.distinct_id) if user.distinct_id else None,
                        target_email=target_email,
                        message=message,
                        step_at_delegation=step_at_delegation,
                        is_resubmit=True,
                    )
                serializer = OrganizationInviteSerializer(existing_invite, context=self.get_serializer_context())
                return response.Response(serializer.data, status=status.HTTP_200_OK)

            # Generic error on any pending-invite collision: leaks less about org membership
            # than distinct existing_member / existing_invite codes.
            already_known = OrganizationMembership.objects.filter(
                organization_id=self.organization_id,
                user__email__iexact=target_email,
            ).exists()
            pending_invite = OrganizationInviteManager._get_invites_for_user_org(
                organization_id=self.organization_id, target_email=target_email
            ).first()
            if already_known or pending_invite is not None:
                # The user-facing copy stays generic to avoid leaking org membership, but log
                # the actual blocker for support so they can tell a delegator their delegation
                # is being held up by an unrelated MEMBER invite vs. an existing membership.
                logger.info(
                    "delegation_collision",
                    organization_id=str(self.organization_id),
                    delegator_user_id=user.id,
                    blocker="existing_membership" if already_known else "pending_invite",
                    pending_invite_id=str(pending_invite.id) if pending_invite is not None else None,
                    pending_invite_is_setup_delegation=(
                        pending_invite.is_setup_delegation if pending_invite is not None else None
                    ),
                )
                raise exceptions.ValidationError(
                    "We can't send a delegation invite to this email — cancel any existing invite or ask a different teammate.",
                    code="cannot_delegate_to_email",
                )

            invite = OrganizationInvite.objects.create(
                organization_id=self.organization_id,
                created_by=user,
                target_email=target_email,
                message=message,
                level=OrganizationMembership.Level.ADMIN,
                is_setup_delegation=True,
            )
            set_delegated_state(locked_user=locked_user, invite=invite, organization_id=self.organization_id)

            schedule_delegation_side_effects(
                invite_id=invite.id,
                distinct_id=str(user.distinct_id) if user.distinct_id else None,
                target_email=target_email,
                message=message,
                step_at_delegation=step_at_delegation,
            )

        serializer = OrganizationInviteSerializer(invite, context=self.get_serializer_context())
        return response.Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "source",
                OpenApiTypes.STR,
                required=False,
                description="UI entry point that opened the invite form, as a snake_case key (e.g. `dashboard_sharing`). Recorded for analytics only.",
            ),
            OpenApiParameter(
                "access_configured",
                OpenApiTypes.BOOL,
                required=False,
                description="Whether the inviter configured the invitees' access before sending (`true`) or skipped that step (`false`). Leave out when the form offered no access step. Recorded for analytics only.",
            ),
        ]
    )
    @action(
        methods=["POST"],
        detail=False,
        required_scopes=["organization_member:write"],
        permission_classes=[UserCanInvitePermission],
    )
    def bulk(self, request: request.Request, **kwargs) -> response.Response:
        data = cast(Any, request.data)
        user = cast(User, self.request.user)
        current_url = request.headers.get("Referer")
        session_id = request.headers.get("X-Posthog-Session-Id")
        invite_source = parse_invite_source(request.query_params.get("source"))
        invite_access_configured = parse_invite_access_configured(request.query_params.get("access_configured"))
        if user.distinct_id:
            posthoganalytics.capture(
                distinct_id=str(user.distinct_id),
                event="bulk invite attempted",
                properties={
                    "invitees_count": len(data),
                    "$current_url": current_url,
                    "$session_id": session_id,
                    **({"invite_source": invite_source} if invite_source else {}),
                    **(
                        {"invite_access_configured": invite_access_configured}
                        if invite_access_configured is not None
                        else {}
                    ),
                },
            )
        if not isinstance(data, list):
            raise exceptions.ValidationError("This endpoint needs an array of data for bulk invite creation.")
        if len(data) > 20:
            raise exceptions.ValidationError(
                "A maximum of 20 invites can be sent in a single request.",
                code="max_length",
            )

        serializer = OrganizationInviteSerializer(
            data=data,
            many=True,
            context={
                **self.get_serializer_context(),
                "bulk_create": True,
                "current_url": current_url,
                "session_id": session_id,
                "invite_source": invite_source,
                "invite_access_configured": invite_access_configured,
            },
        )
        if not serializer.is_valid():
            raise first_bulk_invite_error(cast(list[Any], serializer.errors))
        serializer.save()

        organization = Organization.objects.get(id=self.organization_id)
        report_bulk_invited(
            cast(User, self.request.user),
            invitee_count=len(serializer.validated_data),
            name_count=sum(1 for invite in serializer.validated_data if invite.get("first_name")),
            current_invite_count=organization.active_invites.count(),
            current_member_count=organization.memberships.count(),
            email_available=is_email_available(),
            current_url=current_url,
            session_id=session_id,
            invite_source=invite_source,
            invite_access_configured=invite_access_configured,
        )

        return response.Response(serializer.data, status=status.HTTP_201_CREATED)

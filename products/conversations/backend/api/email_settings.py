"""Email channel settings API for connect/disconnect flows."""

import uuid
import secrets
import unicodedata
from email.utils import formataddr, make_msgid
from enum import StrEnum
from functools import lru_cache
from hashlib import sha256
from typing import cast

from django.conf import settings
from django.core import exceptions, mail
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

import structlog
from disposable_email_domains import blocklist as disposable_email_domains_list
from drf_spectacular.utils import OpenApiResponse, extend_schema
from free_email_domains import whitelist as free_email_domains_list
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.api.mixins import ResponseDeclaration, ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import SessionAuthentication
from posthog.dataclasses import frozen
from posthog.email import EmailMessage, is_smtp_email_service_available
from posthog.helpers.email_utils import email_domain
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User
from posthog.rate_limit import EmailForwardingChallengeThrottle, EmailSendTestThrottle, EmailVerifyDomainThrottle

from products.conversations.backend.mailgun import (
    MailgunDnsRecords,
    MailgunDomainConflict,
    MailgunDomainNotRegistered,
    MailgunError,
    MailgunNotConfigured,
    add_domain as mailgun_add_domain,
    delete_domain as mailgun_delete_domain,
    get_domain as mailgun_get_domain,
    mime_bytes_with_crlf,
    send_mime,
    verify_domain as mailgun_verify_domain,
)
from products.conversations.backend.models import (
    SENDER_NAME_AUTHOR_PLACEHOLDER,
    EmailChannel,
    EmailChannelConnectionStatus,
    EmailChannelKind,
    EmailChannelSetup,
    EmailChannelSetupProvider,
)
from products.conversations.backend.models.team_conversations_email_config import (
    MAX_CUSTOMER_COMMUNICATION_CHANNELS_PER_TEAM,
    MAX_EMAIL_CONFIGS_PER_TEAM,
    MAX_PENDING_CUSTOMER_COMMUNICATION_CHANNELS_PER_OWNER,
)
from products.conversations.backend.permissions import IsConversationsAdmin
from products.conversations.backend.services.email_channel_setup import (
    CUSTOMER_EMAIL_SETUP_TTL,
    FORWARDING_CHALLENGE_HEADER,
    create_forwarding_challenge,
)

logger = structlog.get_logger(__name__)

SHARED_EMAIL_DOMAIN_ERROR = (
    "We can't send support email from {domain}. Sending needs DNS records on a domain you own, "
    "so use an address like support@yourcompany.com."
)
MAILGUN_DOMAIN_REGISTERED_ELSEWHERE_ERROR = (
    "{domain} is already registered with another Mailgun account. If that registration is no longer needed, "
    "remove it and try again. If you cannot find it, contact Mailgun support."
)
MAILGUN_DOMAIN_CONFLICT_ERROR = (
    "{domain} is already registered with Mailgun, but PostHog could not safely reuse it. Contact PostHog support."
)
MAILGUN_DOMAIN_CHECK_FAILED_ERROR = (
    "PostHog could not check the existing Mailgun registration for {domain}. Try again. "
    "If it keeps happening, contact PostHog support."
)

FORWARDING_CHALLENGE_BASE_COOLDOWN_SECONDS = 30
FORWARDING_CHALLENGE_MAX_COOLDOWN_SECONDS = 60 * 60
FORWARDING_CHALLENGE_MAX_SEND_ATTEMPTS = 8


class MailgunDomainReclaimBlocker(StrEnum):
    CHANNEL_CREATED = "channel_created"
    REGISTERED_TO_ANOTHER_ACCOUNT = "registered_to_another_account"
    REGISTRATION_NOT_RECLAIMABLE = "registration_not_reclaimable"
    LOOKUP_FAILED = "lookup_failed"
    REWRITE_FAILED = "rewrite_failed"


@frozen
class ForwardingChallengeRateLimitKeys:
    cooldown: str
    attempts: str


@frozen
class ResolvedEmailConfig:
    user: User
    team: Team
    config: EmailChannel


@frozen
class PendingCustomerEmailSetup:
    user: User
    team: Team
    channel: EmailChannel
    setup: EmailChannelSetup


def _forwarding_challenge_rate_limit_keys(recipient: str) -> ForwardingChallengeRateLimitKeys:
    recipient_hash = sha256(recipient.strip().lower().encode()).hexdigest()
    key_prefix = f"customer-email-forwarding-challenge:{recipient_hash}"
    return ForwardingChallengeRateLimitKeys(
        cooldown=f"{key_prefix}:cooldown",
        attempts=f"{key_prefix}:attempts",
    )


def _forwarding_challenge_cooldown_seconds(attempt_count: int) -> int:
    return min(
        FORWARDING_CHALLENGE_BASE_COOLDOWN_SECONDS * (2**attempt_count),
        FORWARDING_CHALLENGE_MAX_COOLDOWN_SECONDS,
    )


def _set_email_enabled(team: Team, *, enabled: bool) -> None:
    """Atomically set email_enabled on the team. Must run inside transaction.atomic()."""
    t = Team.objects.select_for_update().get(id=team.id)
    s = t.conversations_settings or {}
    s["email_enabled"] = enabled
    t.conversations_settings = s
    t.save(update_fields=["conversations_settings"])


def _get_config_for_team(config_id: uuid.UUID, team: Team) -> EmailChannel | None:
    """Look up a config by id scoped to team. Returns None if not found."""
    return EmailChannel.objects.filter(id=config_id, team=team).first()


def _is_organization_admin(user: User, team: Team) -> bool:
    return (
        OrganizationMembership.objects.with_effective_level()
        .filter(
            organization_id=team.organization_id,
            user=user,
            resolved_level__gte=OrganizationMembership.Level.ADMIN,
        )
        .exists()
    )


def _resolve_config(user: User, team: Team, config_id: uuid.UUID) -> ResolvedEmailConfig | Response:
    config = _get_config_for_team(config_id, team)
    if not config:
        return Response({"error": "Email config not found"}, status=404)

    return ResolvedEmailConfig(user=user, team=team, config=config)


def _resolve_config_from_request(request: Request, user: User, team: Team) -> ResolvedEmailConfig | Response:
    id_serializer = ConfigIdSerializer(data=request.data)
    id_serializer.is_valid(raise_exception=True)
    return _resolve_config(user, team, id_serializer.validated_data["config_id"])


def _resolve_pending_customer_email_setup(
    request: ValidatedRequest, user: User, team: Team
) -> PendingCustomerEmailSetup | Response:
    channel = (
        EmailChannel.objects.select_for_update()
        .filter(
            id=request.validated_data["config_id"],
            team=team,
            kind=EmailChannelKind.CUSTOMER_COMMUNICATION,
            owner=user,
        )
        .first()
    )
    if channel is None:
        return Response({"error": "Email config not found"}, status=404)
    if channel.connection_status != EmailChannelConnectionStatus.PENDING_CONFIRMATION:
        return Response({"error": "This forwarding setup is not pending confirmation."}, status=400)

    setup = EmailChannelSetup.objects.for_team(team.id).select_for_update().filter(channel=channel).first()
    if setup is None:
        return Response({"error": "This forwarding setup is no longer available."}, status=400)
    if setup.expires_at <= timezone.now():
        setup.delete()
        channel.connection_status = EmailChannelConnectionStatus.CONFIRMATION_EXPIRED
        channel.save(update_fields=["connection_status"])
        return Response({"error": "This forwarding setup expired. Add the email again to restart."}, status=400)

    return PendingCustomerEmailSetup(user=user, team=team, channel=channel, setup=setup)


def _config_to_dict(config: EmailChannel, inbound_domain: str | None = None) -> dict[str, object]:
    forwarding_address = f"team-{config.inbound_token}@{inbound_domain}" if inbound_domain else None
    setup: EmailChannelSetup | None
    try:
        setup = config.setup
    except EmailChannelSetup.DoesNotExist:
        setup = None
    return {
        "id": config.id,
        "kind": config.kind,
        "owner_id": config.owner_id,
        "from_email": config.from_email,
        "from_name": config.from_name,
        "sender_name_template": config.sender_name_template,
        "forwarding_address": forwarding_address,
        "domain": config.domain,
        "domain_verified": config.domain_verified,
        "dns_records": config.dns_records,
        "trusted_relay_sender": config.trusted_relay_sender,
        "is_default": config.is_default,
        "connection_status": config.connection_status,
        "setup_expires_at": setup.expires_at if setup is not None else None,
        "confirmation_available": bool(setup and setup.confirmation_action),
    }


def _expire_customer_email_setups(*, team: Team, owner: User) -> None:
    now = timezone.now()
    expired_channel_ids = list(
        EmailChannelSetup.objects.for_team(team.id)
        .filter(channel__owner=owner, expires_at__lte=now)
        .values_list("channel_id", flat=True)
    )
    if not expired_channel_ids:
        return
    with transaction.atomic():
        EmailChannelSetup.objects.for_team(team.id).filter(
            channel_id__in=expired_channel_ids,
            expires_at__lte=now,
        ).delete()
        EmailChannel.objects.filter(
            team=team,
            owner=owner,
            id__in=expired_channel_ids,
            connection_status=EmailChannelConnectionStatus.PENDING_CONFIRMATION,
        ).update(connection_status=EmailChannelConnectionStatus.CONFIRMATION_EXPIRED)


def _release_expired_customer_email_reservation(*, from_email: str) -> None:
    channel = (
        EmailChannel.objects.select_for_update()
        .filter(
            from_email=from_email,
            kind=EmailChannelKind.CUSTOMER_COMMUNICATION,
        )
        .first()
    )
    if channel is None or channel.connection_status == EmailChannelConnectionStatus.ACTIVE:
        return

    setup = EmailChannelSetup.objects.for_team(channel.team_id).filter(channel=channel).first()

    setup_expired = setup is None or setup.expires_at <= timezone.now()
    if channel.connection_status == EmailChannelConnectionStatus.CONFIRMATION_EXPIRED or setup_expired:
        channel.delete()


def _release_domain_if_unused(team: Team, domain: str) -> None:
    """Best-effort removal of a Mailgun registration that no support config uses.

    Customer communication channels only receive captured mail, so they do not
    own Mailgun sending-domain registrations. The support connect that loses a
    concurrent race can re-register on its next verify.
    """
    if EmailChannel.objects.filter(domain=domain, kind=EmailChannelKind.SUPPORT).exists():
        return
    try:
        mailgun_delete_domain(domain)
    except Exception:
        logger.exception("email_connect_release_domain_failed", team_id=team.id, domain=domain)


def _try_reclaim_stranded_domain(team: Team, domain: str) -> MailgunDnsRecords | MailgunDomainReclaimBlocker:
    """Recover a domain stranded in our Mailgun account with no support config referencing it.

    A connect that registered the domain but failed to persist a config, or a
    disconnect whose Mailgun delete failed, leaves such a registration behind —
    and every reconnect then fails with a domain conflict. Reclaiming is only
    safe while Mailgun cannot verify the domain: in that state it cannot send,
    and re-registering issues fresh DNS records, so whoever reclaims it still
    has to prove DNS control. Verified (or disabled) domains are left for
    operators to reconcile.

    Returns fresh DNS records when the domain was reclaimed, or the reason the
    conflict still stands.
    """
    if EmailChannel.objects.filter(domain=domain, kind=EmailChannelKind.SUPPORT).exists():
        return MailgunDomainReclaimBlocker.CHANNEL_CREATED

    # Decision phase (reads only). A lookup/verify failure here must leave the
    # original conflict standing, not delete anything.
    try:
        mg_domain = mailgun_get_domain(domain)
        if mg_domain is None:
            # Not in our account — the domain is claimed by another Mailgun account.
            return MailgunDomainReclaimBlocker.REGISTERED_TO_ANOTHER_ACCOUNT

        state = mg_domain.get("state")
        if state != "unverified":
            # A stranded domain can sit "active" long after its DNS records were
            # removed — re-verify before treating it as genuinely in use.
            state = mailgun_verify_domain(domain).get("state")
    except Exception:
        logger.exception("email_connect_reclaim_lookup_failed", team_id=team.id, domain=domain)
        return MailgunDomainReclaimBlocker.LOOKUP_FAILED

    if state != "unverified":
        return MailgunDomainReclaimBlocker.REGISTRATION_NOT_RECLAIMABLE

    # Re-check immediately before the destructive delete. A concurrent connect for the
    # same brand-new domain may have registered it and be persisting a config since our
    # first check (Mailgun calls run outside the team-row lock by design). This narrows
    # — does not close — that window, but the read-only decision phase above is where
    # most of the latency sits, so the remaining window is small.
    if EmailChannel.objects.filter(domain=domain, kind=EmailChannelKind.SUPPORT).exists():
        return MailgunDomainReclaimBlocker.CHANNEL_CREATED

    # Mutation phase. If the delete lands but the re-add fails, the stale registration
    # is already gone, so the next connect registers the now-absent domain cleanly. Emit
    # a distinct signal so that half-completed state is diagnosable.
    try:
        mailgun_delete_domain(domain)
        dns_records = mailgun_add_domain(domain)
    except Exception:
        logger.exception("email_connect_reclaim_rewrite_failed", team_id=team.id, domain=domain)
        return MailgunDomainReclaimBlocker.REWRITE_FAILED

    logger.info("email_connect_reclaimed_stranded_domain", team_id=team.id, domain=domain)
    return dns_records


def _reregister_expired_sibling_domain(team: Team, domain: str) -> MailgunDnsRecords | None:
    """Register an unverified sibling's domain again when Mailgun no longer has it.

    The Mailgun domain cleanup removes the registration of a setup that never verified, but keeps its
    channels. A new registration gets new DNS records, so every channel on the domain gets them too.
    Returns None when the sibling's records still apply. Raises when Mailgun fails, because the
    sibling's records are no longer valid.
    """
    try:
        if mailgun_get_domain(domain) is not None:
            return None
        dns_records = mailgun_add_domain(domain)
    except MailgunNotConfigured:
        return None

    EmailChannel.objects.filter(
        team__organization_id=team.organization_id, domain=domain, kind=EmailChannelKind.SUPPORT
    ).update(dns_records=dns_records)
    logger.info("email_connect_reregistered_expired_domain", team_id=team.id, domain=domain)
    return dns_records


class EmailChannelKindQuerySerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=EmailChannelKind.choices,
        default=EmailChannelKind.SUPPORT,
        required=False,
        help_text="Email channel kind to return. Defaults to support channels.",
    )


def _clean_from_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise serializers.ValidationError("Display name cannot be blank.")
    # The email header policy refuses any value that splitlines() breaks, which includes
    # U+2028 and U+0085. A stored name like that makes every reply on the channel fail to build.
    if len(value.splitlines()) > 1 or any(unicodedata.category(c) == "Cc" for c in value):
        raise serializers.ValidationError("Display name cannot contain line breaks or control characters.")
    return value


class EmailConnectSerializer(serializers.Serializer):
    from_email = serializers.EmailField(help_text="Email address that receives forwarded mail and sends replies.")
    from_name = serializers.CharField(max_length=255, help_text="Display name used for outbound email.")
    kind = serializers.ChoiceField(
        choices=EmailChannelKind.choices,
        default=EmailChannelKind.SUPPORT,
        required=False,
        help_text="Whether the address handles support or customer communication.",
    )
    owner_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Organization member who owns a customer communication channel. Must be omitted for support.",
    )

    def validate_from_email(self, value: str) -> str:
        return value.lower()

    def validate_from_name(self, value: str) -> str:
        return _clean_from_name(value)

    def validate(self, attrs: dict) -> dict:
        kind = attrs.get("kind", EmailChannelKind.SUPPORT)
        owner_id = attrs.get("owner_id")
        if kind == EmailChannelKind.CUSTOMER_COMMUNICATION and owner_id is None:
            raise serializers.ValidationError({"owner_id": "Owner is required for customer communication channels."})
        if kind == EmailChannelKind.SUPPORT and owner_id is not None:
            raise serializers.ValidationError({"owner_id": "Support channels cannot have an owner."})
        return attrs


class ConfigIdSerializer(serializers.Serializer):
    config_id = serializers.UUIDField(help_text="Email channel ID.")


class EmailSetTrustedRelaySerializer(ConfigIdSerializer):
    trusted_relay_sender = serializers.EmailField(
        allow_blank=True,
        max_length=254,
        help_text="Exact sender address of a trusted email relay. Leave blank to disable relay requester recovery.",
    )

    def validate_trusted_relay_sender(self, value: str) -> str:
        return value.strip().lower()


class EmailSetDisplayNameSerializer(ConfigIdSerializer):
    from_name = serializers.CharField(max_length=255, help_text="Display name used for outbound email.")

    def validate_from_name(self, value: str) -> str:
        return _clean_from_name(value)


class EmailSetSenderNameTemplateSerializer(ConfigIdSerializer):
    sender_name_template = serializers.CharField(
        max_length=255,
        allow_blank=True,
        help_text=(
            "Sender name for replies a person writes. Must contain `{author_first_name}`, "
            "which becomes the first name of the person who replied, for example "
            "`{author_first_name} at Acme`. Replies no person wrote use the channel display name. "
            "Leave blank to use the channel display name for every reply."
        ),
    )

    def validate_sender_name_template(self, value: str) -> str:
        value = value.strip()
        if not value:
            return value
        if SENDER_NAME_AUTHOR_PLACEHOLDER not in value:
            raise serializers.ValidationError(f"Include {SENDER_NAME_AUTHOR_PLACEHOLDER} in the sender name.")
        if {"{", "}"} & set(value.replace(SENDER_NAME_AUTHOR_PLACEHOLDER, "")):
            raise serializers.ValidationError(f"{SENDER_NAME_AUTHOR_PLACEHOLDER} is the only supported placeholder.")
        if len(value.splitlines()) > 1 or any(unicodedata.category(c) == "Cc" for c in value):
            raise serializers.ValidationError("Sender name cannot contain line breaks or control characters.")
        return value


class EmailDnsRecordSerializer(serializers.Serializer):
    record_type = serializers.CharField(required=False, allow_blank=True, help_text="DNS record type.")
    name = serializers.CharField(required=False, allow_blank=True, help_text="DNS record hostname.")
    value = serializers.CharField(required=False, allow_blank=True, help_text="DNS record value.")
    valid = serializers.CharField(required=False, allow_blank=True, help_text="Mailgun verification status.")


class EmailDnsRecordsSerializer(serializers.Serializer):
    sending_dns_records = EmailDnsRecordSerializer(
        many=True,
        required=False,
        help_text="DNS records required for outbound sending.",
    )


class EmailChannelConfigSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Email channel ID.")
    kind = serializers.ChoiceField(
        choices=EmailChannelKind.choices,
        read_only=True,
        help_text="Whether the channel handles support or customer communication.",
    )
    owner_id = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="User who owns a customer communication channel, or null for support.",
    )
    from_email = serializers.EmailField(read_only=True, help_text="Sender and forwarding source email address.")
    from_name = serializers.CharField(read_only=True, help_text="Outbound sender display name.")
    sender_name_template = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Sender name for replies a person writes, with `{author_first_name}`. Blank uses the display name.",
    )
    forwarding_address = serializers.EmailField(
        read_only=True,
        allow_null=True,
        help_text="PostHog address to configure as a forwarding destination.",
    )
    domain = serializers.CharField(read_only=True, help_text="Sending domain registered with Mailgun.")
    domain_verified = serializers.BooleanField(read_only=True, help_text="Whether Mailgun verified the domain.")
    dns_records = EmailDnsRecordsSerializer(
        read_only=True,
        allow_null=True,
        help_text="DNS records required to verify the sending domain.",
    )
    trusted_relay_sender = serializers.EmailField(
        read_only=True,
        allow_blank=True,
        help_text="Exact sender address trusted to supply the customer in X-PostHog-Requester or Reply-To.",
    )
    is_default = serializers.BooleanField(
        read_only=True,
        help_text="Whether this support channel is the team's fallback sender.",
    )
    connection_status = serializers.ChoiceField(
        choices=EmailChannelConnectionStatus.choices,
        read_only=True,
        help_text="Whether forwarding setup is pending, active, or expired.",
    )
    setup_expires_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the pending forwarding setup expires.",
    )
    confirmation_available = serializers.BooleanField(
        read_only=True,
        help_text="Whether an authenticated forwarding confirmation is ready for the owner.",
    )


class EmailStatusResponseSerializer(serializers.Serializer):
    configs = EmailChannelConfigSerializer(many=True, read_only=True, help_text="Connected email channels.")


class EmailConnectResponseSerializer(serializers.Serializer):
    ok = serializers.BooleanField(read_only=True, help_text="Whether the channel was connected.")
    config = EmailChannelConfigSerializer(read_only=True, help_text="Connected email channel.")


class EmailChannelErrorSerializer(serializers.Serializer):
    error = serializers.CharField(read_only=True, help_text="Reason the request failed.")


class EmailChannelOperationResponseSerializer(serializers.Serializer):
    ok = serializers.BooleanField(read_only=True, help_text="Whether the operation succeeded.")


class EmailConfirmForwardingResponseSerializer(EmailChannelOperationResponseSerializer):
    confirmation_url = serializers.URLField(
        read_only=True,
        help_text="Authenticated Google forwarding confirmation URL. Opening it does not verify forwarding to PostHog.",
    )


class EmailSendTestResponseSerializer(EmailChannelOperationResponseSerializer):
    sent_to = serializers.EmailField(read_only=True, help_text="Address that received the test email.")


class EmailVerifyDomainResponseSerializer(serializers.Serializer):
    domain_verified = serializers.BooleanField(read_only=True, help_text="Whether Mailgun verified the domain.")
    dns_records = EmailDnsRecordsSerializer(read_only=True, help_text="DNS records required to verify the domain.")


_SUPPORT_CHANNEL_SETTING_RESPONSES: dict[int, ResponseDeclaration] = {
    200: EmailChannelOperationResponseSerializer,
    400: OpenApiResponse(response=EmailChannelErrorSerializer),
    404: OpenApiResponse(response=EmailChannelErrorSerializer),
}


def _resolve_support_config(
    request: ValidatedRequest, user: User, team: Team, not_support_error: str
) -> ResolvedEmailConfig | Response:
    result = _resolve_config(user, team, request.validated_data["config_id"])
    if isinstance(result, ResolvedEmailConfig) and result.config.kind != EmailChannelKind.SUPPORT:
        return Response({"error": not_support_error}, status=400)
    return result


class _SessionOnlyPermission(BasePermission):
    # "INTERNAL" only rejects scoped tokens, so impersonation JWTs would still pass APIScopePermission
    # without a web session.
    message = "Email channel settings are only available in the web app."

    def has_permission(self, request: Request, view: APIView) -> bool:
        return isinstance(request.successful_authenticator, SessionAuthentication)


# The project comes from the URL, never from `user.current_team`: that is the project the user last opened in any
# tab, so it can differ from the settings page the user is on. The mixin's TeamMemberAccessPermission checks access
# to the routed project, and IsConversationsAdmin gates on the routed project's organization.
class EmailChannelViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    # Settings-only, session-auth endpoints, not exposed as a public API scope.
    scope_object = "INTERNAL"
    permission_classes = [_SessionOnlyPermission]

    @lru_cache(maxsize=1)  # noqa: B019
    def _get_team_from_request(self) -> Team | None:
        # Never allow a public project token in query or form params to redirect away from the URL team.
        return None

    def _user(self) -> User:
        return cast(User, self.request.user)

    @extend_schema(
        tags=["conversations"],
        parameters=[EmailChannelKindQuerySerializer],
        responses={
            200: EmailStatusResponseSerializer,
            400: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["get"])
    def status(self, request: Request, *args, **kwargs) -> Response:
        """Return connected email channels for the project."""
        user, team = self._user(), self.team

        query_serializer = EmailChannelKindQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        kind = query_serializer.validated_data["kind"]
        configs = EmailChannel.objects.filter(team=team, kind=kind)
        if kind == EmailChannelKind.CUSTOMER_COMMUNICATION:
            _expire_customer_email_setups(team=team, owner=user)
            configs = configs.filter(owner=user)
        configs = configs.select_related("setup").order_by("created_at")
        inbound_domain = settings.CONVERSATIONS_EMAIL_INBOUND_DOMAIN

        return Response({"configs": [_config_to_dict(c, inbound_domain) for c in configs]})

    @extend_schema(
        tags=["conversations"],
        request=EmailConnectSerializer,
        responses={
            200: EmailConnectResponseSerializer,
            400: OpenApiResponse(response=EmailChannelErrorSerializer),
            403: OpenApiResponse(response=EmailChannelErrorSerializer),
            409: OpenApiResponse(response=EmailChannelErrorSerializer),
            502: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["post"])
    def connect(self, request: Request, *args, **kwargs) -> Response:
        """Connect a support or customer communication email address to the project."""
        user, team = self._user(), self.team

        serializer = EmailConnectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        from_email: str = serializer.validated_data["from_email"]
        from_name: str = serializer.validated_data["from_name"]
        kind: str = serializer.validated_data["kind"]
        owner: User | None = None
        is_admin = _is_organization_admin(user, team)
        if kind == EmailChannelKind.SUPPORT:
            if not is_admin:
                return Response({"error": "Only organization admins can manage support email channels."}, status=403)
        else:
            membership = (
                OrganizationMembership.objects.filter(
                    organization_id=team.organization_id,
                    user_id=serializer.validated_data["owner_id"],
                    user__is_active=True,
                )
                .select_related("user")
                .first()
            )
            if membership is None:
                return Response({"error": "Owner must be an active member of this organization."}, status=400)
            owner = membership.user
            if owner.id != user.id and not is_admin:
                return Response({"error": "You can only connect your own email address."}, status=403)

        domain = email_domain(from_email)
        if domain is None:
            return Response({"error": "Enter a valid email address, like hello@example.com."}, status=400)
        inbound_domain = settings.CONVERSATIONS_EMAIL_INBOUND_DOMAIN
        if not inbound_domain:
            return Response(
                {"error": "Email inbound domain not configured. Set CONVERSATIONS_EMAIL_INBOUND_DOMAIN."},
                status=400,
            )

        sibling: EmailChannel | None = None
        dns_records: MailgunDnsRecords = {}
        if kind == EmailChannelKind.SUPPORT:
            # A shared provider domain can never pass DNS verification, so Mailgun would reject it
            # later with a message about the domain being claimed by someone else. Customer
            # communication channels are exempt: they forward mail instead of sending from it.
            if domain in free_email_domains_list or domain in disposable_email_domains_list:
                return Response({"error": SHARED_EMAIL_DOMAIN_ERROR.format(domain=domain)}, status=400)

            if (
                EmailChannel.objects.filter(domain=domain, kind=EmailChannelKind.SUPPORT)
                .exclude(team__organization_id=team.organization_id)
                .exists()
            ):
                return Response({"error": "This domain is already in use by another organization."}, status=409)

            sibling = (
                EmailChannel.objects.filter(
                    team__organization_id=team.organization_id,
                    domain=domain,
                    kind=EmailChannelKind.SUPPORT,
                )
                .order_by("-domain_verified", "created_at")
                .first()
            )
            if sibling:
                dns_records = sibling.dns_records
                if not sibling.domain_verified:
                    try:
                        dns_records = _reregister_expired_sibling_domain(team, domain) or dns_records
                    except Exception:
                        logger.exception(
                            "email_connect_reregister_expired_domain_failed", team_id=team.id, domain=domain
                        )
                        return Response(
                            {"error": "Failed to register domain for sending. Please try again later."},
                            status=502,
                        )
            else:
                try:
                    dns_records = mailgun_add_domain(domain)
                except MailgunNotConfigured:
                    logger.info("email_connect_mailgun_not_configured", team_id=team.id, domain=domain)
                    return Response({"error": "Mailgun API key not configured"}, status=400)
                except MailgunDomainConflict as e:
                    reclaim_result = _try_reclaim_stranded_domain(team, domain)
                    if isinstance(reclaim_result, MailgunDomainReclaimBlocker):
                        logger.info(
                            "email_connect_mailgun_domain_conflict",
                            team_id=team.id,
                            domain=domain,
                            error=str(e),
                            mailgun_status=e.status_code,
                            mailgun_message=e.provider_message,
                            conflict_reason=reclaim_result.value,
                        )
                        if reclaim_result in {
                            MailgunDomainReclaimBlocker.LOOKUP_FAILED,
                            MailgunDomainReclaimBlocker.REWRITE_FAILED,
                        }:
                            error_message = MAILGUN_DOMAIN_CHECK_FAILED_ERROR
                            response_status = 502
                        elif reclaim_result == MailgunDomainReclaimBlocker.REGISTERED_TO_ANOTHER_ACCOUNT:
                            error_message = MAILGUN_DOMAIN_REGISTERED_ELSEWHERE_ERROR
                            response_status = 409
                        else:
                            error_message = MAILGUN_DOMAIN_CONFLICT_ERROR
                            response_status = 409
                        return Response(
                            {"error": error_message.format(domain=domain)},
                            status=response_status,
                        )
                    dns_records = reclaim_result
                except Exception:
                    logger.exception("email_connect_mailgun_add_domain_failed", team_id=team.id, domain=domain)
                    return Response(
                        {"error": "Failed to register domain for sending. Please try again later."},
                        status=502,
                    )

        config: EmailChannel | None = None
        failure: Response | None = None
        try:
            with transaction.atomic():
                # Lock team row to serialize concurrent connects and enforce the config limit
                Team.objects.select_for_update().get(id=team.id)

                if kind == EmailChannelKind.CUSTOMER_COMMUNICATION:
                    _release_expired_customer_email_reservation(from_email=from_email)

                channels = EmailChannel.objects.filter(team=team, kind=kind)
                if kind == EmailChannelKind.CUSTOMER_COMMUNICATION:
                    current_count = channels.exclude(
                        connection_status=EmailChannelConnectionStatus.CONFIRMATION_EXPIRED
                    ).count()
                    pending_owner_count = channels.filter(
                        owner=owner,
                        connection_status=EmailChannelConnectionStatus.PENDING_CONFIRMATION,
                    ).count()
                else:
                    current_count = channels.count()
                    pending_owner_count = 0

                max_channels = (
                    MAX_EMAIL_CONFIGS_PER_TEAM
                    if kind == EmailChannelKind.SUPPORT
                    else MAX_CUSTOMER_COMMUNICATION_CHANNELS_PER_TEAM
                )
                if pending_owner_count >= MAX_PENDING_CUSTOMER_COMMUNICATION_CHANNELS_PER_OWNER:
                    failure = Response(
                        {
                            "error": f"You can have up to {MAX_PENDING_CUSTOMER_COMMUNICATION_CHANNELS_PER_OWNER} "
                            "email addresses awaiting confirmation. Finish or disconnect one before adding another."
                        },
                        status=400,
                    )
                elif current_count >= max_channels:
                    channel_name = "support" if kind == EmailChannelKind.SUPPORT else "customer communication"
                    failure = Response(
                        {"error": f"Maximum of {max_channels} {channel_name} email addresses per team."},
                        status=400,
                    )
                else:
                    config = EmailChannel.objects.create(
                        team=team,
                        kind=kind,
                        owner=owner,
                        inbound_token=secrets.token_hex(16),
                        from_email=from_email,
                        from_name=from_name,
                        domain=domain,
                        dns_records=dns_records,
                        domain_verified=sibling.domain_verified if sibling else False,
                        is_default=kind == EmailChannelKind.SUPPORT and current_count == 0,
                        connection_status=(
                            EmailChannelConnectionStatus.ACTIVE
                            if kind == EmailChannelKind.SUPPORT
                            else EmailChannelConnectionStatus.PENDING_CONFIRMATION
                        ),
                    )
                    if kind == EmailChannelKind.SUPPORT:
                        _set_email_enabled(team, enabled=True)
                    else:
                        EmailChannelSetup.objects.for_team(team.id).create(
                            team=team,
                            channel=config,
                            provider=EmailChannelSetupProvider.GOOGLE,
                            expires_at=timezone.now() + CUSTOMER_EMAIL_SETUP_TTL,
                        )
        except IntegrityError:
            failure = Response({"error": "This email address is already connected."}, status=409)

        if config is None:
            # Failure responses are deferred to here so the Mailgun cleanup call
            # doesn't run inside the atomic block while the team row is locked.
            if kind == EmailChannelKind.SUPPORT and not sibling:
                _release_domain_if_unused(team, domain)
            assert failure is not None
            return failure

        logger.info(
            "email_channel_connected",
            team_id=team.id,
            domain=domain,
            from_email=from_email,
            config_id=config.id,
            kind=config.kind,
            owner_id=config.owner_id,
            user_id=user.id,
        )

        return Response({"ok": True, "config": _config_to_dict(config, inbound_domain)})

    @extend_schema(
        tags=["conversations"],
        request=ConfigIdSerializer,
        responses={
            200: EmailVerifyDomainResponseSerializer,
            400: OpenApiResponse(response=EmailChannelErrorSerializer),
            404: OpenApiResponse(response=EmailChannelErrorSerializer),
            502: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(
        detail=False,
        methods=["post"],
        permission_classes=[_SessionOnlyPermission, IsConversationsAdmin],
        throttle_classes=[EmailVerifyDomainThrottle],
    )
    def verify_domain(self, request: Request, *args, **kwargs) -> Response:
        """Trigger Mailgun DNS verification and update local config."""
        result = _resolve_config_from_request(request, self._user(), self.team)
        if isinstance(result, Response):
            return result
        user, team, config = result.user, result.team, result.config

        try:
            mg_result = mailgun_verify_domain(config.domain)
        except MailgunNotConfigured:
            return Response({"error": "Mailgun API key not configured"}, status=400)
        except Exception:
            logger.exception("email_verify_domain_failed", team_id=team.id, domain=config.domain)
            return Response({"error": "Failed to verify domain with Mailgun"}, status=502)

        is_active = mg_result.get("state") == "active"
        dns_records = {"sending_dns_records": mg_result.get("sending_dns_records", [])}

        # Update all configs in this org sharing the same domain
        EmailChannel.objects.filter(team__organization_id=team.organization_id, domain=config.domain).update(
            domain_verified=is_active,
            dns_records=dns_records,
        )

        logger.info(
            "email_domain_verified",
            team_id=team.id,
            domain=config.domain,
            verified=is_active,
            config_id=config.id,
            user_id=user.id,
        )

        return Response({"domain_verified": is_active, "dns_records": dns_records})

    @extend_schema(
        request=ConfigIdSerializer,
        responses={
            200: EmailSendTestResponseSerializer,
            400: OpenApiResponse(response=EmailChannelErrorSerializer),
            404: OpenApiResponse(response=EmailChannelErrorSerializer),
            500: OpenApiResponse(response=EmailChannelErrorSerializer),
            502: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["post"], throttle_classes=[EmailSendTestThrottle])
    def send_test(self, request: Request, *args, **kwargs) -> Response:
        """Send a test email to verify the outbound pipeline works."""
        result = _resolve_config_from_request(request, self._user(), self.team)
        if isinstance(result, Response):
            return result
        user, team, config = result.user, result.team, result.config

        if (
            config.kind == EmailChannelKind.CUSTOMER_COMMUNICATION
            and config.owner_id != user.id
            and not _is_organization_admin(user, team)
        ):
            return Response({"error": "Email config not found"}, status=404)
        if not config.domain_verified:
            return Response({"error": "Domain not yet verified. Please verify DNS records first."}, status=400)

        inbound_domain = settings.CONVERSATIONS_EMAIL_INBOUND_DOMAIN or config.domain
        message_id = make_msgid(domain=inbound_domain)
        from_addr = formataddr((config.from_name, config.from_email))

        email_message = mail.EmailMultiAlternatives(
            subject="Test email from PostHog Support",
            body="This is a test email to confirm your outbound email is working correctly.",
            from_email=from_addr,
            to=[user.email],
            headers={"Message-ID": message_id},
        )
        html_body = (
            "<p>This is a test email to confirm your outbound email is working correctly.</p>"
            "<p>If you received this, your email channel is configured properly.</p>"
        )
        email_message.attach_alternative(html_body, "text/html")

        mime_bytes = mime_bytes_with_crlf(email_message)

        try:
            send_mime(config.domain, mime_bytes, recipients=[user.email])
        except MailgunNotConfigured:
            logger.exception("email_send_test_not_configured", team_id=team.id, config_id=config.id)
            return Response(
                {"error": "Support email not configured on this instance"},
                status=500,
            )
        except MailgunDomainNotRegistered:
            logger.exception(
                "email_send_test_domain_not_registered",
                team_id=team.id,
                config_id=config.id,
                domain=config.domain,
            )
            config.mark_domain_unverified()
            return Response(
                {"error": "Domain not registered with Mailgun. Please reconnect."},
                status=502,
            )
        except MailgunError:
            logger.exception("email_send_test_failed", team_id=team.id, config_id=config.id)
            return Response({"error": "Failed to send test email"}, status=502)

        logger.info("email_test_sent", team_id=team.id, to=user.email, config_id=config.id, user_id=user.id)

        return Response({"ok": True, "sent_to": user.email})

    @validated_request(
        request_serializer=ConfigIdSerializer,
        responses={
            200: EmailChannelOperationResponseSerializer,
            400: OpenApiResponse(response=EmailChannelErrorSerializer),
            404: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["post"], permission_classes=[_SessionOnlyPermission, IsConversationsAdmin])
    def set_default(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        """Make a support channel the team's default send-from identity."""
        user, team = self._user(), self.team

        config_id = request.validated_data["config_id"]

        with transaction.atomic():
            # Serialize all per-team default changes on the team row (the connect path takes the
            # same lock), so concurrent connect/set-default/disconnect can't race two is_default=True
            # rows into the partial unique constraint
            Team.objects.select_for_update().get(id=team.id)
            config = EmailChannel.objects.filter(id=config_id, team=team).first()
            if not config:
                return Response({"error": "Email config not found"}, status=404)
            if config.kind != EmailChannelKind.SUPPORT:
                return Response({"error": "Only support email channels can be primary."}, status=400)

            # Clear the current default first so the partial unique constraint is never violated.
            EmailChannel.objects.filter(
                team=team,
                kind=EmailChannelKind.SUPPORT,
                is_default=True,
            ).exclude(id=config.id).update(is_default=False)
            if not config.is_default:
                config.is_default = True
                config.save(update_fields=["is_default"])

        logger.info("email_channel_set_default", team_id=team.id, config_id=config_id, user_id=user.id)
        return Response({"ok": True})

    @validated_request(
        tags=["conversations"],
        request_serializer=EmailSetTrustedRelaySerializer,
        responses=_SUPPORT_CHANNEL_SETTING_RESPONSES,
    )
    @action(detail=False, methods=["post"], permission_classes=[_SessionOnlyPermission, IsConversationsAdmin])
    def set_trusted_relay(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        """Set the sender trusted to name the customer on relayed support email."""
        result = _resolve_support_config(
            request, self._user(), self.team, "Only support email channels can use a trusted relay."
        )
        if isinstance(result, Response):
            return result
        user, team, config = result.user, result.team, result.config

        trusted_relay_sender: str = request.validated_data["trusted_relay_sender"]
        config.trusted_relay_sender = trusted_relay_sender
        config.save(update_fields=["trusted_relay_sender"])

        logger.info(
            "email_channel_trusted_relay_updated",
            team_id=team.id,
            config_id=config.id,
            enabled=bool(trusted_relay_sender),
            user_id=user.id,
        )
        return Response({"ok": True})

    @validated_request(
        tags=["conversations"],
        request_serializer=EmailSetDisplayNameSerializer,
        responses={
            200: EmailChannelOperationResponseSerializer,
            403: OpenApiResponse(response=EmailChannelErrorSerializer),
            404: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["post"])
    def set_display_name(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        """Change an email channel's sender display name."""
        user, team = self._user(), self.team

        config = _get_config_for_team(request.validated_data["config_id"], team)
        is_admin = _is_organization_admin(user, team)
        if not config:
            return Response({"error": "Email config not found"}, status=404 if is_admin else 403)
        if config.kind == EmailChannelKind.SUPPORT and not is_admin:
            return Response({"error": "Only organization admins can manage support email channels."}, status=403)
        if config.kind == EmailChannelKind.CUSTOMER_COMMUNICATION and config.owner_id != user.id and not is_admin:
            return Response({"error": "Email config not found"}, status=403)

        config.from_name = request.validated_data["from_name"]
        config.save(update_fields=["from_name"])

        logger.info("email_channel_display_name_updated", team_id=team.id, config_id=config.id, user_id=user.id)
        return Response({"ok": True})

    @validated_request(
        tags=["conversations"],
        request_serializer=EmailSetSenderNameTemplateSerializer,
        responses=_SUPPORT_CHANNEL_SETTING_RESPONSES,
    )
    @action(detail=False, methods=["post"], permission_classes=[_SessionOnlyPermission, IsConversationsAdmin])
    def set_sender_name_template(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        """Set the sender name template used for replies a person writes."""
        result = _resolve_support_config(
            request, self._user(), self.team, "Only support email channels can show the agent's name."
        )
        if isinstance(result, Response):
            return result
        user, team, config = result.user, result.team, result.config

        config.sender_name_template = request.validated_data["sender_name_template"]
        config.save(update_fields=["sender_name_template"])

        logger.info(
            "email_channel_sender_name_template_updated",
            team_id=team.id,
            config_id=config.id,
            enabled=bool(config.sender_name_template),
            user_id=user.id,
        )
        return Response({"ok": True})

    @validated_request(
        tags=["conversations"],
        request_serializer=ConfigIdSerializer,
        responses={
            200: EmailChannelOperationResponseSerializer,
            400: OpenApiResponse(response=EmailChannelErrorSerializer),
            404: OpenApiResponse(response=EmailChannelErrorSerializer),
            429: OpenApiResponse(response=EmailChannelErrorSerializer),
            502: OpenApiResponse(response=EmailChannelErrorSerializer),
            503: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["post"], throttle_classes=[EmailForwardingChallengeThrottle])
    def verify_forwarding(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        """Send a verification email to confirm forwarding for a pending customer communication channel."""
        with transaction.atomic():
            pending_setup = _resolve_pending_customer_email_setup(request, self._user(), self.team)
            if isinstance(pending_setup, Response):
                return pending_setup

            setup_id = pending_setup.setup.id
            channel_id = pending_setup.channel.id
            recipient = pending_setup.channel.from_email

        if not is_smtp_email_service_available():
            return Response(
                {"error": "Email verification is not configured on this PostHog instance."},
                status=503,
            )

        rate_limit_keys = _forwarding_challenge_rate_limit_keys(recipient)
        cached_attempt_count = cache.get(rate_limit_keys.attempts, 0)
        attempt_count = (
            cached_attempt_count
            if isinstance(cached_attempt_count, int)
            and not isinstance(cached_attempt_count, bool)
            and cached_attempt_count >= 0
            else 0
        )
        if attempt_count >= FORWARDING_CHALLENGE_MAX_SEND_ATTEMPTS:
            return Response(
                {"error": "This email has reached the verification limit. Wait 24 hours before trying again."},
                status=429,
            )
        cooldown_seconds = _forwarding_challenge_cooldown_seconds(attempt_count)
        if not cache.add(rate_limit_keys.cooldown, True, timeout=cooldown_seconds):
            return Response(
                {"error": "A verification email was sent recently. Wait a moment and try again."},
                status=429,
            )

        challenge = create_forwarding_challenge(
            team_id=pending_setup.team.id,
            channel_id=channel_id,
            setup_id=setup_id,
        )
        try:
            message = EmailMessage(
                campaign_key=challenge.campaign_key,
                subject="Verify email forwarding to PostHog",
                template_name="customer_email_forwarding_verification",
                template_context={"forwarding_challenge": challenge.token},
                headers={FORWARDING_CHALLENGE_HEADER: challenge.token},
            )
            message.add_recipient(email=recipient)
            message.send()
        except exceptions.ImproperlyConfigured:
            cache.delete(rate_limit_keys.cooldown)
            return Response(
                {"error": "Email verification is not configured on this PostHog instance."},
                status=503,
            )
        except Exception:
            cache.delete(rate_limit_keys.cooldown)
            logger.error(  # noqa: TRY400 - exception details may contain the signed challenge token
                "customer_email_forwarding_challenge_enqueue_failed",
                team_id=pending_setup.team.id,
                config_id=str(channel_id),
            )
            return Response({"error": "Could not send the verification email. Try again."}, status=502)

        cache.set(
            rate_limit_keys.attempts,
            attempt_count + 1,
            timeout=int(CUSTOMER_EMAIL_SETUP_TTL.total_seconds()),
        )
        logger.info(
            "customer_email_forwarding_challenge_enqueued",
            team_id=pending_setup.team.id,
            config_id=str(channel_id),
            user_id=pending_setup.user.id,
        )
        return Response({"ok": True})

    @validated_request(
        tags=["conversations"],
        request_serializer=ConfigIdSerializer,
        responses={
            200: EmailConfirmForwardingResponseSerializer,
            400: OpenApiResponse(response=EmailChannelErrorSerializer),
            404: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["post"])
    def confirm_forwarding(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        """Return the Gmail forwarding confirmation link for a pending customer communication channel."""
        with transaction.atomic():
            pending_setup = _resolve_pending_customer_email_setup(request, self._user(), self.team)
            if isinstance(pending_setup, Response):
                return pending_setup
            if not pending_setup.setup.confirmation_action:
                return Response({"error": "Gmail has not sent a forwarding confirmation yet."}, status=400)

            confirmation_url = pending_setup.setup.confirmation_action

        logger.info(
            "customer_email_forwarding_confirmation_opened",
            team_id=pending_setup.team.id,
            config_id=pending_setup.channel.id,
            user_id=pending_setup.user.id,
        )
        return Response({"ok": True, "confirmation_url": confirmation_url})

    @extend_schema(
        tags=["conversations"],
        request=ConfigIdSerializer,
        responses={
            200: EmailChannelOperationResponseSerializer,
            403: OpenApiResponse(response=EmailChannelErrorSerializer),
            404: OpenApiResponse(response=EmailChannelErrorSerializer),
        },
    )
    @action(detail=False, methods=["post"])
    def disconnect(self, request: Request, *args, **kwargs) -> Response:
        """Disconnect an email channel from the project."""
        user, team = self._user(), self.team

        id_serializer = ConfigIdSerializer(data=request.data)
        id_serializer.is_valid(raise_exception=True)
        config_id = id_serializer.validated_data["config_id"]

        domain_to_delete: str | None = None
        should_delete_from_mailgun = False

        with transaction.atomic():
            # Same team-row lock as connect/set-default, so promoting a replacement default can't
            # race another default change into the partial unique constraint
            Team.objects.select_for_update().get(id=team.id)
            config = EmailChannel.objects.filter(id=config_id, team=team).first()
            is_admin = _is_organization_admin(user, team)
            if not config:
                return Response({"error": "Email config not found"}, status=404 if is_admin else 403)
            if config.kind == EmailChannelKind.SUPPORT and not is_admin:
                return Response({"error": "Only organization admins can manage support email channels."}, status=403)
            if config.kind == EmailChannelKind.CUSTOMER_COMMUNICATION and config.owner_id != user.id and not is_admin:
                return Response({"error": "Email config not found"}, status=403)

            domain_to_delete = config.domain
            was_default = config.is_default
            was_support_channel = config.kind == EmailChannelKind.SUPPORT
            config.delete()

            # Keep a support fallback sender after its previous default is removed.
            if was_default:
                replacement = (
                    EmailChannel.objects.filter(team=team, kind=EmailChannelKind.SUPPORT)
                    .order_by("-domain_verified", "created_at")
                    .first()
                )
                if replacement:
                    replacement.is_default = True
                    replacement.save(update_fields=["is_default"])

            # Only delete from Mailgun if no other config (on any team) uses this domain
            if (
                was_support_channel
                and not EmailChannel.objects.filter(
                    domain=domain_to_delete,
                    kind=EmailChannelKind.SUPPORT,
                ).exists()
            ):
                should_delete_from_mailgun = True

            # The legacy setting controls support email, not customer communication capture.
            if not EmailChannel.objects.filter(team=team, kind=EmailChannelKind.SUPPORT).exists():
                _set_email_enabled(team, enabled=False)

        if should_delete_from_mailgun:
            assert domain_to_delete is not None
            try:
                mailgun_delete_domain(domain_to_delete)
            except MailgunNotConfigured:
                logger.info("email_disconnect_no_mailgun_key", team_id=team.id)
            except Exception:
                logger.exception("email_disconnect_mailgun_delete_failed", team_id=team.id, domain=domain_to_delete)

        logger.info(
            "email_channel_disconnected",
            team_id=team.id,
            config_id=config_id,
            domain=domain_to_delete,
            user_id=user.id,
        )

        return Response({"ok": True})

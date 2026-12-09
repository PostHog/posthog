"""
Widget API endpoints for the Conversations product.

These endpoints are public (authenticated via public token) and used by the posthog-js widget.

Security model:
- `widget_session_id`: Random UUID generated client-side, stored in localStorage. Used for ACCESS CONTROL.
- `distinct_id`: PostHog's user identifier. Used for PERSON LINKING only, not access control.
- `identity_distinct_id` + `identity_hash`: HMAC-signed identity for verified users (opt-in).

Anonymous users are controlled by widget_session_id. Verified users are controlled by distinct_id.
A widget ticket with a verified identity is closed to requests that carry only a widget_session_id.
"""

import uuid
import hashlib
import logging
from dataclasses import field as dataclass_field
from typing import Literal

from django.db import transaction
from django.db.models import F, Q

from prometheus_client import Counter
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.auth import WidgetAuthentication
from posthog.dataclasses import frozen
from posthog.event_usage import report_team_action
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.models.comment import Comment
from posthog.rate_limit import (
    WIDGET_POLL_THROTTLES,
    WIDGET_WRITE_THROTTLES,
    WidgetTeamPollThrottle,
    WidgetUserBurstThrottle,
)

from products.conversations.backend.api.serializers import (
    WIDGET_TICKETS_DEFAULT_LIMIT,
    WidgetMarkReadSerializer,
    WidgetMessageSerializer,
    WidgetMessagesQuerySerializer,
    WidgetTicketsQuerySerializer,
    validate_origin,
)
from products.conversations.backend.cache import (
    get_cached_messages,
    get_cached_session_has_tickets,
    get_cached_tickets,
    get_identity_tickets_cache_namespace,
    invalidate_identity_tickets_cache,
    invalidate_tickets_cache,
    invalidate_unread_count_cache,
    set_cached_messages,
    set_cached_session_has_tickets,
    set_cached_tickets,
)
from products.conversations.backend.models import SigningSecret, Ticket
from products.conversations.backend.models.constants import WORKFLOW_AUTHOR_TYPE, Channel, ChannelDetail, Status
from products.conversations.backend.services.identity import (
    canonicalize_claim_value,
    identity_claim_has_expired,
    verify_identity_claim_hash,
    verify_identity_hash,
)
from products.conversations.backend.services.restore import SIGNED_WIDGET_TICKET
from products.conversations.backend.services.team_attachments import widget_team_message_body
from products.conversations.backend.services.widget_attachments import (
    StagedWidgetAttachment,
    WidgetAttachmentUnavailable,
    activate_staged_attachments,
    build_widget_message,
    resolve_staged_attachments,
    widget_attachments_context,
    widget_message_body,
    widget_uploader,
)

logger = logging.getLogger(__name__)

IdentityClaimField = Literal["email"]
TicketOwnershipMatch = Literal["distinct_id", "email"]


@frozen
class _IdentitySecret:
    source: Literal["signing_secret", "signing_secret_previous"]
    secret: str = dataclass_field(repr=False)


IDENTITY_VERIFICATION_COUNTER = Counter(
    "conversations_identity_verification_total",
    "Widget identity verification attempts by outcome and which stored secret matched",
    # team_id keeps invalid_hash spikes attributable to the emitting team. Cardinality is
    # bounded: only teams whose widget actually sends identity payloads create series.
    labelnames=["outcome", "source", "team_id"],
)


class IdentityVerificationFailed(Exception):
    """Raised when identity fields are present but HMAC verification fails."""

    # Surfaced to the widget. Keep it generic so a signature mismatch reveals nothing.
    public_error = "Forbidden"


class IdentityVerificationNotConfigured(IdentityVerificationFailed):
    """Raised when the team has no secret API key to verify identity hashes against."""

    # The widget API is AllowAny — reachable by anyone with the public widget token — so the
    # response can't name the cause without leaking config state. Stays "Forbidden" (inherited);
    # the specific reason is logged server-side for the team's own admins to see.


def _identity_secrets(team: Team) -> list[_IdentitySecret]:
    """Credentials to verify a hash against.

    The conversations signing secret is the only store. A rotation keeps the replaced
    value verifying for SigningSecret.PREVIOUS_SECRET_GRACE, then it expires on its own.
    Every row is trusted as is: migration 0091 resynced rows that had drifted from the
    retired legacy token column, and the legacy rotation path that caused drift is gone.
    """
    secrets: list[_IdentitySecret] = []
    signing_secret = SigningSecret.objects.for_team(team.id).first()
    if signing_secret and signing_secret.secret:
        secrets.append(_IdentitySecret(source="signing_secret", secret=signing_secret.secret))
        # Rotation grace: hashes signed with the replaced secret keep verifying until
        # the window closes.
        if signing_secret.previous_secret_active and signing_secret.previous_secret:
            secrets.append(_IdentitySecret(source="signing_secret_previous", secret=signing_secret.previous_secret))
    return secrets


def _request_identity_secrets(data: dict, team: Team) -> list[_IdentitySecret] | None:
    if not data.get("identity_distinct_id") or not data.get("identity_hash"):
        return None
    return _identity_secrets(team)


def _verify_identity(
    data: dict,
    team: Team,
    secrets: list[_IdentitySecret] | None = None,
) -> str | None:
    """
    Verify HMAC identity fields against the team's signing secret.
    Returns the verified distinct_id, or None if identity fields not present.
    Raises IdentityVerificationFailed if identity was attempted but failed.
    An explicit empty secrets list means no credential is configured; None resolves it here.
    """
    distinct_id = data.get("identity_distinct_id")
    hash_value = data.get("identity_hash")
    if not distinct_id or not hash_value:
        return None

    resolved_secrets = secrets if secrets is not None else _identity_secrets(team)
    if not resolved_secrets:
        logger.warning(
            "Identity verification attempted but team has no signing secret",
            extra={"team_id": team.id},
        )
        IDENTITY_VERIFICATION_COUNTER.labels(outcome="not_configured", source="none", team_id=str(team.id)).inc()
        raise IdentityVerificationNotConfigured("Team has no signing secret")

    for identity_secret in resolved_secrets:
        if verify_identity_hash(distinct_id, hash_value, identity_secret.secret):
            IDENTITY_VERIFICATION_COUNTER.labels(
                outcome="verified", source=identity_secret.source, team_id=str(team.id)
            ).inc()
            return distinct_id

    IDENTITY_VERIFICATION_COUNTER.labels(outcome="invalid_hash", source="none", team_id=str(team.id)).inc()
    raise IdentityVerificationFailed("Invalid identity hash")


def _verify_identity_claim(
    data: dict,
    team: Team,
    verified_distinct_id: str,
    *,
    field: IdentityClaimField = "email",
    secrets: list[_IdentitySecret] | None = None,
) -> str | None:
    """Verify a signed identity claim for one named field, returning its canonical value.

    The claim wire format is `identity_<field>` + `identity_hash_<field>` +
    `identity_exp_<field>`. The hash uses the same secrets as the base identity and binds the
    claim to its verified distinct ID and expiry. A missing, expired, or invalid claim returns
    None so the caller falls back to distinct ID access.
    """
    value = data.get(f"identity_{field}")
    hash_value = data.get(f"identity_hash_{field}")
    expires_at = data.get(f"identity_exp_{field}")
    if not value or not hash_value or not expires_at:
        return None
    if identity_claim_has_expired(expires_at):
        IDENTITY_VERIFICATION_COUNTER.labels(outcome="claim_expired", source="none", team_id=str(team.id)).inc()
        return None

    resolved_secrets = secrets if secrets is not None else _identity_secrets(team)
    if not resolved_secrets:
        return None

    try:
        canonical = canonicalize_claim_value(field, value)
    except ValueError:
        IDENTITY_VERIFICATION_COUNTER.labels(outcome="claim_invalid", source="none", team_id=str(team.id)).inc()
        return None

    for identity_secret in resolved_secrets:
        if verify_identity_claim_hash(
            verified_distinct_id,
            field,
            canonical,
            hash_value,
            identity_secret.secret,
            expires_at=expires_at,
        ):
            IDENTITY_VERIFICATION_COUNTER.labels(
                outcome="claim_verified", source=identity_secret.source, team_id=str(team.id)
            ).inc()
            return canonical

    IDENTITY_VERIFICATION_COUNTER.labels(outcome="claim_invalid", source="none", team_id=str(team.id)).inc()
    return None


# PostHog treats Zendesk as the source of record for imported requester emails. Other NULL
# identities can be client-supplied legacy widget data and must never bridge by email.
# A widget ticket keys its owner by a signed distinct ID, which can be an address that now
# belongs to another person, so the email claim never reaches a widget ticket.
_EMAIL_BRIDGE_TRUSTED = ~Q(channel_source=Channel.WIDGET) & (
    Q(identity_verified=True) | (Q(identity_verified__isnull=True) & Q(zendesk_ticket_id__isnull=False))
)


def _identity_session_id(identity_hash: str) -> str:
    """The widget_session_id stored on tickets that a request with this verified hash creates."""
    return str(uuid.UUID(identity_hash[:32]))


def _identity_ticket_filter(verified_distinct_id: str, verified_email: str | None, identity_session_id: str) -> Q:
    """Q matching every ticket the verified viewer owns, across channels.

    A widget ticket matches on the HMAC-verified distinct ID only. The person's other distinct
    IDs prove nothing about ownership, because any client with the public project token can
    link a distinct ID to its own person. An anonymous request picks the distinct_id of the
    ticket it creates, so the ticket must also be server-attested. A ticket with unknown
    identity matches only in the viewer's own identity session, which keeps the tickets that
    this signed identity created before the identity_verified column existed. An unverified
    ticket never matches, whatever its session. Other channels key the requester by email
    in distinct_id (Slack, email, Zendesk), so they match only the viewer's attested email
    against server-attested tickets. The email is a signed claim verified upstream, never a
    mutable analytics property.
    """
    match = Q(channel_source=Channel.WIDGET, distinct_id=verified_distinct_id) & (
        Q(identity_verified=True) | Q(identity_verified__isnull=True, widget_session_id=identity_session_id)
    )
    if verified_email:
        match |= _EMAIL_BRIDGE_TRUSTED & Q(distinct_id__iexact=verified_email)
    return match


def _viewer_ticket_match(
    verified_distinct_id: str, ticket: Ticket, verified_email: str | None, identity_session_id: str
) -> TicketOwnershipMatch | None:
    """Return how the verified viewer owns this ticket, mirroring _identity_ticket_filter."""
    if (
        ticket.channel_source == Channel.WIDGET
        and ticket.distinct_id == verified_distinct_id
        and (
            ticket.identity_verified is True
            or (ticket.identity_verified is None and ticket.widget_session_id == identity_session_id)
        )
    ):
        return "distinct_id"
    if not verified_email or not ticket.distinct_id or ticket.channel_source == Channel.WIDGET:
        return None
    is_trusted_email = ticket.identity_verified is True or (
        ticket.identity_verified is None and ticket.zendesk_ticket_id is not None
    )
    if not is_trusted_email:
        return None
    # Keep this no wider than _identity_ticket_filter's iexact lookup, which does not trim.
    if ticket.distinct_id.lower() == verified_email:
        return "email"
    return None


def _identity_tickets_cache_key(cache_namespace: str, verified_distinct_id: str, verified_email: str | None) -> str:
    # The prefix carries a version. Change it with the ownership rule, so that a list cached
    # under the previous rule is never served under the new one.
    base_key = f"iv2:{cache_namespace}:{verified_distinct_id}"
    if not verified_email:
        return base_key
    email_digest = hashlib.sha256(verified_email.encode()).hexdigest()
    return f"{base_key}:email:{email_digest}"


def _session_owns_ticket(ticket: Ticket, widget_session_id: str) -> bool:
    """Whether an anonymous request that carries this session may act on the ticket.

    A signed widget ticket belongs to its signed distinct ID. Its session can be a value that an
    earlier anonymous request chose, so the session alone never opens it. Keep this in step with
    SIGNED_WIDGET_TICKET, which the list and throttle queries use.
    """
    is_signed_widget_ticket = ticket.channel_source == Channel.WIDGET and ticket.identity_verified is True
    return not is_signed_widget_ticket and ticket.widget_session_id == widget_session_id


def _anonymous_widget_session_id(request: Request) -> str | None:
    """Canonical widget_session_id of an anonymous request, or None.

    The tickets view parses the parameter as a UUID, so the lookup here must use the same
    spelling. Otherwise an uppercase or hyphenless form of a session that has tickets would
    look like a new session.
    """
    raw_session_id = request.query_params.get("widget_session_id")
    if not raw_session_id or request.query_params.get("identity_distinct_id"):
        return None
    try:
        return str(uuid.UUID(raw_session_id))
    except ValueError:
        return None


def _session_has_tickets(team: Team, widget_session_id: str) -> bool:
    has_tickets = (
        Ticket.objects.filter(team=team, widget_session_id=widget_session_id).exclude(SIGNED_WIDGET_TICKET).exists()
    )
    if has_tickets:
        set_cached_session_has_tickets(team.id, widget_session_id)
    return has_tickets


@frozen
class _CounterWindow:
    key: str
    limit: int
    duration: int
    seconds_left: float


class WidgetTicketsTeamThrottle(WidgetTeamPollThrottle):
    """Moves ticket list requests from anonymous sessions that have no tickets to their own bucket.

    The widget asks for the ticket list on each page load. On a busy site, first page views,
    crawlers included, would use up the poll bucket, and visitors with an open conversation
    would get 429s. The separate bucket still caps how many lookups one widget token can cause.
    """

    new_session_scope = "widget_team_new_session"
    new_session_rate = "600/minute"
    session_lookup_scope = "widget_team_session_lookup"
    session_lookup_rate = "60/minute"

    _counter_wait: float | None = None

    def allow_request(self, request: Request, view: APIView) -> bool:
        team = request.auth
        widget_session_id = _anonymous_widget_session_id(request)
        if (
            isinstance(team, Team)
            and widget_session_id is not None
            and not get_cached_session_has_tickets(team.id, widget_session_id)
        ):
            # Every ticket lookup takes room in one of two capped counters, so overflow traffic cannot
            # cause unbounded queries. The small lookup counter lets a returning session with an expired
            # cache entry reach the poll bucket while first page views fill the new-session counter.
            if self._counter_has_room(request, view, self.new_session_scope, self.new_session_rate):
                if not _session_has_tickets(team, widget_session_id):
                    return self._counter_take(request, view, self.new_session_scope, self.new_session_rate)
            elif not (
                self._counter_take(request, view, self.session_lookup_scope, self.session_lookup_rate)
                and _session_has_tickets(team, widget_session_id)
            ):
                return False
            self._counter_wait = None
        return super().allow_request(request, view)

    def wait(self) -> float | None:
        return self._counter_wait if self._counter_wait is not None else super().wait()

    # The new-session counter must stay cheap when it is full, because a flood of first page views
    # sends every request through it. A fixed-window counter costs one GET or INCR at any rate, while
    # SimpleRateThrottle reads and rewrites a list with one timestamp for each request in the window.
    def _counter_window(self, request: Request, view: APIView, scope: str, rate: str) -> _CounterWindow:
        num_requests, duration = self.parse_rate(rate)
        assert num_requests is not None and duration is not None
        window_start = int(self.timer() // duration * duration)
        poll_key = self.get_cache_key(request, view)
        ident = poll_key.removeprefix(self.cache_format % {"scope": self.scope, "ident": ""})
        return _CounterWindow(
            key=f"{self.cache_format % {'scope': scope, 'ident': ident}}:{window_start}",
            limit=num_requests,
            duration=duration,
            seconds_left=window_start + duration - self.timer(),
        )

    def _counter_has_room(self, request: Request, view: APIView, scope: str, rate: str) -> bool:
        window = self._counter_window(request, view, scope, rate)
        if (self.cache.get(window.key) or 0) < window.limit:
            return True
        self._counter_wait = window.seconds_left
        return False

    def _counter_take(self, request: Request, view: APIView, scope: str, rate: str) -> bool:
        window = self._counter_window(request, view, scope, rate)
        self.cache.add(window.key, 0, window.duration)
        try:
            count = self.cache.incr(window.key)
        except ValueError:
            # The window expired between the add and the incr, so this request starts the next one.
            self.cache.set(window.key, 1, window.duration)
            count = 1
        if count <= window.limit:
            return True
        self._counter_wait = window.seconds_left
        return False


@frozen
class _WidgetSender:
    verified_distinct_id: str | None
    widget_session_id: str
    identity_secrets: list[_IdentitySecret] | None = dataclass_field(repr=False)


def _widget_team(request: Request) -> Team | Response:
    """The team of a widget write request, or the response that refuses the request."""
    team = request.auth
    if not isinstance(team, Team):
        return Response({"error": "Authentication required"}, status=status.HTTP_403_FORBIDDEN)

    # Check honeypot field (bots fill this)
    if request.data.get("_hp"):
        return Response({"error": "Invalid request"}, status=status.HTTP_400_BAD_REQUEST)

    if not validate_origin(request, team):
        return Response({"error": "Origin not allowed"}, status=status.HTTP_403_FORBIDDEN)
    return team


def _widget_sender(data: dict, team: Team) -> _WidgetSender | Response:
    """Who sent a widget write request, or the response that refuses the request."""
    try:
        identity_secrets = _request_identity_secrets(data, team)
        verified_distinct_id = _verify_identity(data, team, identity_secrets)
    except IdentityVerificationFailed as e:
        return Response({"error": e.public_error}, status=status.HTTP_403_FORBIDDEN)

    if verified_distinct_id is not None:
        # Deterministic widget_session_id from the HMAC (for DB storage)
        widget_session_id = _identity_session_id(data["identity_hash"])
    elif "widget_session_id" in data:
        widget_session_id = str(data["widget_session_id"])
    else:
        return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
    return _WidgetSender(
        verified_distinct_id=verified_distinct_id,
        widget_session_id=widget_session_id,
        identity_secrets=identity_secrets,
    )


def _attachment_unavailable_response() -> Response:
    return Response(
        {"error": "An attachment was not found, has expired, or is already on a message. Upload it again."},
        status=status.HTTP_400_BAD_REQUEST,
    )


class WidgetMessageView(APIView):
    """
    POST /api/conversations/v1/widget/message
    Create a new message in a ticket (or create ticket if first message).

    Security: Access controlled by widget_session_id (random UUID), not distinct_id.
    """

    authentication_classes = [WidgetAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = WIDGET_WRITE_THROTTLES

    def post(self, request: Request) -> Response:
        """Handle incoming message from widget."""

        team = _widget_team(request)
        if isinstance(team, Response):
            return team

        # Validate and extract data
        serializer = WidgetMessageSerializer(data=request.data)
        if not serializer.is_valid():
            logger.warning("Validation error in WidgetMessageView", extra={"errors": serializer.errors})
            try:
                # Track rejected submissions server-side so they're queryable even when the
                # client-side event is blocked (ad blockers, network drops). Field names and
                # value lengths only — never message content. An over-long auto-captured
                # session_context value (e.g. current_url) is a known rejection cause.
                # This endpoint is public and unauthenticated, so session_context is
                # attacker-controlled: bound both the number of fields and the key length we
                # record so a request stuffed with many keys can't inflate the event payload.
                raw_session_context = request.data.get("session_context")
                session_context_field_count = len(raw_session_context) if isinstance(raw_session_context, dict) else 0
                session_context_field_lengths = {}
                if isinstance(raw_session_context, dict):
                    for key, value in list(raw_session_context.items())[:20]:
                        if isinstance(key, str) and isinstance(value, str):
                            session_context_field_lengths[key[:100]] = len(value)
                report_team_action(
                    team,
                    "support ticket send failed",
                    {
                        "channel_source": "widget",
                        "reason": "validation_error",
                        "error_fields": sorted(serializer.errors.keys()),
                        "session_context_field_count": session_context_field_count,
                        "session_context_field_lengths": session_context_field_lengths,
                    },
                )
            except Exception as e:
                capture_exception(e)
            return Response(
                {"error": "Invalid request data", "details": serializer.errors}, status=status.HTTP_400_BAD_REQUEST
            )

        sender = _widget_sender(serializer.validated_data, team)
        if isinstance(sender, Response):
            return sender
        verified_distinct_id = sender.verified_distinct_id
        widget_session_id = sender.widget_session_id
        identity_secrets = sender.identity_secrets
        distinct_id = (
            verified_distinct_id if verified_distinct_id is not None else serializer.validated_data["distinct_id"]
        )

        message_text = serializer.validated_data.get("message", "")
        staged_attachments: list[StagedWidgetAttachment] = []
        attachment_ids = serializer.validated_data.get("attachment_ids")
        if attachment_ids:
            uploader = widget_uploader(widget_session_id=widget_session_id, verified_distinct_id=verified_distinct_id)
            # Checked before the ticket is created, so a bad ID does not leave an empty ticket behind.
            try:
                staged_attachments = resolve_staged_attachments(team, uploader, attachment_ids)
            except WidgetAttachmentUnavailable:
                return _attachment_unavailable_response()
        traits = serializer.validated_data.get("traits", {})
        session_id = serializer.validated_data.get("session_id")
        session_context = serializer.validated_data.get("session_context", {})

        # Handle optional ticket_id (UUID field)
        raw_ticket_id = request.data.get("ticket_id")
        ticket_id = None
        if raw_ticket_id:
            try:
                ticket_id = str(serializers.UUIDField().to_internal_value(raw_ticket_id))
            except ValidationError:
                return Response({"error": "Invalid ticket_id format"}, status=status.HTTP_400_BAD_REQUEST)

        ticket_created = False
        try:
            # One transaction for the ticket and the message. An upload that another message takes
            # first then leaves no empty ticket and no unread count behind.
            with transaction.atomic():
                # Find or create ticket
                if ticket_id:
                    # Adding to existing ticket
                    try:
                        # Locked so that a reply cannot write back an owner it read before a sign-in.
                        ticket = Ticket.objects.select_for_update().get(id=ticket_id, team=team)

                        ownership_match: TicketOwnershipMatch | None = None
                        if verified_distinct_id is not None:
                            verified_email = _verify_identity_claim(
                                serializer.validated_data, team, verified_distinct_id, secrets=identity_secrets
                            )
                            ownership_match = _viewer_ticket_match(
                                verified_distinct_id, ticket, verified_email, widget_session_id
                            )
                            # The ticket's own session already gives access to an unverified widget
                            # ticket. A signed sender who also carries that session therefore takes
                            # the ticket over, which keeps a conversation that started before sign-in.
                            request_session = serializer.validated_data.get("widget_session_id")
                            if (
                                ownership_match is None
                                and request_session is not None
                                and ticket.channel_source == Channel.WIDGET
                                and ticket.identity_verified is not True
                                and ticket.widget_session_id == str(request_session)
                            ):
                                ticket.distinct_id = distinct_id
                                ownership_match = "distinct_id"
                            if ownership_match is None:
                                return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
                        else:
                            # CRITICAL: Verify ticket belongs to this widget_session_id (NOT distinct_id)
                            if not _session_owns_ticket(ticket, widget_session_id):
                                return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

                        # Other channels set traits from the attested sender, and the email bridge lets a
                        # viewer post to those tickets, so only a widget ticket takes traits from the request.
                        if traits and ticket.channel_source == Channel.WIDGET:
                            ticket.anonymous_traits.update(traits)

                        # Update session data if provided
                        if session_id:
                            ticket.session_id = session_id
                        if session_context:
                            ticket.session_context.update(session_context)

                        # The HMAC attests only the distinct ID. On other channels identity_verified attests the
                        # sender's address or platform account, and this request proves neither.
                        if ownership_match == "distinct_id" and ticket.channel_source == Channel.WIDGET:
                            ticket.identity_verified = True

                        # Increment unread count for team (customer sent a message)
                        ticket.unread_team_count = F("unread_team_count") + 1
                        ticket.save(
                            update_fields=[
                                "distinct_id",
                                "anonymous_traits",
                                "session_id",
                                "session_context",
                                "unread_team_count",
                                "identity_verified",
                                "updated_at",
                            ]
                        )
                        ticket.refresh_from_db()

                    except Ticket.DoesNotExist:
                        return Response({"error": "Ticket not found"}, status=status.HTTP_404_NOT_FOUND)
                else:
                    # No ticket_id provided - always create a new ticket
                    conversations_settings = team.conversations_settings or {}
                    widget_channel_detail = (
                        ChannelDetail.WIDGET_EMBEDDED
                        if conversations_settings.get("widget_enabled")
                        else ChannelDetail.WIDGET_API
                    )
                    ticket = Ticket.objects.create_with_number(
                        team=team,
                        widget_session_id=widget_session_id,
                        distinct_id=distinct_id,
                        channel_source="widget",
                        channel_detail=widget_channel_detail,
                        status="new",
                        anonymous_traits=traits,
                        unread_team_count=1,
                        session_id=session_id,
                        session_context=session_context,
                        identity_verified=verified_distinct_id is not None,
                    )
                    ticket_created = True

                # Create message
                attachments = activate_staged_attachments(team, staged_attachments)
                message_content, message_rich_content = build_widget_message(message_text, attachments)
                comment = Comment.objects.create(
                    team=team,
                    scope="conversations_ticket",
                    item_id=str(ticket.id),
                    content=message_content,
                    rich_content=message_rich_content,
                    item_context={
                        "author_type": "customer",
                        "distinct_id": distinct_id,
                        "distinct_id_verified": verified_distinct_id is not None,
                        "is_private": False,
                        **widget_attachments_context(attachments),
                    },
                )
        except WidgetAttachmentUnavailable:
            return _attachment_unavailable_response()

        if ticket_created:
            set_cached_session_has_tickets(team.id, widget_session_id)
            try:
                report_team_action(
                    team,
                    "support ticket created",
                    {
                        "channel_source": ticket.channel_source,
                        "channel_detail": ticket.channel_detail,
                        "ticket_number": ticket.ticket_number,
                    },
                )
            except Exception as e:
                capture_exception(e, {"ticket_id": str(ticket.id)})

        # tickets + messages caches are invalidated by the post_save signal
        # via transaction.on_commit (see signals.py). Only unread_count needs
        # explicit invalidation here since the signal doesn't cover it.
        invalidate_unread_count_cache(team.id)

        if ticket.status == Status.RESOLVED:
            # The message reopens a resolved ticket after the commit, so the loaded row is stale.
            ticket.refresh_from_db(fields=["status"])

        return Response(
            {
                "ticket_id": str(ticket.id),
                "message_id": str(comment.id),
                "ticket_status": ticket.status,
                "unread_count": ticket.unread_customer_count,  # Unread messages for customer
                "created_at": comment.created_at.isoformat(),
            },
            status=status.HTTP_200_OK,
        )


class WidgetMessagesView(APIView):
    """
    GET /api/conversations/v1/widget/messages/<ticket_id>
    Fetch messages for a specific ticket.

    Security: Access controlled by widget_session_id (random UUID), not distinct_id.
    """

    authentication_classes = [WidgetAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = WIDGET_POLL_THROTTLES

    def get(self, request: Request, ticket_id: str) -> Response:
        """Get messages for a ticket."""

        team: Team | None = request.auth  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        if not team:
            return Response({"error": "Authentication required"}, status=status.HTTP_403_FORBIDDEN)

        # Validate ticket_id (URL parameter)
        try:
            ticket_id = str(serializers.UUIDField().to_internal_value(ticket_id))
        except ValidationError:
            return Response({"error": "Invalid ticket_id format"}, status=status.HTTP_400_BAD_REQUEST)

        # Validate query parameters
        query_serializer = WidgetMessagesQuerySerializer(data=request.query_params)
        if not query_serializer.is_valid():
            return Response(
                {"error": "Invalid request data", "details": query_serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        after = query_serializer.validated_data.get("after")
        limit = query_serializer.validated_data["limit"]

        # Get ticket
        try:
            ticket = Ticket.objects.get(id=ticket_id, team=team)
        except Ticket.DoesNotExist:
            return Response({"error": "Ticket not found"}, status=status.HTTP_404_NOT_FOUND)

        # Verify ownership: identity mode uses distinct_id, legacy uses widget_session_id
        try:
            identity_secrets = _request_identity_secrets(query_serializer.validated_data, team)
            verified_distinct_id = _verify_identity(query_serializer.validated_data, team, identity_secrets)
        except IdentityVerificationFailed as e:
            return Response({"error": e.public_error}, status=status.HTTP_403_FORBIDDEN)

        if verified_distinct_id is not None:
            verified_email = _verify_identity_claim(
                query_serializer.validated_data, team, verified_distinct_id, secrets=identity_secrets
            )
            identity_session_id = _identity_session_id(query_serializer.validated_data["identity_hash"])
            if _viewer_ticket_match(verified_distinct_id, ticket, verified_email, identity_session_id) is None:
                return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        elif "widget_session_id" in query_serializer.validated_data:
            widget_session_id = str(query_serializer.validated_data["widget_session_id"])
            if not _session_owns_ticket(ticket, widget_session_id):
                return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        else:
            return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

        # A widget session is a value the client picks, so only a signed identity gets file URLs.
        # The signed ID must be the ticket's own ID. A person merge can link another ID to the
        # ticket's person, and any client can send the event that merges two persons.
        viewer_verified = verified_distinct_id is not None and ticket.distinct_id == verified_distinct_id

        ticket_fields = {
            "ticket_id": str(ticket.id),
            "ticket_status": ticket.status,
            "unread_count": ticket.unread_customer_count,
        }

        # Check cache (after stays constant between polls until new message arrives)
        after_str = after.isoformat() if after else None
        last_message_at_str = ticket.last_message_at.isoformat() if ticket.last_message_at else None
        use_cache = limit == 50  # Only cache the limit used by widget polling
        if use_cache:
            cached = get_cached_messages(
                team.id,
                ticket_id,
                last_message_at=last_message_at_str,
                after=after_str,
                viewer_verified=viewer_verified,
            )
            if cached is not None:
                response_data = {**ticket_fields, **cached}
                return Response(response_data)

        # Build query - prefetch created_by to avoid N+1 queries
        messages_query = Comment.objects.filter(
            team=team, scope="conversations_ticket", item_id=str(ticket_id), deleted=False
        ).select_related("created_by")

        # Filter by timestamp if provided
        if after:
            messages_query = messages_query.filter(created_at__gt=after)

        # Only return non-private messages to widget
        # Use exclude + isnull to match _is_private_message() identity check:
        # - Exclude only exact boolean True
        # - Include everything else (False, None, missing key, weird values)
        # The isnull handles SQL NULL semantics where ~Q alone would exclude missing keys
        messages_query = messages_query.filter(
            ~Q(item_context__is_private=True) | Q(item_context__is_private__isnull=True)
        )

        # Order and limit
        messages = messages_query.order_by("created_at")[:limit]

        # Serialize messages
        message_list = []
        has_document_urls = False
        for m in messages:
            author_type = m.item_context.get("author_type", "customer") if m.item_context else "customer"
            # Widget clients branch on customer and AI. A workflow reply is a staff message.
            if author_type == WORKFLOW_AUTHOR_TYPE:
                author_type = "support"

            # Get author name
            if m.created_by:
                author_name = m.created_by.first_name or m.created_by.email
            elif author_type == "customer":
                author_name = ticket.anonymous_traits.get("name") or ticket.anonymous_traits.get("email") or "You"
            elif author_type == "AI":
                author_name = "PostHog Assistant"
            else:
                author_name = "Support"

            # Attestation is per message. An anonymous session that holds the ticket's widget_session_id
            # can add a message under any distinct ID. A file from such a message stays a name.
            uploader_verified = isinstance(m.item_context, dict) and m.item_context.get("distinct_id_verified") is True
            document_body = widget_team_message_body(
                m.content,
                m.rich_content,
                team_id=team.id,
                ticket_id=str(ticket.id),
                author_id=m.created_by_id,
                show_attachment_urls=viewer_verified,
            )
            if document_body is not None and any("url" in attachment for attachment in document_body.attachments):
                has_document_urls = True
            body = document_body or widget_message_body(
                m.content,
                m.rich_content,
                m.item_context,
                show_attachment_urls=viewer_verified and uploader_verified,
            )
            message_list.append(
                {
                    "id": str(m.id),
                    "content": body.content,
                    "rich_content": body.rich_content,
                    "attachments": body.attachments,
                    "author_type": author_type,
                    "author_name": author_name,
                    "created_at": m.created_at.isoformat(),
                }
            )

        messages_page = {
            "messages": message_list,
            "has_more": len(messages) == limit,  # Hint if there are more messages
        }

        # An edit to a message does not change the cache key. A cached download URL would
        # therefore still be returned after an edit removes the document link.
        if use_cache and not has_document_urls:
            set_cached_messages(
                team.id,
                ticket_id,
                messages_page,
                last_message_at=last_message_at_str,
                after=after_str,
                viewer_verified=viewer_verified,
            )

        response_data = {**ticket_fields, **messages_page}
        response = Response(response_data)
        if has_document_urls:
            # A download URL works for anyone who holds it, so no browser or proxy may keep the response.
            response["Cache-Control"] = "no-store"
        return response


class WidgetTicketsView(APIView):
    """
    GET /api/conversations/v1/widget/tickets
    List all tickets for current widget_session_id (for conversation history).

    Security: Lists tickets by widget_session_id, not distinct_id.
    Users only see tickets from their browser session.
    """

    authentication_classes = [WidgetAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = (WidgetUserBurstThrottle, WidgetTicketsTeamThrottle)

    def get(self, request: Request) -> Response:
        """List tickets for a widget_session_id."""

        team: Team | None = request.auth  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        if not team:
            return Response({"error": "Authentication required"}, status=status.HTTP_403_FORBIDDEN)

        # Validate query parameters
        query_serializer = WidgetTicketsQuerySerializer(data=request.query_params)
        if not query_serializer.is_valid():
            return Response(
                {"error": "Invalid request data", "details": query_serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            identity_secrets = _request_identity_secrets(query_serializer.validated_data, team)
            verified_distinct_id = _verify_identity(query_serializer.validated_data, team, identity_secrets)
        except IdentityVerificationFailed as e:
            return Response({"error": e.public_error}, status=status.HTTP_403_FORBIDDEN)

        verified_email: str | None = None
        if verified_distinct_id is not None:
            verified_email = _verify_identity_claim(
                query_serializer.validated_data, team, verified_distinct_id, secrets=identity_secrets
            )
            cache_namespace = get_identity_tickets_cache_namespace(team.id)
            cache_key_id = (
                _identity_tickets_cache_key(cache_namespace, verified_distinct_id, verified_email)
                if cache_namespace
                else None
            )
        elif "widget_session_id" in query_serializer.validated_data:
            cache_key_id = str(query_serializer.validated_data["widget_session_id"])
        else:
            return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

        status_filter = query_serializer.validated_data.get("status")
        limit = query_serializer.validated_data["limit"]
        offset = query_serializer.validated_data["offset"]

        # Only cache the default first page (WIDGET_TICKETS_DEFAULT_LIMIT, offset=0)
        # used by widget polling. Custom limit/offset must bypass the cache — its
        # key doesn't include limit/offset, so serving it for other page sizes
        # returns the wrong slice (e.g. ?limit=2 getting the full cached page back).
        cacheable_key = cache_key_id if offset == 0 and limit == WIDGET_TICKETS_DEFAULT_LIMIT else None
        if cacheable_key is not None:
            cached = get_cached_tickets(team.id, cacheable_key, status_filter)
            if cached is not None:
                return Response(cached)

        # Build query
        if verified_distinct_id is not None:
            tickets_query = Ticket.objects.filter(team=team).filter(
                _identity_ticket_filter(
                    verified_distinct_id,
                    verified_email,
                    _identity_session_id(query_serializer.validated_data["identity_hash"]),
                )
            )
        else:
            tickets_query = Ticket.objects.filter(team=team, widget_session_id=cache_key_id).exclude(
                SIGNED_WIDGET_TICKET
            )

        if status_filter:
            tickets_query = tickets_query.filter(status=status_filter)

        # message_count, last_message_at, last_message_text are now denormalized on Ticket model

        # Order and paginate
        tickets = tickets_query.order_by("-created_at", "-id")[offset : offset + limit]
        total_count = tickets_query.count()

        # Serialize tickets
        ticket_list = []
        for ticket in tickets:
            ticket_list.append(
                {
                    "id": str(ticket.id),
                    "ticket_number": ticket.ticket_number,
                    "status": ticket.status,
                    "unread_count": ticket.unread_customer_count,  # Unread messages for customer
                    "last_message": ticket.last_message_text,  # Now from denormalized field
                    "last_message_at": ticket.last_message_at.isoformat() if ticket.last_message_at else None,
                    "message_count": ticket.message_count,
                    "created_at": ticket.created_at.isoformat(),
                }
            )

        response_data = {"count": total_count, "results": ticket_list}

        if verified_distinct_id is None and cache_key_id is not None and total_count > 0:
            set_cached_session_has_tickets(team.id, cache_key_id)

        # Cache first page (skip empty results to avoid stale cache after restore/migration)
        if cacheable_key is not None and total_count > 0:
            set_cached_tickets(team.id, cacheable_key, response_data, status_filter)

        return Response(response_data)


class WidgetMarkReadView(APIView):
    """
    POST /api/conversations/v1/widget/messages/<ticket_id>/read
    Mark all messages in a ticket as read by the customer.

    This resets unread_customer_count to 0.
    """

    authentication_classes = [WidgetAuthentication]
    permission_classes = [AllowAny]
    throttle_classes = WIDGET_WRITE_THROTTLES

    def post(self, request: Request, ticket_id: str) -> Response:
        """Mark ticket messages as read by customer."""

        team: Team | None = request.auth  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        if not team:
            return Response({"error": "Authentication required"}, status=status.HTTP_403_FORBIDDEN)

        # Validate ticket_id (URL parameter)
        try:
            ticket_id = str(serializers.UUIDField().to_internal_value(ticket_id))
        except ValidationError:
            return Response({"error": "Invalid ticket_id format"}, status=status.HTTP_400_BAD_REQUEST)

        # Validate request body
        body_serializer = WidgetMarkReadSerializer(data=request.data)
        if not body_serializer.is_valid():
            return Response(
                {"error": "Invalid request data", "details": body_serializer.errors}, status=status.HTTP_400_BAD_REQUEST
            )

        # Get ticket
        try:
            ticket = Ticket.objects.get(id=ticket_id, team=team)
        except Ticket.DoesNotExist:
            return Response({"error": "Ticket not found"}, status=status.HTTP_404_NOT_FOUND)

        # Verify ownership: identity mode uses distinct_id, legacy uses widget_session_id
        try:
            identity_secrets = _request_identity_secrets(body_serializer.validated_data, team)
            verified_distinct_id = _verify_identity(body_serializer.validated_data, team, identity_secrets)
        except IdentityVerificationFailed as e:
            return Response({"error": e.public_error}, status=status.HTTP_403_FORBIDDEN)

        if verified_distinct_id is not None:
            verified_email = _verify_identity_claim(
                body_serializer.validated_data, team, verified_distinct_id, secrets=identity_secrets
            )
            identity_session_id = _identity_session_id(body_serializer.validated_data["identity_hash"])
            if _viewer_ticket_match(verified_distinct_id, ticket, verified_email, identity_session_id) is None:
                return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
            cache_namespace = get_identity_tickets_cache_namespace(team.id)
            if cache_namespace:
                cache_invalidation_keys = [
                    _identity_tickets_cache_key(cache_namespace, verified_distinct_id, verified_email)
                ]
                if verified_email:
                    cache_invalidation_keys.append(
                        _identity_tickets_cache_key(cache_namespace, verified_distinct_id, None)
                    )
                rotate_identity_cache = False
            else:
                cache_invalidation_keys = []
                rotate_identity_cache = True
        elif "widget_session_id" in body_serializer.validated_data:
            widget_session_id = str(body_serializer.validated_data["widget_session_id"])
            if not _session_owns_ticket(ticket, widget_session_id):
                return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
            cache_invalidation_keys = [widget_session_id]
            rotate_identity_cache = False
        else:
            return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

        # Reset unread count for customer
        if ticket.unread_customer_count > 0:
            ticket.unread_customer_count = 0
            ticket.save(update_fields=["unread_customer_count", "updated_at"])
            if rotate_identity_cache:
                invalidate_identity_tickets_cache(team.id)
            for cache_invalidation_key in cache_invalidation_keys:
                invalidate_tickets_cache(team.id, cache_invalidation_key)

        return Response({"success": True, "unread_count": 0})

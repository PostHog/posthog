from dataclasses import asdict
from typing import Any, cast
from uuid import UUID

from drf_spectacular.openapi import AutoSchema
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.cdp_permissions import CDPLogPropertyAccessPermission
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.models import User
from posthog.scopes.catalog import APIScopeObject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.messaging.backend.facade.contracts import (
    EmailDeliveryStatus,
    EmailLogEventKind,
    EmailStatsGroupBy,
    EmailStatsInterval,
    TransactionalEmailLogEntry,
)
from products.messaging.backend.facade.transactional_email_log import (
    ACTIVITY_WINDOW_DAYS,
    EMAIL_STATUS_RETENTION_DAYS,
    MAX_CLICKS,
    MAX_CONVERSION_WINDOW_DAYS,
    MAX_IMPACT_SESSIONS,
    get_transactional_email,
    get_transactional_email_activity,
    list_transactional_emails,
    transactional_email_impact,
    transactional_email_impact_sessions,
    transactional_email_results,
    transactional_email_stats,
    transactional_email_stats_over_time,
)
from products.messaging.backend.presentation.query_concurrency import query_concurrency_slots
from products.messaging.backend.presentation.views.message_templates import (
    require_email_impact,
    require_email_impact_or_messaging_home,
)
from products.workflows.backend.facade.api import get_workflow_view_access
from products.workflows.backend.facade.contracts import WorkflowViewAccess

RETENTION_NOTE = f"The log keeps sends for {EMAIL_STATUS_RETENTION_DAYS} days."


class DateRangeQuerySerializer(serializers.Serializer):
    date_from = serializers.DateTimeField(
        required=False,
        help_text=f"Only sends queued at or after this time. Defaults to 7 days ago. {RETENTION_NOTE}",
    )
    date_to = serializers.DateTimeField(
        required=False, help_text="Only sends queued before this time. Defaults to now."
    )


class TransactionalEmailLogListQuerySerializer(DateRangeQuerySerializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="A `message_id` for an exact match, or part of the recipient's email address.",
    )
    status = serializers.ChoiceField(
        choices=EmailDeliveryStatus.choices, required=False, help_text="Only sends in this delivery status."
    )
    reason = serializers.CharField(
        required=False,
        max_length=64,
        help_text="Only sends whose delivery status has this reason, such as `soft` for a soft bounce or "
        "`sending_paused` for a send skipped while sending was paused.",
    )
    workflow_id = serializers.UUIDField(
        required=False, help_text="Only sends of the transactional email backed by this workflow."
    )
    clicked = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="When true, only sends with at least one link click; when false, only sends without clicks.",
    )
    limit = serializers.IntegerField(required=False, default=50, min_value=1, max_value=200, help_text="Page size.")
    offset = serializers.IntegerField(required=False, default=0, min_value=0, help_text="Sends to skip.")


class TransactionalEmailLogEntrySerializer(serializers.Serializer):
    message_id = serializers.CharField(help_text="The `message_id` that the send returned.")
    created_at = serializers.DateTimeField(help_text="When the send was queued.")
    status = serializers.ChoiceField(
        choices=EmailDeliveryStatus.choices,
        help_text="The email's delivery status. `queued` waits to go out, `sent` reached the email provider, "
        "`delivered` was accepted by the recipient's mail server, `bounced` and `complained` came back later, and "
        "`failed` was not sent.",
    )
    status_at = serializers.DateTimeField(help_text="When the email reached its delivery status.")
    reason = serializers.CharField(
        allow_null=True, help_text="Why a failed email was not sent, or the bounce type. Null otherwise."
    )
    recipient = serializers.CharField(help_text="The address the email was sent to.")
    workflow_id = serializers.CharField(help_text="The workflow behind the transactional email.")
    template_id = serializers.CharField(
        allow_null=True, help_text="The transactional email template. Null when it no longer exists."
    )
    template_name = serializers.CharField(help_text="The template's name. Empty when it was deleted.")
    code_email_id = serializers.CharField(
        allow_null=True,
        help_text="The email sent from code under a `template_key`, for a send that has no template. Null otherwise.",
    )
    sending_domain = serializers.CharField(help_text="The domain the email was sent from. Empty before it was sent.")
    opened = serializers.BooleanField(help_text="Whether the recipient opened the email.")
    clicked = serializers.BooleanField(help_text="Whether the recipient clicked a link in the email.")


class TransactionalEmailLogListSerializer(serializers.Serializer):
    results = TransactionalEmailLogEntrySerializer(many=True, help_text="Sends, newest first.")
    has_more = serializers.BooleanField(help_text="Whether another page follows.")


class TransactionalEmailLogEventSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=EmailLogEventKind.choices,
        help_text="What happened. The delivery statuses, plus `opened` and `clicked` for what the recipient did.",
    )
    at = serializers.DateTimeField(help_text="When it happened.")
    reason = serializers.CharField(allow_null=True, help_text="Why a send failed, or the bounce type. Null otherwise.")


class TransactionalEmailTrackingSerializer(serializers.Serializer):
    opens = serializers.BooleanField(
        help_text="False when the email went out with open tracking off, so it can never record an open."
    )
    clicks = serializers.BooleanField(
        help_text="False when the email went out with click tracking off, so it can never record a click."
    )


class TransactionalEmailLogDetailSerializer(TransactionalEmailLogEntrySerializer):
    timeline = TransactionalEmailLogEventSerializer(many=True, help_text="Everything that happened, oldest first.")
    subject = serializers.CharField(help_text="The subject the email went out with. Empty when it was never sent.")
    distinct_id = serializers.CharField(help_text="The distinct ID the send named. Empty when it named none.")
    action_id = serializers.CharField(
        help_text="The workflow step that sent the email, which the rendered email is stored under. Empty when no "
        "rendered email was stored."
    )
    sensitive = serializers.BooleanField(
        help_text="True when the template is marked sensitive, so no rendered body or subject values are kept."
    )
    tracking = TransactionalEmailTrackingSerializer(
        help_text="What PostHog tracked for this email, in the terms of the send request's `tracking` option. Each "
        "kind reads true until the email's sent status arrives, and for an email sent before PostHog recorded it."
    )


class TransactionalEmailStatsQuerySerializer(DateRangeQuerySerializer):
    group_by = serializers.ChoiceField(
        choices=EmailStatsGroupBy.choices,
        default=EmailStatsGroupBy.TEMPLATE,
        help_text="Count per template or per sending domain.",
    )


class TransactionalEmailStatsRowSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="The template ID or the sending domain.")
    label = serializers.CharField(  # type: ignore[assignment]
        help_text="The template name or the sending domain. Empty for a deleted template."
    )
    template_id = serializers.CharField(
        allow_null=True,
        help_text="The template that sent this row's emails. Null for a deleted template, emails sent from code, "
        "and a sending domain.",
    )
    code_email_id = serializers.CharField(
        allow_null=True,
        help_text="The email sent from code under a `template_key`, for a row of sends that have no template. "
        "Null otherwise.",
    )
    sent = serializers.IntegerField(help_text="Emails that reached the email provider.")
    delivered = serializers.IntegerField(help_text="Emails the recipient's mail server accepted.")
    bounced = serializers.IntegerField(help_text="Emails that bounced.")
    complained = serializers.IntegerField(help_text="Emails the recipient marked as spam.")
    opened = serializers.IntegerField(help_text="Emails the recipient opened.")
    clicked = serializers.IntegerField(help_text="Emails where the recipient clicked a link.")
    failed = serializers.IntegerField(help_text="Emails that were not sent.")


class TransactionalEmailStatsSerializer(serializers.Serializer):
    results = TransactionalEmailStatsRowSerializer(many=True, help_text="One row per group, busiest first.")


class TransactionalEmailStatsCountsSerializer(serializers.Serializer):
    sent = serializers.IntegerField(help_text="Emails that reached the email provider.")
    delivered = serializers.IntegerField(help_text="Emails the recipient's mail server accepted.")
    bounced = serializers.IntegerField(help_text="Emails that bounced.")
    complained = serializers.IntegerField(help_text="Emails the recipient marked as spam.")
    failed = serializers.IntegerField(help_text="Emails that were not sent.")


class TransactionalEmailStatsBucketSerializer(serializers.Serializer):
    start = serializers.DateTimeField(help_text="When this time bucket starts.")
    counts = TransactionalEmailStatsCountsSerializer(help_text="Sends queued during this bucket.")


class TransactionalEmailStatsOverTimeSerializer(serializers.Serializer):
    interval = serializers.ChoiceField(
        choices=EmailStatsInterval.choices,
        help_text="The width of each bucket. A `minute` bucket spans five minutes.",
    )
    timezone = serializers.CharField(help_text="The project timezone that the buckets start in.")
    buckets = TransactionalEmailStatsBucketSerializer(many=True, help_text="Every bucket in the period, oldest first.")
    previous = TransactionalEmailStatsCountsSerializer(
        allow_null=True,
        help_text="Totals for the same length of time just before the period. Null when retention no longer covers it.",
    )


class TransactionalEmailResultsQuerySerializer(DateRangeQuerySerializer):
    workflow_id = serializers.UUIDField(help_text="The workflow behind the transactional email.")
    event = serializers.CharField(help_text="The event that counts as a conversion, such as `signed_up`.")
    window_days = serializers.IntegerField(
        required=False,
        default=7,
        min_value=1,
        max_value=MAX_CONVERSION_WINDOW_DAYS,
        help_text="How many days after the first send the event still counts.",
    )
    revenue_property = serializers.CharField(
        required=False, allow_blank=True, help_text="An event property holding a revenue amount to add up."
    )


class TransactionalEmailResultsSerializer(serializers.Serializer):
    recipients = serializers.IntegerField(help_text="People the email was sent to in the date range.")
    converted = serializers.IntegerField(help_text="Of those, people who did the event within the window.")
    revenue = serializers.FloatField(help_text="The sum of the revenue property on those events.")
    median_hours_to_convert = serializers.FloatField(
        allow_null=True, help_text="Median hours from the first send to the first conversion. Null when none converted."
    )


class TransactionalEmailImpactQuerySerializer(DateRangeQuerySerializer):
    workflow_id = serializers.UUIDField(help_text="The workflow behind the transactional email.")
    event = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The event that counts as a conversion, such as `signed_up`. Leave it out for the funnel alone.",
    )


class TransactionalEmailConversionsSerializer(serializers.Serializer):
    sends = serializers.IntegerField(help_text="Sends in this group that named a person, newest 10,000 at most.")
    converted = serializers.IntegerField(
        help_text="Of those, sends whose person did the event within window_days of the click, or of the send when "
        "nobody clicked."
    )


class TransactionalEmailImpactSerializer(serializers.Serializer):
    sent = serializers.IntegerField(help_text="Sends that left PostHog, including those that bounced.")
    delivered = serializers.IntegerField(help_text="Sends the recipient's mail server accepted.")
    opened = serializers.IntegerField(help_text="Sends opened at least once.")
    clicked = serializers.IntegerField(help_text="Sends with at least one tracked link click.")
    not_clicked = serializers.IntegerField(help_text="Delivered sends nobody clicked, of those that tracked clicks.")
    untracked = serializers.IntegerField(
        help_text="Sends that went out with open and click tracking off, counted by when they were queued like the "
        "other counts. They can't record an open or a click."
    )
    clicks_untracked = serializers.IntegerField(
        help_text="Sends that went out with opens tracked and click tracking off, counted like `untracked`. They "
        "can't record a click, so `not_clicked` and `without_click` leave them out, along with the `untracked` sends."
    )
    window_days = serializers.IntegerField(help_text="How many days after the click or the send the event counts.")
    after_click = TransactionalEmailConversionsSerializer(
        allow_null=True, help_text="Clicked sends and how many converted. Null without an event."
    )
    without_click = TransactionalEmailConversionsSerializer(
        allow_null=True, help_text="Delivered sends nobody clicked and how many converted. Null without an event."
    )
    sessions = serializers.IntegerField(
        allow_null=True,
        help_text="Sessions with a pageview from a link in this email: the pageview URL carries the ph_workflow_run "
        "tag of one of its clicked sends, up to window_days after the period. Reads the newest 10,000 clicked sends "
        "at most, see sessions_capped_at. Sends that went out while link tagging was off carry no tag. Null when "
        "link_tagging_enabled is false, when the user has no access to querying events, or when the count could not "
        "be computed.",
    )
    sessions_capped_at = serializers.IntegerField(
        allow_null=True,
        help_text="Set when the period has more clicked sends than sessions reads: sessions then counts only the "
        "newest this many clicked sends. Null when sessions covers every clicked send, or when sessions is null.",
    )
    link_tagging_enabled = serializers.BooleanField(
        help_text="Whether the project setting that tags tracked links on the sender's own domain with "
        "ph_workflow_run is on now. The tag connects a click to its session. When false, sessions is null. Set it "
        "with workflows_config.email_workflow_run_link_tag_enabled in the project settings."
    )


class TransactionalEmailImpactSessionsQuerySerializer(DateRangeQuerySerializer):
    workflow_id = serializers.UUIDField(
        required=False,
        help_text="The workflow behind the transactional email. Omit it for sessions from every workflow you can view.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=MAX_IMPACT_SESSIONS,
        min_value=1,
        max_value=MAX_IMPACT_SESSIONS,
        help_text=f"How many sessions to return, at most {MAX_IMPACT_SESSIONS}.",
    )
    landed_before = serializers.DateTimeField(
        required=False,
        help_text="Only sessions whose first pageview from a link in the sends read came before this time. "
        "Applied before the 200-session limit.",
    )


class TransactionalEmailImpactSessionSerializer(serializers.Serializer):
    session_id = serializers.CharField(help_text="The session ID, the same one session recordings use.")
    message_id = serializers.CharField(
        help_text="The send in the ph_workflow_run tag of the session's earliest pageview from the sends read."
    )
    workflow_id = serializers.CharField(help_text="The workflow behind that send.")
    first_pageview_at = serializers.DateTimeField(
        help_text="The session's earliest pageview from a link in the sends read."
    )


class TransactionalEmailImpactSessionsSerializer(serializers.Serializer):
    sessions = TransactionalEmailImpactSessionSerializer(
        many=True,
        help_text="Sessions with a pageview whose URL carries the ph_workflow_run tag of a clicked send read, up to 7 "
        "days after the period, newest first pageview first, 200 at most. Empty while link tagging is off, when "
        "`impact` returns no session count.",
    )
    has_more = serializers.BooleanField(
        help_text="True when sessions may be left out: there are more than `limit`, or only the newest clicked sends "
        "were read, because they reach 10,000 or more than one query holds."
    )
    link_tagging_enabled = serializers.BooleanField(
        help_text="Whether the project tags email links with ph_workflow_run. When false, sessions is always empty."
    )


def _entry_data(entry: TransactionalEmailLogEntry) -> dict[str, Any]:
    return {
        "message_id": entry.message_id,
        "created_at": entry.created_at,
        "status": entry.status.value,
        "status_at": entry.status_at,
        "reason": entry.reason,
        "recipient": entry.recipient,
        "workflow_id": entry.workflow_id,
        "template_id": entry.template_id,
        "template_name": entry.template_name,
        "code_email_id": entry.code_email_id,
        "sending_domain": entry.sending_domain,
        "opened": entry.opened,
        "clicked": entry.clicked,
    }


class TransactionalEmailActivityEventSerializer(serializers.Serializer):
    uuid = serializers.CharField(help_text="The event's UUID.")
    event = serializers.CharField(help_text="The event name, such as `$pageview` or a custom event.")
    timestamp = serializers.DateTimeField(help_text="When the event happened.")
    current_url = serializers.CharField(allow_null=True, help_text="The page the person was on. Null when not set.")
    pathname = serializers.CharField(allow_null=True, help_text="The path of that page, such as `/pricing`.")
    session_id = serializers.CharField(
        allow_null=True,
        help_text="The session the event belongs to. Use it to find the session recording. Null for events "
        "captured without a session, such as server-side events.",
    )
    event_type = serializers.CharField(
        allow_null=True, help_text="What an autocaptured event did, such as `click` or `submit`. Null otherwise."
    )
    elements_chain = serializers.CharField(
        allow_blank=True,
        help_text="The element an autocaptured event happened on, with its parents. Empty for other events.",
    )


class TransactionalEmailActivitySessionSerializer(serializers.Serializer):
    session_id = serializers.CharField(help_text="The session ID, the same one session recordings use.")
    first_event_at = serializers.DateTimeField(help_text="The first event of this session in the window.")
    last_event_at = serializers.DateTimeField(help_text="The last event of this session in the window.")
    event_count = serializers.IntegerField(help_text="How many of the returned events belong to this session.")
    started_after_send = serializers.BooleanField(
        help_text="True when none of the session's events came before the send, so the person started it after "
        "the email."
    )


class TransactionalEmailActivitySerializer(serializers.Serializer):
    distinct_id = serializers.CharField(
        help_text="The distinct ID the send named. Empty when it named none, and then there are no events."
    )
    sent_at = serializers.DateTimeField(
        help_text="When the email went to the provider, or when it was queued if it was never sent."
    )
    before = TransactionalEmailActivityEventSerializer(
        many=True, help_text="The person's events in the week before the send, oldest first."
    )
    after = TransactionalEmailActivityEventSerializer(
        many=True, help_text="The person's events in the week after the send, oldest first."
    )
    has_more_before = serializers.BooleanField(help_text="True when older events in the window were left out.")
    has_more_after = serializers.BooleanField(help_text="True when later events in the window were left out.")
    sessions = TransactionalEmailActivitySessionSerializer(
        many=True, help_text="The sessions the returned events belong to, in the order they first appear."
    )


class TransactionalEmailClickSerializer(serializers.Serializer):
    at = serializers.DateTimeField(help_text="When the recipient clicked.")
    link_url = serializers.CharField(
        allow_null=True,
        help_text="The link that was clicked, with no path for an email marked sensitive. Null when no engagement "
        "event of the click carries a link: the project or the send turned engagement events off, the send named no "
        "distinct ID, or the link could not be read.",
    )


class TransactionalEmailSendActivitySerializer(TransactionalEmailActivitySerializer):
    clicks = TransactionalEmailClickSerializer(
        many=True, help_text=f"The newest {MAX_CLICKS} clicks on the email's links, oldest first."
    )
    has_more_clicks = serializers.BooleanField(help_text="True when older clicks were left out.")


class _PageSchema(AutoSchema):
    # The list returns one page object with `has_more`, so drf-spectacular must not wrap it in an array.
    def _is_list_view(self, serializer: object = None) -> bool:
        return False


@extend_schema(extensions={"x-swagger-tag": "email_logs"})
class TransactionalEmailLogViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    schema = _PageSchema()
    permission_classes = [CDPLogPropertyAccessPermission]
    scope_object = "hog_flow"
    scope_object_read_actions = [
        "list",
        "retrieve",
        "activity",
        "stats",
        "stats_over_time",
        "results",
        "impact",
        "impact_sessions",
    ]

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Sends name their recipients and distinct IDs, the person data the workflow invocation and asset endpoints guard.
        if self.action in ("list", "retrieve"):
            return ["hog_flow:read", "person:read"]
        # Results count any event the caller names, so they read event data the way a query does.
        if self.action in ("results", "impact", "impact_sessions"):
            return ["hog_flow:read", "query:read"]
        # Activity reads the recipient's events, so it needs person and event access.
        if self.action == "activity":
            return ["hog_flow:read", "person:read", "query:read"]
        return None

    def _workflow_access(self) -> WorkflowViewAccess:
        # Sends inherit the access of the workflow behind their email.
        return get_workflow_view_access(team_id=self.team_id, subject=Subject(user_id=self.user_access_control.user.pk))

    def _require_access(self, *resources: APIScopeObject) -> None:
        # Session users skip API scopes, and access control checks only the hog_flow scope_object.
        for resource in resources:
            if not authorization.check(
                resource=Resource(type=ResourceType(resource), project_id=self.team_id), action=Action.VIEW
            ):
                raise PermissionDenied(f"You need access to {resource} data to see transactional email recipients.")

    @validated_request(
        query_serializer=TransactionalEmailLogListQuerySerializer,
        responses={
            200: OpenApiResponse(response=TransactionalEmailLogListSerializer),
            403: OpenApiResponse(description="The user has no access to persons."),
        },
        summary="List transactional email sends",
        operation_id="transactional_email_log_list",
        description=f"List the project's transactional email sends, newest first. {RETENTION_NOTE}",
    )
    def list(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        self._require_access("person")
        query = request.validated_query_data
        with query_concurrency_slots(self.team):
            entries, has_more = list_transactional_emails(
                self.team_id,
                search=query.get("search"),
                status=EmailDeliveryStatus(query["status"]) if query.get("status") else None,
                reason=query.get("reason") or None,
                workflow_id=str(query["workflow_id"]) if query.get("workflow_id") else None,
                clicked=query.get("clicked"),
                date_from=query.get("date_from"),
                date_to=query.get("date_to"),
                limit=query["limit"],
                offset=query["offset"],
                access=self._workflow_access(),
            )
        return Response(
            TransactionalEmailLogListSerializer(
                {"results": [_entry_data(entry) for entry in entries], "has_more": has_more}
            ).data
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="The `message_id` that the send returned.",
            )
        ],
        responses={
            200: TransactionalEmailLogDetailSerializer,
            403: OpenApiResponse(description="The user has no access to persons."),
            404: OpenApiResponse(description="No send of this project has this ID, or it is older than the log keeps."),
        },
        summary="Get a transactional email send",
        description="Get one send with its timeline: when it was queued, sent, delivered, opened and clicked.",
    )
    def retrieve(self, request: Request, *args: Any, pk: str | None = None, **kwargs: Any) -> Response:
        self._require_access("person")
        try:
            message_id = UUID(str(pk))
        except ValueError:
            raise NotFound()
        with query_concurrency_slots(self.team):
            detail = get_transactional_email(self.team_id, message_id, access=self._workflow_access())
        if detail is None:
            raise NotFound()
        data = {
            **_entry_data(detail.entry),
            "timeline": [
                {"kind": event.kind.value, "at": event.at, "reason": event.reason} for event in detail.timeline
            ],
            "subject": detail.subject,
            "distinct_id": detail.distinct_id,
            "action_id": detail.action_id,
            "sensitive": detail.sensitive,
            "tracking": {"opens": detail.tracking.opens, "clicks": detail.tracking.clicks},
        }
        return Response(TransactionalEmailLogDetailSerializer(data).data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="The `message_id` that the send returned.",
            )
        ],
        responses={
            200: TransactionalEmailSendActivitySerializer,
            403: OpenApiResponse(description="The user has no access to persons or to querying events."),
            404: OpenApiResponse(description="No send of this project has this ID, or it is older than the log keeps."),
        },
        summary="Get what a transactional email's recipient did around the send",
        description=f"The recipient's events in the {ACTIVITY_WINDOW_DAYS} days before and after one send, with the "
        f"sessions they belong to, and the newest {MAX_CLICKS} clicks on the email's links.",
    )
    @action(detail=True, methods=["GET"])
    def activity(self, request: Request, *args: Any, pk: str | None = None, **kwargs: Any) -> Response:
        try:
            message_id = UUID(str(pk))
        except ValueError:
            raise NotFound()
        self._require_access("person", "query")
        with query_concurrency_slots(self.team):
            activity = get_transactional_email_activity(
                self.team, cast(User, request.user), message_id, access=self._workflow_access()
            )
        if activity is None:
            raise NotFound()
        data = asdict(activity)
        return Response(TransactionalEmailSendActivitySerializer({**data.pop("recipient"), **data}).data)

    @validated_request(
        query_serializer=TransactionalEmailStatsQuerySerializer,
        responses={200: OpenApiResponse(response=TransactionalEmailStatsSerializer)},
        summary="Get transactional email delivery stats",
        description="Count sends by delivery status, opens and clicks, per template or per sending domain.",
    )
    @action(detail=False, methods=["GET"])
    def stats(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        query = request.validated_query_data
        with query_concurrency_slots(self.team):
            rows = transactional_email_stats(
                self.team_id,
                EmailStatsGroupBy(query["group_by"]),
                date_from=query.get("date_from"),
                date_to=query.get("date_to"),
                access=self._workflow_access(),
            )
        return Response(TransactionalEmailStatsSerializer({"results": [asdict(row) for row in rows]}).data)

    @validated_request(
        query_serializer=DateRangeQuerySerializer,
        responses={200: OpenApiResponse(response=TransactionalEmailStatsOverTimeSerializer)},
        summary="Get transactional email delivery stats over time",
        description="Count sends by delivery status per time bucket, with totals for the period before.",
    )
    @action(detail=False, methods=["GET"])
    def stats_over_time(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        query = request.validated_query_data
        with query_concurrency_slots(self.team):
            stats = transactional_email_stats_over_time(
                self.team_id,
                self.team.timezone,
                date_from=query.get("date_from"),
                date_to=query.get("date_to"),
                access=self._workflow_access(),
            )
        return Response(TransactionalEmailStatsOverTimeSerializer(asdict(stats)).data)

    @validated_request(
        query_serializer=TransactionalEmailResultsQuerySerializer,
        responses={
            200: OpenApiResponse(response=TransactionalEmailResultsSerializer),
            403: OpenApiResponse(
                description="The personal API key or OAuth token lacks the `hog_flow:read` or `query:read` scope, or the user "
                "has no access to workflows in this project or to querying events."
            ),
            404: OpenApiResponse(description="The project has no such workflow, or the user may not view it."),
        },
        summary="Get what happened after a transactional email",
        description="Of the people a transactional email was sent to, count those who did an event within a window "
        "after their first send, and add up the revenue on those events.",
    )
    @action(detail=False, methods=["GET"])
    def results(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        query = request.validated_query_data
        workflow_id = str(query["workflow_id"])
        if workflow_id not in self._workflow_access().viewable_ids:
            raise NotFound()
        if not authorization.check(
            resource=Resource(type=ResourceType.QUERY, project_id=self.team_id), action=Action.VIEW
        ):
            raise PermissionDenied("You need access to querying events to count conversions.")
        with query_concurrency_slots(self.team):
            outcome = transactional_email_results(
                self.team,
                cast(User, request.user),
                workflow_id,
                query["event"],
                window_days=query["window_days"],
                revenue_property=query.get("revenue_property") or None,
                date_from=query.get("date_from"),
                date_to=query.get("date_to"),
            )
        return Response(TransactionalEmailResultsSerializer(asdict(outcome)).data)

    @validated_request(
        query_serializer=TransactionalEmailImpactQuerySerializer,
        responses={
            200: OpenApiResponse(response=TransactionalEmailImpactSerializer),
            403: OpenApiResponse(
                description="The personal API key or OAuth token lacks the `hog_flow:read` or `query:read` scope, the user has "
                "no access to workflows in this project, or an event was named and the user has no access to querying events."
            ),
            404: OpenApiResponse(description="The project has no such workflow, or the user may not view it."),
        },
        summary="Get how far a transactional email's sends got",
        description="Count one email's sends that were sent, delivered, opened and clicked, and the sessions with a "
        "pageview from its links. With an event, also count "
        "the clicked sends whose person did it within a week of the click, against delivered sends nobody clicked.",
    )
    @action(detail=False, methods=["GET"])
    def impact(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        require_email_impact(self.team)
        query = request.validated_query_data
        workflow_id = str(query["workflow_id"])
        if workflow_id not in self._workflow_access().viewable_ids:
            raise NotFound()
        event = query.get("event") or None
        can_query_events = authorization.check(
            resource=Resource(type=ResourceType.QUERY, project_id=self.team_id), action=Action.VIEW
        )
        if event and not can_query_events:
            raise PermissionDenied("You need access to querying events to count conversions.")
        with query_concurrency_slots(self.team):
            impact = transactional_email_impact(
                self.team,
                cast(User, request.user),
                workflow_id,
                event,
                can_query_events=can_query_events,
                date_from=query.get("date_from"),
                date_to=query.get("date_to"),
            )
        return Response(TransactionalEmailImpactSerializer(asdict(impact)).data)

    @validated_request(
        query_serializer=TransactionalEmailImpactSessionsQuerySerializer,
        responses={
            200: OpenApiResponse(response=TransactionalEmailImpactSessionsSerializer),
            403: OpenApiResponse(
                description="The personal API key or OAuth token lacks the `hog_flow:read` or `query:read` scope, or the "
                "user has no access to workflows in this project or to querying events."
            ),
            404: OpenApiResponse(description="The project has no such workflow, or the user may not view it."),
        },
        summary="List the sessions with a pageview from a transactional email",
        description="List the newest sessions with a pageview from a link in one email, the sessions `impact` counts. "
        "Without `workflow_id`, list them across every workflow you can view.",
    )
    @action(detail=False, methods=["GET"])
    def impact_sessions(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        require_email_impact_or_messaging_home(self.team, user=request.user, organization=self.organization)
        query = request.validated_query_data
        workflow_id = str(query["workflow_id"]) if query.get("workflow_id") else None
        access = self._workflow_access()
        if workflow_id is not None and workflow_id not in access.viewable_ids:
            raise NotFound()
        if not authorization.check(
            resource=Resource(type=ResourceType.QUERY, project_id=self.team_id), action=Action.VIEW
        ):
            raise PermissionDenied("You need access to querying events to list sessions.")
        with query_concurrency_slots(self.team):
            sessions = transactional_email_impact_sessions(
                self.team,
                cast(User, request.user),
                workflow_id,
                access=None if workflow_id else access,
                date_from=query.get("date_from"),
                date_to=query.get("date_to"),
                landed_before=query.get("landed_before"),
                limit=query["limit"],
            )
        return Response(TransactionalEmailImpactSessionsSerializer(asdict(sessions)).data)

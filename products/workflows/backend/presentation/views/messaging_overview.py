from datetime import datetime
from uuid import UUID

from django.db.models import TextChoices
from django.utils import timezone

from drf_spectacular.utils import OpenApiParameter, extend_schema_field
from rest_framework import serializers

from posthog.api.fields import JSONTolerantListField
from posthog.api.utils import parse_id_list

from products.workflows.backend.facade.enums import (
    HogFlowState,
    MessageChannel,
    MessagingAttentionReason,
    MessagingHealthStatus,
    MessagingOverviewKind,
    MessagingOverviewPreset,
    MessagingOverviewTab,
)
from products.workflows.backend.facade.messaging_overview import (
    DEFAULT_PAGE_SIZE,
    MAX_ATTENTION_ROWS,
    MAX_PAGE_SIZE,
    MessageFilterError,
    MessageRow,
    OverviewQuery,
    OverviewRangeError,
    parse_message_filters,
    resolve_window,
)

COUNT_HELP = "Event counts in the range, not unique recipients."
MAX_FILTERS = 20
MAX_FILTER_LENGTH = 255
FILTER_HELP_TEXT = (
    "Filters for the `messages` list, repeated once per filter, such as `filter=type:broadcast&filter=-tag:test`. "
    "Each is `key:value`, or `-key:value` to exclude, and matches without regard to case. "
    "Keys: `type` (workflow, broadcast or transactional), `channel` (email or push), "
    "`status` (the workflow status draft or active, the broadcast state, or paused), `tag`, and "
    "`owner` (the creator's UUID, email or full name). Values of one key match any; different keys must all match. "
    "Totals, series, health, highlights, attention and tab counts ignore it."
)
# Generated clients repeat an array's key only when the spec marks it exploded, and the query serializer's own
# parameter carries no explode, so the view adds this one after it.
FILTER_PARAMETER = OpenApiParameter(
    name="filter",
    type={"type": "array", "items": {"type": "string", "maxLength": MAX_FILTER_LENGTH}, "maxItems": MAX_FILTERS},
    location=OpenApiParameter.QUERY,
    required=False,
    explode=True,
    description=FILTER_HELP_TEXT,
)


class MessagingBroadcastState(TextChoices):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    SENDING = "sending"
    SENT = "sent"
    PARTIALLY_SENT = "partially_sent"
    FAILED = "failed"
    ARCHIVED = "archived"


class MessagingOverviewInterval(TextChoices):
    HOUR = "hour", "Hour"
    DAY = "day", "Day"


class MessagingOverviewQuerySerializer(serializers.Serializer):
    date_from = serializers.CharField(
        required=False,
        default=MessagingOverviewPreset.LAST_7_DAYS,
        help_text=(
            "A preset (`24h`, `7d`, `30d` or `90d`) or an ISO 8601 datetime. Presets of days cover whole UTC "
            "days, today included. A datetime can be at most 90 days ago, because metrics are kept for 90 days."
        ),
    )
    date_to = serializers.DateTimeField(
        required=False,
        help_text="End of the range as an ISO 8601 datetime, when date_from is a datetime. Defaults to now.",
    )
    workflow_ids = serializers.CharField(
        required=False,
        help_text="Comma-separated workflow IDs. Only these messages count. Omit it for every message you can view.",
    )
    tab = serializers.ChoiceField(
        choices=MessagingOverviewTab.choices,
        required=False,
        default=MessagingOverviewTab.ALL,
        help_text="Which messages the `messages` list shows. Totals, series and health cover every selected message.",
    )
    search = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=200, help_text="Case-insensitive message name filter."
    )
    filter = JSONTolerantListField(
        child=serializers.CharField(max_length=MAX_FILTER_LENGTH),
        required=False,
        default=list,
        max_length=MAX_FILTERS,
        help_text=FILTER_HELP_TEXT,
    )
    limit = serializers.IntegerField(
        required=False, default=DEFAULT_PAGE_SIZE, min_value=1, max_value=MAX_PAGE_SIZE, help_text="Page size."
    )
    offset = serializers.IntegerField(required=False, default=0, min_value=0, help_text="Messages to skip.")

    def validate(self, data: dict) -> dict:
        raw_from: str = data["date_from"]
        try:
            if raw_from in MessagingOverviewPreset.values:
                if data.get("date_to") is not None:
                    raise serializers.ValidationError({"date_to": "Use date_to only with a datetime date_from."})
                window = resolve_window(now=timezone.now(), preset=raw_from)
            else:
                window = resolve_window(now=timezone.now(), date_from=_datetime(raw_from), date_to=data.get("date_to"))
        except OverviewRangeError as error:
            raise serializers.ValidationError({"date_from": str(error)})
        workflow_ids = parse_id_list(data.get("workflow_ids"), name="workflow_ids", parse=_uuid_string)
        try:
            filters = parse_message_filters(data["filter"])
        except MessageFilterError as error:
            raise serializers.ValidationError({"filter": str(error)})
        data["query"] = OverviewQuery(
            window=window,
            workflow_ids=frozenset(workflow_ids) if workflow_ids is not None else None,
            tab=MessagingOverviewTab(data["tab"]),
            search=data["search"],
            filters=filters,
            limit=data["limit"],
            offset=data["offset"],
        )
        return data


def _datetime(value: str) -> datetime:
    try:
        return serializers.DateTimeField().to_internal_value(value)
    except serializers.ValidationError as error:
        raise serializers.ValidationError({"date_from": error.detail})


def _uuid_string(value: str) -> str:
    return str(UUID(value))


class MessagingCountsSerializer(serializers.Serializer):
    email_sent = serializers.IntegerField(help_text=f"Emails sent. {COUNT_HELP}")
    email_untracked = serializers.IntegerField(
        help_text=(
            "Emails sent with open and click tracking off, part of email_sent. These can record no open or click. "
            f"A send with only click tracking off is not counted here. {COUNT_HELP}"
        )
    )
    email_delivered = serializers.IntegerField(help_text=f"Emails the recipient's mail server accepted. {COUNT_HELP}")
    email_opened = serializers.IntegerField(help_text=f"Email opens. {COUNT_HELP}")
    email_clicked = serializers.IntegerField(help_text=f"Email link clicks. {COUNT_HELP}")
    email_bounced = serializers.IntegerField(help_text=f"Email bounces, soft and hard. {COUNT_HELP}")
    email_bounced_hard = serializers.IntegerField(help_text=f"Hard bounces, part of email_bounced. {COUNT_HELP}")
    email_complained = serializers.IntegerField(help_text=f"Spam complaints. {COUNT_HELP}")
    email_failed = serializers.IntegerField(help_text=f"Emails that failed to send. {COUNT_HELP}")
    push_sent = serializers.IntegerField(help_text=f"Push notifications sent. {COUNT_HELP}")
    push_skipped = serializers.IntegerField(help_text=f"Push sends skipped: no eligible device. {COUNT_HELP}")
    push_failed = serializers.IntegerField(help_text=f"Push notifications that failed to send. {COUNT_HELP}")
    push_opened = serializers.IntegerField(help_text=f"Push notification opens. {COUNT_HELP}")
    workflow_conversions = serializers.IntegerField(help_text=f"Runs that reached the workflow's goal. {COUNT_HELP}")


class MessagingSeriesSerializer(serializers.Serializer):
    labels = serializers.ListField(
        child=serializers.DateTimeField(), help_text="Bucket starts in UTC, one hour or one day apart."
    )
    sent = serializers.ListField(child=serializers.IntegerField(), help_text="Emails and push notifications sent.")
    delivered = serializers.ListField(child=serializers.IntegerField(), help_text="Emails delivered.")
    opened = serializers.ListField(child=serializers.IntegerField(), help_text="Email and push opens.")
    clicked = serializers.ListField(child=serializers.IntegerField(), help_text="Email link clicks.")
    workflow_conversions = serializers.ListField(
        child=serializers.IntegerField(), help_text="Runs that reached the workflow's goal."
    )


class MessagingSendingAllowanceSerializer(serializers.Serializer):
    tier = serializers.IntegerField(help_text="The project's email sending tier.")
    emails_per_day = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Emails the tier allows per day. Null while sending tiers cap no sends, "
            "or when the project's tier could not be read."
        ),
    )
    emails_sent_last_day = serializers.IntegerField(help_text="Emails sent in the last 24 hours.")


class MessagingHealthSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=MessagingHealthStatus.choices, help_text="Overall email health.")
    status_reasons = serializers.ListField(
        child=serializers.ChoiceField(choices=MessagingAttentionReason.choices),
        help_text="Why the status is not healthy.",
    )
    emails_sent = serializers.IntegerField(help_text="Emails sent in the range.")
    hard_bounce_rate = serializers.FloatField(
        allow_null=True, help_text="Hard bounces per email sent. Null with no sends."
    )
    complaint_rate = serializers.FloatField(
        allow_null=True, help_text="Spam complaints per email sent. Null with no sends."
    )
    failure_rate = serializers.FloatField(
        allow_null=True, help_text="Failed emails per email attempted. Null with no attempts."
    )
    max_bounce_rate = serializers.FloatField(help_text="The hard bounce rate at which sending is at risk.")
    max_complaint_rate = serializers.FloatField(help_text="The complaint rate at which sending is at risk.")
    email_sending_paused = serializers.BooleanField(
        allow_null=True,
        help_text="Whether the project's email sending is paused. Null without project-wide workflow access.",
    )
    sending_allowance = MessagingSendingAllowanceSerializer(
        allow_null=True, help_text="The project's sending allowance. Null without project-wide workflow access."
    )


class MessagingOverviewHedgehogSerializer(serializers.Serializer):
    use_as_profile = serializers.BooleanField(
        allow_null=True, help_text="Whether the person shows their hedgehog as their profile picture."
    )
    color = serializers.CharField(allow_null=True, help_text="The hedgehog's color.")
    accessories = serializers.ListField(
        child=serializers.CharField(), allow_null=True, help_text="The accessories the hedgehog wears."
    )
    skin = serializers.CharField(allow_null=True, help_text="The hedgehog's skin.")


class MessagingOverviewCreatorSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="The person's user UUID.")
    first_name = serializers.CharField(allow_blank=True, help_text="The person's first name.")
    last_name = serializers.CharField(allow_blank=True, help_text="The person's last name.")
    email = serializers.EmailField(help_text="The person's email address.")
    hedgehog_config = MessagingOverviewHedgehogSerializer(
        allow_null=True, help_text="The person's hedgehog, for the profile picture. Null when they have none."
    )


class MessagingMessageSerializer(serializers.Serializer):
    workflow_id = serializers.UUIDField(help_text="ID of the workflow behind the message.")
    name = serializers.CharField(help_text="The message's name.")
    kind = serializers.ChoiceField(choices=MessagingOverviewKind.choices, help_text="What kind of message it is.")
    channels = serializers.ListField(
        child=serializers.ChoiceField(choices=MessageChannel.choices), help_text="Channels the message sends on."
    )
    status = serializers.ChoiceField(choices=HogFlowState.choices, help_text="The workflow's saved status.")
    broadcast_state = serializers.ChoiceField(
        choices=MessagingBroadcastState.choices,
        allow_null=True,
        help_text="The status the broadcasts page shows. Null when the message is not a broadcast.",
    )
    is_code_send = serializers.BooleanField(help_text="Whether code sends the email under a template key.")
    code_email_id = serializers.UUIDField(allow_null=True, help_text="ID of the code email. Null for other messages.")
    template_id = serializers.UUIDField(
        allow_null=True, help_text="ID of the transactional email's template. Null for other messages."
    )
    email_sending_paused = serializers.BooleanField(help_text="Whether PostHog paused this workflow's email.")
    paused = serializers.BooleanField(help_text="Whether the message is paused, by PostHog or by a person.")
    updated_at = serializers.DateTimeField(help_text="When the workflow last changed.")
    needs_attention = serializers.BooleanField(help_text="Whether the message has a problem to look at.")
    attention_reasons = serializers.ListField(
        child=serializers.ChoiceField(choices=MessagingAttentionReason.choices), help_text="The problems found."
    )
    counts = MessagingCountsSerializer(help_text="Counts in the range.")
    sent_delta_pct = serializers.FloatField(
        allow_null=True,
        help_text="Change in sends against the previous range, in percent. Null when that range has no sends or no data.",
    )
    created_by = MessagingOverviewCreatorSerializer(
        allow_null=True, help_text="Who created the workflow. Null when the person is gone or PostHog created it."
    )
    tags = serializers.ListField(child=serializers.CharField(), help_text="The workflow's tags, in alphabetical order.")
    sent_series = serializers.ListField(
        child=serializers.IntegerField(), allow_null=True, help_text="Sends per bucket of the series labels."
    )
    bounce_series = serializers.ListField(
        child=serializers.IntegerField(), allow_null=True, help_text="Email bounces per bucket."
    )
    open_series = serializers.ListField(
        child=serializers.IntegerField(), allow_null=True, help_text="Opens per bucket."
    )
    click_series = serializers.ListField(
        child=serializers.IntegerField(), allow_null=True, help_text="Email link clicks per bucket."
    )


class MessagingAttentionRowSerializer(serializers.Serializer):
    workflow_id = serializers.UUIDField(help_text="ID of the workflow behind the message.")
    name = serializers.CharField(help_text="The message's name.")
    kind = serializers.ChoiceField(choices=MessagingOverviewKind.choices, help_text="What kind of message it is.")
    channels = serializers.ListField(
        child=serializers.ChoiceField(choices=MessageChannel.choices), help_text="Channels the message sends on."
    )
    status = serializers.ChoiceField(choices=HogFlowState.choices, help_text="The workflow's saved status.")
    broadcast_state = serializers.ChoiceField(
        choices=MessagingBroadcastState.choices,
        allow_null=True,
        help_text="The status the broadcasts page shows. Null when the message is not a broadcast.",
    )
    is_code_send = serializers.BooleanField(help_text="Whether code sends the email under a template key.")
    code_email_id = serializers.UUIDField(allow_null=True, help_text="ID of the code email. Null for other messages.")
    template_id = serializers.UUIDField(
        allow_null=True, help_text="ID of the transactional email's template. Null for other messages."
    )
    attention_reasons = serializers.ListField(
        child=serializers.ChoiceField(choices=MessagingAttentionReason.choices), help_text="The problems found."
    )
    sent = serializers.SerializerMethodField(help_text=f"Emails and push notifications sent. {COUNT_HELP}")
    email_sent = serializers.SerializerMethodField(help_text=f"Emails sent. {COUNT_HELP}")

    @extend_schema_field(serializers.IntegerField())
    def get_sent(self, row: MessageRow) -> int:
        return row.counts.sent

    @extend_schema_field(serializers.IntegerField())
    def get_email_sent(self, row: MessageRow) -> int:
        return row.counts.email_sent


class MessagingFilterOptionSerializer(serializers.Serializer):
    workflow_id = serializers.UUIDField(help_text="ID of the workflow behind the message.")
    name = serializers.CharField(help_text="The message's name.")
    kind = serializers.ChoiceField(choices=MessagingOverviewKind.choices, help_text="What kind of message it is.")
    channels = serializers.ListField(
        child=serializers.ChoiceField(choices=MessageChannel.choices), help_text="Channels the message sends on."
    )


class MessagingHighlightSerializer(serializers.Serializer):
    workflow_id = serializers.UUIDField(help_text="ID of the workflow behind the message.")
    name = serializers.CharField(help_text="The message's name.")
    kind = serializers.ChoiceField(choices=MessagingOverviewKind.choices, help_text="What kind of message it is.")
    value = serializers.FloatField(help_text="The value the message stands out on: a count or a rate.")


class MessagingHighlightsSerializer(serializers.Serializer):
    top_volume = MessagingHighlightSerializer(allow_null=True, help_text="The message with the most sends.")
    top_click_rate = MessagingHighlightSerializer(
        allow_null=True,
        help_text="The message with the best click rate, from 20 tracked emails sent. Untracked sends do not count.",
    )
    top_conversions = MessagingHighlightSerializer(allow_null=True, help_text="The message with the most conversions.")
    watch_out = MessagingHighlightSerializer(
        allow_null=True, help_text="The message that needs attention with the worst bounce or failure rate."
    )


class MessagingOverviewSerializer(serializers.Serializer):
    date_from = serializers.DateTimeField(help_text="Start of the range, inclusive, in UTC.")
    date_to = serializers.DateTimeField(help_text="End of the range, exclusive, in UTC.")
    interval = serializers.ChoiceField(choices=MessagingOverviewInterval.choices, help_text="The series bucket size.")
    totals = MessagingCountsSerializer(help_text="Counts over every selected message.")
    previous_totals = MessagingCountsSerializer(
        allow_null=True, help_text="Counts over the range before. Null when metrics do not reach back that far."
    )
    sent_delta_pct = serializers.FloatField(
        allow_null=True, help_text="Change in sends against the range before, in percent."
    )
    series = MessagingSeriesSerializer(help_text="Counts per bucket over every selected message.")
    health = MessagingHealthSerializer(help_text="Email health over every selected message.")
    highlights = MessagingHighlightsSerializer(help_text="Messages that stand out in the range.")
    tab_counts = serializers.DictField(child=serializers.IntegerField(), help_text="Messages per tab.")
    count = serializers.IntegerField(help_text="Messages in the chosen tab that match the search.")
    messages = MessagingMessageSerializer(many=True, help_text="One page of the messages, most sends first.")
    attention = MessagingAttentionRowSerializer(
        many=True,
        help_text=(
            f"Up to {MAX_ATTENTION_ROWS} selected messages that need attention, most sends first. "
            "The tab, search and filter do not apply."
        ),
    )
    filter_options = MessagingFilterOptionSerializer(many=True, help_text="Every message you can view, for a picker.")
    available_tags = serializers.ListField(
        child=serializers.CharField(), help_text="Every tag on a message you can view, in alphabetical order."
    )
    available_owners = MessagingOverviewCreatorSerializer(
        many=True, help_text="Every person who created a message you can view, by name."
    )

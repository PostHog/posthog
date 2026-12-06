"""DRF serializers for today. Response shapes come from the facade contracts."""

import re
from typing import Any

from rest_framework import serializers
from rest_framework_dataclasses.serializers import DataclassSerializer

from products.highlights.backend.facade.contracts import (
    HighlightExperimentResult,
    HighlightMetric,
    HighlightMover,
    HighlightValueFormat,
)
from products.highlights.backend.facade.enums import (
    HighlightInterval,
    HighlightLabel,
    HighlightMetricReason,
    HighlightUnit,
)

from ..facade.contracts import (
    CodeFile,
    FigureMark,
    FigureQuote,
    HiddenPulseNumber,
    HiddenPulseNumbers,
    HighlightItem,
    HighlightPin,
    Highlights,
    ImpactNumber,
    ImpactWorking,
    KeyClause,
    PageLink,
    Place,
    PlaceItem,
    PlaceLinkTarget,
    Places,
    PreviewLine,
    PullRequestLink,
    PulsePin,
    PulsePins,
    PulseSlot,
    RecordingTarget,
    ReportKeyClauses,
    ReportPage,
    SeasonalAction,
    SeasonalChecklist,
    SeasonalChecklistItem,
    SeasonalChoice,
    SeasonalProgress,
    SignalPreview,
    SignalView,
    Wrapped,
)
from ..facade.enums import (
    CitedSource,
    FigureSourceKind,
    FigureText,
    HighlightPinStatus,
    HighlightPriority,
    HighlightsStatus,
    HogAccessory,
    ImpactNumberKey,
    KeyClauseRole,
    PlaceIcon,
    PlaceItemKind,
    PulseSlotStatus,
    RailDisplay,
    SeasonalActionKind,
    SeasonalItemIcon,
    WrappedStatus,
)


class ExcerptChoiceRequestSerializer(serializers.Serializer):
    finding = serializers.CharField(max_length=6000, help_text="The finding the code excerpts should show.")
    excerpts = serializers.ListField(
        child=serializers.CharField(max_length=2000),
        min_length=2,
        max_length=5,
        help_text="Candidate code excerpts, best scored first.",
    )


class ExcerptChoiceSerializer(serializers.Serializer):
    index = serializers.IntegerField(
        allow_null=True, help_text="The excerpt that shows what the finding describes, or null when unsure."
    )


class PullRequestLinkSerializer(DataclassSerializer):
    url = serializers.CharField(help_text="The pull request on GitHub.")
    number = serializers.IntegerField(help_text="The pull request number.")

    class Meta:
        dataclass = PullRequestLink


class CodeFileSerializer(DataclassSerializer):
    repo = serializers.CharField(help_text="The repository as owner/name.")
    path = serializers.CharField(help_text="The file path in the repository.")

    class Meta:
        dataclass = CodeFile


class PreviewLineSerializer(DataclassSerializer):
    text = serializers.CharField(help_text="One line of the preview block.")
    quiet = serializers.BooleanField(help_text="Whether the line is secondary, such as a stack frame.")

    class Meta:
        dataclass = PreviewLine


class PageLinkSerializer(DataclassSerializer):
    url = serializers.CharField(help_text="Where the link goes, outside PostHog.")
    text = serializers.CharField(help_text="The link text.")

    class Meta:
        dataclass = PageLink


class SignalPreviewSerializer(DataclassSerializer):
    hint = serializers.CharField(help_text="What expanding the signal shows, such as 'Show the stack trace'.")
    code = CodeFileSerializer(many=True, help_text="Repository files to quote, the finding's own file first.")
    block = PreviewLineSerializer(many=True, help_text="A preformatted block, such as a stack trace or a query.")
    text = serializers.CharField(help_text="The finding's text beyond its first sentence.")
    facts = serializers.ListField(child=serializers.CharField(), help_text="Short facts about the source.")
    link = PageLinkSerializer(allow_null=True, help_text="A link that replaces the signal's own destination.")
    link_label = serializers.CharField(
        allow_null=True, help_text="A label that replaces the label of the signal's own destination."
    )

    class Meta:
        dataclass = SignalPreview


class RecordingTargetSerializer(DataclassSerializer):
    session_id = serializers.CharField(help_text="The recording's session id.")
    start_at = serializers.DateTimeField(
        allow_null=True, help_text="Where the player starts, a few seconds before the finding."
    )
    offset = serializers.CharField(allow_null=True, help_text="The finding's time in the recording, as MM:SS.")
    seek_seconds = serializers.IntegerField(
        allow_null=True,
        help_text="Where the player starts, in seconds from the recording start. Null without an offset.",
    )

    class Meta:
        dataclass = RecordingTarget


class SignalViewSerializer(DataclassSerializer):
    signal_id = serializers.CharField(help_text="The signal's id.")
    source_product = serializers.CharField(help_text="The product that emitted the signal.")
    source_type = serializers.CharField(help_text="The kind of signal within its product.")
    source_id = serializers.CharField(help_text="The id of the source object, such as an issue or a ticket.")
    content = serializers.CharField(help_text="The signal's text as emitted.")
    timestamp = serializers.DateTimeField(help_text="When the signal happened.")
    extra = serializers.DictField(
        child=serializers.JSONField(),
        help_text="The emitter's extra fields as it sent them, used to link to the source object. Values are any JSON.",
    )
    headline = serializers.CharField(help_text="The signal as one short line.")
    lead = serializers.CharField(help_text="The signal's first sentence.")
    meta = serializers.CharField(help_text="Identifiers such as a pull request or ticket number, joined by dots.")
    cited = serializers.ChoiceField(
        choices=CitedSource.choices, allow_null=True, help_text="What a scout finding cites: code or a Slack thread."
    )
    recording = RecordingTargetSerializer(allow_null=True, help_text="The recording the signal plays, if any.")
    link = PageLinkSerializer(allow_null=True, help_text="Where a scout finding links outside PostHog, if anywhere.")
    preview = SignalPreviewSerializer(allow_null=True, help_text="What expanding the signal shows, if anything.")

    class Meta:
        dataclass = SignalView


class ImpactWorkingSerializer(DataclassSerializer):
    expression = serializers.CharField(help_text="How the number is worked out, such as '120 ms × 30,000 calls'.")
    result = serializers.CharField(help_text="What the working comes to, such as '1.00 hours a day'.")

    class Meta:
        dataclass = ImpactWorking


class ImpactNumberSerializer(DataclassSerializer):
    key = serializers.ChoiceField(
        choices=ImpactNumberKey.choices,
        help_text="Which number this is: distinct support tickets or database hours a day.",
    )
    value = serializers.CharField(help_text="The number as shown, such as '2' or '1 hour'.")
    sentence = serializers.CharField(help_text="The sentence that follows the number.")
    signal = SignalViewSerializer(allow_null=True, help_text="The signal the number comes from, if one does.")
    values = serializers.ListField(
        child=serializers.CharField(), help_text="The figures in the signal's headline to mark."
    )
    working = ImpactWorkingSerializer(allow_null=True, help_text="How the number is worked out, if it is.")

    class Meta:
        dataclass = ImpactNumber


class ReportPageSerializer(DataclassSerializer):
    lead = serializers.CharField(help_text="The summary's opening paragraph, as markdown.")
    proposal = serializers.CharField(
        help_text="The proposed fix cut to whole sentences, as markdown. Empty when the report proposes none."
    )
    impact_sentence = serializers.CharField(
        help_text="The impact section cut to whole sentences, as markdown, when it states a measurement. Empty otherwise."
    )
    named_pull_request = PullRequestLinkSerializer(
        allow_null=True,
        help_text="The pull request the proposal names, or else the summary, when it names exactly one.",
    )
    solution_names_pull_request = serializers.BooleanField(help_text="Whether the proposal names any pull request.")
    evidence = SignalViewSerializer(
        many=True, help_text="The signals to show as evidence, at most 3, newest first, one per source first."
    )
    source_count = serializers.IntegerField(
        help_text="How many distinct source objects the report's newest 100 signals come from. The impact numbers and last seen use the same signals."
    )
    impact_numbers = ImpactNumberSerializer(
        many=True, help_text="Numbers the signals size the problem with, such as distinct support tickets."
    )
    last_seen = serializers.DateTimeField(
        allow_null=True, help_text="When the newest session, ticket or alert behind the report happened."
    )

    class Meta:
        dataclass = ReportPage


class KeyClausesQuerySerializer(serializers.Serializer):
    include_impact = serializers.BooleanField(
        default=True,
        help_text="Whether to mark the impact sentence. Pass false when the page shows an impact number instead.",
    )


class KeyClauseSerializer(DataclassSerializer):
    start = serializers.IntegerField(help_text="Where the clause starts in its text, as the reader sees it.")
    end = serializers.IntegerField(help_text="Where the clause ends in its text.")
    role = serializers.ChoiceField(choices=KeyClauseRole.choices, help_text="What the clause tells the reader.")
    expansion = serializers.ListField(
        child=serializers.CharField(), help_text="Sentences from the report that explain the clause further."
    )

    class Meta:
        dataclass = KeyClause


class ReportKeyClausesSerializer(DataclassSerializer):
    lead = KeyClauseSerializer(many=True, help_text="The clauses that state the problem or its cause in the lead.")
    impact = KeyClauseSerializer(
        many=True, help_text="The clauses that state the problem or its cause in the impact sentence."
    )
    proposal = KeyClauseSerializer(many=True, help_text="The clause that states the fix in the proposal.")

    class Meta:
        dataclass = ReportKeyClauses


class FigureQuoteSerializer(DataclassSerializer):
    kind = serializers.ChoiceField(
        choices=FigureSourceKind.choices, help_text="Where the number comes from: a signal or the agent's research."
    )
    signal = SignalViewSerializer(
        allow_null=True, help_text="The signal that states the number. Null when the agent's research states it."
    )
    at = serializers.DateTimeField(help_text="When the source was written.")
    sentence = serializers.CharField(help_text="The source sentence that states the number.")
    start = serializers.IntegerField(help_text="Where the number starts in the sentence.")
    end = serializers.IntegerField(help_text="Where the number ends in the sentence.")

    class Meta:
        dataclass = FigureQuote


class FigureMarkSerializer(DataclassSerializer):
    text = serializers.ChoiceField(
        choices=FigureText.choices, help_text="The page text the number is in: the lead or the impact sentence."
    )
    start = serializers.IntegerField(help_text="Where the number starts in that text, as the reader sees it.")
    end = serializers.IntegerField(help_text="Where the number ends in that text.")
    figure = serializers.CharField(help_text="The number as the page shows it.")
    quote = FigureQuoteSerializer(help_text="The sentence that states the same result.")

    class Meta:
        dataclass = FigureMark


class FigureMarksSerializer(serializers.Serializer):
    marks = FigureMarkSerializer(many=True, help_text="The numbers to mark, at most 4, each with its source.")


class HighlightValueFormatSerializer(DataclassSerializer):
    format = serializers.CharField(
        allow_null=True, help_text="Number format of the insight, for example numeric, percentage or currency."
    )
    prefix = serializers.CharField(allow_null=True, help_text="Text the insight shows before each value.")
    postfix = serializers.CharField(allow_null=True, help_text="Text the insight shows after each value.")
    decimal_places = serializers.IntegerField(allow_null=True, help_text="Most decimal places the insight shows.")

    class Meta:
        dataclass = HighlightValueFormat


class HighlightMoverSerializer(DataclassSerializer):
    label = serializers.CharField(  # type: ignore[assignment]
        help_text="Name of one series of the insight, for example a breakdown value."
    )
    value = serializers.FloatField(help_text="Value of the series for the last complete period.")
    change_pct = serializers.FloatField(
        allow_null=True,
        help_text="Change of the series against the period before, in percent. Null when the period before is 0.",
    )

    class Meta:
        dataclass = HighlightMover


class HighlightExperimentResultSerializer(DataclassSerializer):
    metric_name = serializers.CharField(help_text="Name of the primary metric of the experiment.")
    variant = serializers.CharField(help_text="Key of the variant the number compares with the control.")
    control = serializers.CharField(help_text="Key of the control variant.")
    variants = serializers.IntegerField(help_text="How many variants the experiment tests against the control.")
    significant = serializers.BooleanField(help_text="Whether the difference of `variant` is significant.")
    favorable = serializers.BooleanField(
        help_text="Whether `variant` moves the metric toward its goal: up, or down for a metric that should decrease."
    )
    exposures = serializers.IntegerField(
        help_text="How many people the result counts across every variant, or groups for an experiment on groups."
    )

    class Meta:
        dataclass = HighlightExperimentResult


class PulsePinSerializer(DataclassSerializer):
    key = serializers.CharField(
        max_length=200,
        help_text="Key of the number to keep: a key metric setting such as signup_event, or insight:<short_id>.",
    )
    name = serializers.CharField(
        max_length=400, help_text="Name to show for the number until the highlights compute its value."
    )
    dashboard_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        default=None,
        help_text="For an insight pinned from a dashboard tile, the dashboard whose filters it keeps. Null otherwise.",
    )

    class Meta:
        dataclass = PulsePin


MAX_PINS_IN_REQUEST = 20
MAX_HIDDEN_IN_REQUEST = 50


class HiddenPulseNumberSerializer(DataclassSerializer):
    key = serializers.CharField(
        help_text="Key of the hidden number: a key metric setting such as signup_event, or insight:<short_id>."
    )
    name = serializers.CharField(help_text="Current name of the number.")

    class Meta:
        dataclass = HiddenPulseNumber


class HiddenPulseNumbersSerializer(DataclassSerializer):
    hidden = HiddenPulseNumberSerializer(
        many=True,
        help_text="Numbers the person hid from the key numbers, oldest first. Numbers the person can no longer see are left out.",
    )

    class Meta:
        dataclass = HiddenPulseNumbers


class SetHiddenPulseNumbersSerializer(serializers.Serializer):
    keys = serializers.ListField(
        child=serializers.CharField(max_length=200),
        max_length=MAX_HIDDEN_IN_REQUEST,
        help_text=f"Keys of every number to hide, oldest first. Replaces the hidden numbers. At most {MAX_HIDDEN_IN_REQUEST} keys.",
    )


class PulsePinsSerializer(DataclassSerializer):
    pins = PulsePinSerializer(
        many=True,
        help_text=f"Numbers the person keeps at the start of the key numbers, in order. Suggestions fill the free places. Only the first 4 distinct keys are kept. At most {MAX_PINS_IN_REQUEST} entries.",
    )
    hidden = HiddenPulseNumberSerializer(
        many=True,
        read_only=True,
        help_text="Numbers the person hid from the key numbers, oldest first. Suggestions skip them. Change them with the hidden numbers endpoint.",
    )

    class Meta:
        dataclass = PulsePins

    def to_internal_value(self, data: Any) -> PulsePins:
        if isinstance(data, dict) and isinstance(data.get("pins"), list) and len(data["pins"]) > MAX_PINS_IN_REQUEST:
            raise serializers.ValidationError({"pins": [f"Send at most {MAX_PINS_IN_REQUEST} pins."]})
        return super().to_internal_value(data)


class HighlightMetricSerializer(DataclassSerializer):
    key = serializers.CharField(
        help_text="Stable key of the metric: a key metric setting such as signup_event, insight:<short_id>, or experiment:<id>."
    )
    name = serializers.CharField(help_text="Name of the key metric or of the insight, for example Sign-ups.")
    value = serializers.FloatField(
        help_text="Value for the last complete period: the last 7 complete days, or the last complete week or month."
    )
    unit = serializers.ChoiceField(
        choices=HighlightUnit.choices,
        help_text="`events` for a count of events, `people` for unique people, `number` for an insight value.",
    )
    change_pct = serializers.FloatField(
        allow_null=True,
        help_text="Change against the period before, in percent. Null when the period before is 0.",
    )
    series = serializers.ListField(
        child=serializers.FloatField(),
        help_text="Values oldest first: daily for the last 28 complete days, or one value per week or month.",
    )
    interval = serializers.ChoiceField(
        choices=HighlightInterval.choices, help_text="What one value in `series` covers: a day, a week or a month."
    )
    url = serializers.CharField(
        allow_null=True,
        help_text="Path of the insight the metric comes from. For a key metric, a new trends insight of the same days.",
    )
    value_format = HighlightValueFormatSerializer(
        allow_null=True,
        help_text="How the insight formats its values. Null for a key metric and for an insight with plain numbers.",
    )
    period_starts = serializers.ListField(
        child=serializers.DateField(),
        help_text="The first day of the period each value in `series` covers, in the project's timezone. Same length and order as `series`.",
    )
    reason = serializers.ChoiceField(
        choices=HighlightMetricReason.choices,
        allow_null=True,
        help_text="Why the pulse suggests the metric: `routine` for an insight the person opens often, `dashboard` for a tile of a dashboard they open often, `key_metric` for a key metric of the project, shown only when the person has no numbers of their own, `popular` for an insight that many people in the project open, shown only when no other number would show, `watched` for an insight the person gets an alert or a subscription for, `built` for an insight the person created or edited recently, `experiment` for a running experiment the person created, `agent` for an insight the person's AI agents read on several days, `evaluation` for the pass rate of an evaluation the person created. Null for metrics computed before this field existed.",
    )
    dashboard_name = serializers.CharField(
        allow_null=True,
        help_text="Name of the dashboard the tile comes from when `reason` is `dashboard`, else null.",
    )
    dashboard_id = serializers.IntegerField(
        allow_null=True,
        help_text="Id of the dashboard the tile comes from, with its filters applied. Pass it when pinning the tile. Null otherwise.",
    )
    opened_days = serializers.IntegerField(
        allow_null=True,
        help_text="On how many of the last 14 days the person opened the insight, or the dashboard of the tile. Null for a key metric.",
    )
    last_opened = serializers.DateField(
        allow_null=True,
        help_text="The last day the person opened the insight, or the dashboard of the tile, in the project's timezone. Null for a key metric.",
    )
    previous_value = serializers.FloatField(
        allow_null=True,
        help_text="Value for the period before the last complete one, the base of `change_pct`. Null when unknown.",
    )
    movers = HighlightMoverSerializer(
        many=True,
        help_text="For an insight with several series, the series that changed most last period, biggest change first. Empty otherwise.",
    )
    experiment = HighlightExperimentResultSerializer(
        allow_null=True,
        help_text="The primary metric result of an experiment. Then `value` is the change of `variant` against the control, in percent, and `series` is empty. Null for other metrics.",
    )

    class Meta:
        dataclass = HighlightMetric


class HighlightItemSerializer(DataclassSerializer):
    key = serializers.CharField(help_text="Stable key of the item for this person and day.")
    label = serializers.ChoiceField(  # type: ignore[assignment]
        choices=HighlightLabel.choices,
        help_text="`risk` when something got worse or broke, `opportunity` when the person can act to gain.",
    )
    priority = serializers.ChoiceField(
        choices=HighlightPriority.choices,
        help_text="Priority on the same scale as report priorities. `P1` for a risk with a score of 0.75 or more, `P2` for another risk, `P3` for an opportunity with a score of 0.4 or more, `P4` for another opportunity.",
    )
    title = serializers.CharField(help_text="One sentence that says what happened, with numbers.")
    detail = serializers.CharField(help_text="One or two short sentences with the comparison and the next action.")
    url = serializers.CharField(allow_null=True, help_text="Path in the app to open, relative to the project.")
    series = serializers.ListField(
        child=serializers.FloatField(),
        allow_null=True,
        help_text="Values behind the item for a small trend line, oldest first. Null when the item has no trend.",
    )
    score = serializers.FloatField(help_text="Importance weighted by relevance, from 0 to 1.")

    class Meta:
        dataclass = HighlightItem
        extra_kwargs = {
            "source": {"help_text": "Name of the highlight source that found the item, for example alerts."},
            "product": {
                "help_text": "Product that declares the source, for example feature_flags. Null for items stored before this field existed and for sources that no product declares any more."
            },
        }


class HighlightPinSerializer(DataclassSerializer):
    key = serializers.CharField(help_text="Key of a number the person keeps on their home.")
    status = serializers.ChoiceField(
        choices=HighlightPinStatus.choices,
        help_text="`ready` when the number is in `pulse`. `unavailable` when it has no number to show, for example a deleted insight, one that is not a trend, or a query that failed or did not finish in time. A pin missing from this list was added after these highlights were computed.",
    )

    class Meta:
        dataclass = HighlightPin


class PulseSlotSerializer(DataclassSerializer):
    reason = serializers.ChoiceField(
        choices=HighlightMetricReason.choices,
        allow_null=True,
        required=False,
        help_text="Why this number is selected, when known before its value arrives.",
    )
    key = serializers.CharField(help_text="Stable key of the selected number.")
    name = serializers.CharField(help_text="Title available before the number is computed.")
    status = serializers.ChoiceField(choices=PulseSlotStatus.choices, help_text="Loading state of this number.")
    url = serializers.CharField(allow_null=True, help_text="Path to the source, relative to the project.")
    interval = serializers.ChoiceField(
        choices=HighlightInterval.choices, allow_null=True, help_text="Measurement interval, when known."
    )

    class Meta:
        dataclass = PulseSlot


class HighlightsQuerySerializer(serializers.Serializer):
    refresh = serializers.BooleanField(
        default=False,
        help_text="Retry failed sources. An active computation is reused.",
    )


class HighlightsSerializer(DataclassSerializer):
    status = serializers.ChoiceField(
        choices=HighlightsStatus.choices,
        help_text="`ready` when the content is fresh. `computing` while new highlights are being computed: the content includes available results and, when enabled, pending number details. Otherwise it is the last ready highlights of the day, or empty. Poll again every 2 seconds until the status changes. `failed` when the last computation failed: the content is the last ready highlights of the day, or empty.",
    )
    generated_at = serializers.DateTimeField(
        allow_null=True, help_text="When the content was computed. Null when no highlights were computed yet today."
    )
    day = serializers.DateField(help_text="The day the highlights are for, in the project's timezone.")
    refresh_at = serializers.DateTimeField(
        help_text="Midnight at the end of `day` in the project's timezone, when the next day's highlights start. Load them again then."
    )
    pulse = HighlightMetricSerializer(many=True, help_text="Key metrics of the project from its settings.")
    pulse_slots = PulseSlotSerializer(
        many=True,
        allow_null=True,
        required=False,
        help_text="Selected numbers in stable display order, including unfinished numbers. Ready values are in pulse. Null only in results stored before every computation listed its numbers.",
    )
    items = HighlightItemSerializer(
        many=True,
        help_text="Up to 6 items, the highest scores across sources, in display order: by `priority`, then by `score`, highest first.",
    )
    pins = HighlightPinSerializer(
        many=True,
        help_text="The numbers the person keeps, in their order, with the state of each one. Pinned numbers lead `pulse`.",
    )

    class Meta:
        dataclass = Highlights


class SeasonalActionSerializer(DataclassSerializer):
    kind = serializers.ChoiceField(
        choices=SeasonalActionKind.choices,
        help_text="What the item's button does. ask_ai starts PostHog AI with the prompt. open_page opens a page in PostHog. open_url opens a PostHog guide in a new tab.",
    )
    prompt = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="For ask_ai, the prompt PostHog AI starts with. Null for other actions.",
    )
    path = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="For open_page, the path inside the project to open, such as /error_tracking. Null for other actions.",
    )
    button_text = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="For open_page and open_url, the button text. Null for other actions.",
    )
    url = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="For open_url, the posthog.com page to open in a new tab. Null for other actions.",
    )

    class Meta:
        dataclass = SeasonalAction


class SeasonalChoiceSerializer(DataclassSerializer):
    key = serializers.CharField(help_text="Stable key of the choice within its item, such as insight:abc123.")
    title = serializers.CharField(help_text="Name of the thing to act on, such as an insight or a flag.")
    detail = serializers.CharField(help_text="Short note on why it is listed or its state, such as Pinned.")
    path = serializers.CharField(help_text="The path inside the project to open for this choice.")
    button_text = serializers.CharField(help_text="The button text, or the state to show when the choice is done.")
    done = serializers.BooleanField(help_text="Whether this choice is already done, such as an insight with an alert.")

    class Meta:
        dataclass = SeasonalChoice


class SeasonalChecklistItemSerializer(DataclassSerializer):
    key = serializers.CharField(help_text="Stable key of the item within its campaign. Progress is stored by this key.")
    title = serializers.CharField(help_text="Short title of the item.")
    description = serializers.CharField(help_text="One or two sentences on why the item matters.")
    icon = serializers.ChoiceField(
        choices=SeasonalItemIcon.choices, allow_null=True, help_text="Icon to show next to the item, or null for none."
    )
    action = SeasonalActionSerializer(help_text="What the item's button does.")
    done = serializers.BooleanField(
        allow_null=True,
        help_text="Whether PostHog can see the item is already done for this person. Null when it cannot tell, so the person ticks it.",
    )
    choices = SeasonalChoiceSerializer(
        many=True,
        help_text="Up to three specific things the item applies to, such as the person's key insights, each with its own page. Empty when the item has one action.",
    )
    choices_title = serializers.CharField(
        allow_null=True,
        help_text="Label for the collapsed list of choices, such as Your key insights. Null when the item has no choices.",
    )

    class Meta:
        dataclass = SeasonalChecklistItem


class SeasonalChecklistSerializer(DataclassSerializer):
    campaign = serializers.CharField(help_text="Key of the campaign. A new key starts everyone's progress again.")
    title = serializers.CharField(help_text="Title of the checklist.")
    description = serializers.CharField(help_text="Text under the title.")
    reason = serializers.CharField(allow_null=True, help_text="Why the person sees these items, or null.")
    badge = serializers.CharField(allow_null=True, help_text="Short badge next to the title, or null.")
    bubble = serializers.CharField(help_text="Text in the speech bubble above the hedgehog.")
    done_title = serializers.CharField(help_text="Title once every item is done.")
    done_description = serializers.CharField(help_text="Text under the title once every item is done.")
    accessories = serializers.ListField(
        child=serializers.ChoiceField(choices=HogAccessory.choices),
        help_text="Accessories the hedgehog wears, drawn in order.",
    )
    snow = serializers.BooleanField(help_text="Whether snow falls when the checklist opens and when it is finished.")
    lights = serializers.BooleanField(help_text="Whether a string of lights runs along the top of the checklist.")
    items = SeasonalChecklistItemSerializer(
        many=True, help_text="Items in order. Items with a broken action are left out."
    )
    completed_keys = serializers.ListField(
        child=serializers.CharField(),
        help_text="Keys of the items the person ticked in this campaign, saved for them in this project.",
    )
    dismissed = serializers.BooleanField(help_text="Whether the person chose not to see this checklist again.")

    class Meta:
        dataclass = SeasonalChecklist


MAX_SEASONAL_KEYS_IN_REQUEST = 20


class SeasonalProgressSerializer(DataclassSerializer):
    campaign = serializers.CharField(
        max_length=100, help_text="Key of the active campaign. A request for another campaign returns 404."
    )
    completed_keys = serializers.ListField(
        child=serializers.CharField(max_length=100),
        max_length=MAX_SEASONAL_KEYS_IN_REQUEST,
        help_text=f"Keys of every item the person ticked. Replaces the saved ticks; keys of items the campaign does not have are dropped. At most {MAX_SEASONAL_KEYS_IN_REQUEST} keys.",
    )
    dismissed = serializers.BooleanField(help_text="Whether the person chose not to see the checklist again.")

    class Meta:
        dataclass = SeasonalProgress


_LINE_TEXT_HELP = "What Max says, as at most 2 rows separated by a newline, each at most 42 characters."


class WrappedLineSerializer(serializers.Serializer):
    text = serializers.CharField(help_text=_LINE_TEXT_HELP)
    durationMs = serializers.IntegerField(
        help_text="How long the line stays on screen, in milliseconds. With a recording, its length plus a short pause."
    )
    audio = serializers.CharField(
        required=False,
        help_text="Key of the line's recording. Pass it as `line` to the audio endpoint. Absent when the line has no recording.",
    )


class WrappedCardSerializer(serializers.Serializer):
    title = serializers.CharField(help_text="Small text above the value.")
    value = serializers.CharField(help_text="The large text of the card.")
    caption = serializers.CharField(help_text="Small text below the value.")


class WrappedOutroSerializer(WrappedLineSerializer):
    leadIn = WrappedLineSerializer(help_text="The line Max says on the way to the closing card.")
    card = WrappedCardSerializer(help_text="The closing card.")


class WrappedHeadlineSerializer(serializers.Serializer):
    label = serializers.CharField(  # type: ignore[assignment]
        help_text="Name of the product or topic the scene is about."
    )
    value = serializers.FloatField(help_text="The scene's main number. A percentage when `format` is `percent`.")
    format = serializers.ChoiceField(
        choices=["compact", "grouped", "percent"],
        help_text="How to show `value`: `compact` as 1.2M, `grouped` as 1,234,567, `percent` as 62%.",
    )
    caption = serializers.CharField(help_text="What the number counts, to show after it.")


class WrappedChartPointSerializer(serializers.Serializer):
    label = serializers.CharField(  # type: ignore[assignment]
        help_text="The month as `Jan`, or the first day of the week as `Jan 1`."
    )
    value = serializers.IntegerField(help_text="The count in that month or week.")


class WrappedChartHighlightSerializer(serializers.Serializer):
    index = serializers.IntegerField(help_text="Index in `points` of the point to mark.")
    label = serializers.CharField(  # type: ignore[assignment]
        help_text="Text to show at the marked point."
    )


class WrappedChartShareSerializer(serializers.Serializer):
    label = serializers.CharField(  # type: ignore[assignment]
        help_text="Name of the group."
    )
    share = serializers.FloatField(help_text="The group's share of the whole, in percent.")


class WrappedChartSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=["series", "shares", "ambient"],
        help_text="`series` has `points`, `unit` and sometimes `highlight`. `shares` has `items`. `ambient` has `intensity` and no data to draw.",
    )
    unit = serializers.CharField(required=False, help_text="What each point of a series counts.")
    points = WrappedChartPointSerializer(many=True, required=False, help_text="The points of a series, oldest first.")
    highlight = WrappedChartHighlightSerializer(required=False, help_text="The point of a series to mark.")
    items = WrappedChartShareSerializer(
        many=True, required=False, help_text="The groups of a shares chart, largest first."
    )
    intensity = serializers.FloatField(
        required=False, help_text="How strong an ambient scene's effect is, from 0 to 1."
    )


class WrappedSceneSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=["ridge", "river", "flags", "dunes", "storm", "tide", "fireflies", "aurora", "constellation"],
        help_text="The landscape the scene plays in.",
    )
    product = serializers.CharField(help_text="Key of what the scene's numbers are about, such as `web_analytics`.")
    headline = WrappedHeadlineSerializer(help_text="The scene's main number.")
    leadIn = WrappedLineSerializer(help_text="The line Max says on the way into the scene.")
    narration = WrappedLineSerializer(many=True, help_text="The 2 lines Max says in the scene, in order.")
    chart = WrappedChartSerializer(help_text="The data the landscape draws.")


class WrappedScriptSerializer(serializers.Serializer):
    version = serializers.IntegerField(help_text="Version of the script's shape.")
    year = serializers.IntegerField(help_text="The year the script covers.")
    intro = WrappedLineSerializer(help_text="The line Max opens with.")
    outro = WrappedOutroSerializer(help_text="The line Max closes with, its lead-in and the closing card.")
    scenes = WrappedSceneSerializer(
        many=True,
        help_text="One scene for each product the project used with data in the year, in play order. Empty when the project had none.",
    )


class WrappedSerializer(DataclassSerializer):
    status = serializers.ChoiceField(
        choices=WrappedStatus.choices,
        help_text="`not_started` when nobody asked for the project's Wrapped yet. `computing` while it is made: poll again every 3 seconds. `ready` when `script` can play. `failed` when the last attempt failed or stopped: start it again.",
    )
    year = serializers.IntegerField(help_text="The year the Wrapped covers.")
    script = WrappedScriptSerializer(
        allow_null=True, help_text="What the player shows and says. Null unless the status is `ready`."
    )

    class Meta:
        dataclass = Wrapped


class WrappedAudioQuerySerializer(serializers.Serializer):
    line = serializers.RegexField(
        r"^[a-z0-9-]{1,32}$",
        help_text="Key of the narration line, from the `audio` field of a line in the script.",
    )


_PLACE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_RESERVED_PLACE_IDS = {"display", "reset", "create", "icons"}


def _route_id(value: str, *, place: bool) -> str:
    if not _PLACE_ID.fullmatch(value) or (place and value in _RESERVED_PLACE_IDS):
        raise serializers.ValidationError(
            "Use 1 to 64 letters, digits, - or _" + (", and not display, reset, create or icons." if place else ".")
        )
    return value


def _known_icon(value: str | None) -> str | None:
    if not value:
        return value
    if value not in PlaceIcon.values:
        raise serializers.ValidationError("Unknown icon. Pick one of the keys from the places icons list.")
    return value


PLACE_HREF_HELP = "Path of the page inside PostHog, starting with /, such as /insights or /dashboard/12. Leave out the /project/<id> prefix. Links to other sites are rejected."
PLACE_ICON_HELP = "Icon key. Leave out to show the icon of the product the link points to."


class PlaceItemSerializer(DataclassSerializer):
    id = serializers.CharField(help_text="Id of the item, unique inside its place.")
    kind = serializers.ChoiceField(
        choices=PlaceItemKind.choices,
        help_text="link: a row that opens a page. section: a heading that groups the links after it, up to the next section.",
    )
    label = serializers.CharField(max_length=200, help_text="Name of the page or the section.")  # type: ignore[assignment]
    href = serializers.CharField(required=False, allow_null=True, max_length=2000, help_text=PLACE_HREF_HELP)
    type = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=100,
        help_text="Record type when the link opens one record, such as insight, dashboard or feature_flag. Empty for a product page.",
    )
    icon_type = serializers.CharField(
        required=False, allow_null=True, max_length=100, help_text="Product icon the link shows. Set by the app."
    )
    icon_color = serializers.ListField(
        child=serializers.CharField(max_length=200),
        required=False,
        allow_null=True,
        max_length=2,
        help_text="Colors of the product icon. Set by the app.",
    )
    name = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=200,
        help_text="Name the person gave the link in this place. Shown in place of label when set.",
    )
    icon = serializers.CharField(required=False, allow_null=True, max_length=40, help_text=PLACE_ICON_HELP)

    class Meta:
        dataclass = PlaceItem

    def validate_id(self, value: str) -> str:
        return _route_id(value, place=False)

    def validate_icon(self, value: str | None) -> str | None:
        return _known_icon(value)


class PlaceLinkTargetSerializer(DataclassSerializer):
    href = serializers.CharField(max_length=2000, help_text=PLACE_HREF_HELP)
    label = serializers.CharField(max_length=200, help_text="Name of the page.")  # type: ignore[assignment]
    type = serializers.CharField(required=False, allow_null=True, max_length=100, help_text="Record type, if any.")
    icon_type = serializers.CharField(
        required=False, allow_null=True, max_length=100, help_text="Product icon the tile shows. Set by the app."
    )
    icon_color = serializers.ListField(
        child=serializers.CharField(max_length=200),
        required=False,
        allow_null=True,
        max_length=2,
        help_text="Colors of the product icon. Set by the app.",
    )

    class Meta:
        dataclass = PlaceLinkTarget


class PlaceSerializer(DataclassSerializer):
    id = serializers.CharField(help_text="Id of the place.")
    name = serializers.CharField(max_length=200, help_text="Name under the place's tile on the rail.")
    icon = serializers.CharField(
        max_length=40, allow_blank=True, help_text="Icon key of the tile. Empty on a link tile shows the page's icon."
    )

    def validate_icon(self, value: str) -> str:
        return _known_icon(value) or ""

    def validate_id(self, value: str) -> str:
        return _route_id(value, place=True)

    items = PlaceItemSerializer(
        many=True, help_text="Links and section headings in the place's sidebar, in order. Empty for a link tile."
    )
    show_pinned = serializers.BooleanField(help_text="Whether the sidebar shows the person's pinned pages.")
    show_recents = serializers.BooleanField(help_text="Whether the sidebar shows the pages the person opened recently.")
    all_products = serializers.BooleanField(
        help_text="Whether Pinned and Recents list pages from every product, not only the products in this place."
    )
    builtin = serializers.CharField(
        required=False, allow_null=True, help_text="Key of the default place this one started from, if any."
    )
    home_href = serializers.CharField(
        required=False, allow_null=True, help_text="Page the place opens when it is a default place."
    )
    link = PlaceLinkTargetSerializer(
        required=False,
        allow_null=True,
        help_text="Set for a link tile: the tile opens this page with no sidebar.",
    )

    class Meta:
        dataclass = Place


class PlacesSerializer(DataclassSerializer):
    places = PlaceSerializer(
        many=True,
        allow_null=True,
        help_text="The person's rail, top to bottom. Null until the person opens the new navigation once, which saves the default places.",
    )
    rail_display = serializers.ChoiceField(
        choices=RailDisplay.choices, help_text="Whether the rail shows icons with labels or icons only."
    )
    version = serializers.IntegerField(help_text="Version of the stored places. Every change adds 1.")

    class Meta:
        dataclass = Places


class ReplacePlacesSerializer(serializers.Serializer):
    places = PlaceSerializer(
        many=True, allow_null=True, help_text="The whole rail, top to bottom. Null resets to defaults."
    )
    rail_display = serializers.ChoiceField(
        choices=RailDisplay.choices, help_text="Whether the rail shows icons with labels or icons only."
    )
    base_version = serializers.IntegerField(
        min_value=0,
        help_text="The version the change starts from. The call fails with 409 and the current places when another change came first.",
    )


class PlaceItemDraftSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=PlaceItemKind.choices,
        help_text="link: a row that opens a page. section: a heading that groups the links after it.",
    )
    label = serializers.CharField(max_length=120, help_text="Name of the page or the section.")  # type: ignore[assignment]
    href = serializers.CharField(
        required=False, allow_null=True, max_length=2000, help_text=f"Required for a link. {PLACE_HREF_HELP}"
    )
    type = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=100,
        help_text="Record type when the link opens one record, such as insight, dashboard, feature_flag or cohort. Leave out for a product page.",
    )
    icon = serializers.ChoiceField(
        choices=PlaceIcon.choices, required=False, allow_null=True, help_text=PLACE_ICON_HELP
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["kind"] == PlaceItemKind.LINK and not attrs.get("href"):
            raise serializers.ValidationError({"href": "A link needs an href."})
        return attrs


class CreatePlaceSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120, help_text="Name under the tile on the rail.")
    icon = serializers.ChoiceField(
        choices=PlaceIcon.choices,
        required=False,
        allow_null=True,
        help_text="Icon of the tile. Defaults to star, or to the page's icon for a link tile.",
    )
    items = PlaceItemDraftSerializer(  # type: ignore[call-arg]
        many=True,
        required=False,
        max_length=150,
        help_text="Links and section headings to fill the place with, in order. A section groups the links after it.",
    )
    link = PlaceLinkTargetSerializer(
        required=False,
        allow_null=True,
        help_text="Makes a link tile instead of a place: the tile opens this page with no sidebar, and items are ignored.",
    )
    position = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text="Index on the rail, 0 for the top. Leave out to add it last.",
    )
    show_pinned = serializers.BooleanField(default=True, help_text="Whether the sidebar shows pinned pages.")
    show_recents = serializers.BooleanField(default=True, help_text="Whether the sidebar shows recent pages.")
    all_products = serializers.BooleanField(
        default=False, help_text="Whether Pinned and Recents list pages from every product."
    )


class UpdatePlaceSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, max_length=120, help_text="New name under the tile.")
    icon = serializers.ChoiceField(choices=PlaceIcon.choices, required=False, help_text="New icon of the tile.")
    show_pinned = serializers.BooleanField(required=False, help_text="Whether the sidebar shows pinned pages.")
    show_recents = serializers.BooleanField(required=False, help_text="Whether the sidebar shows recent pages.")
    all_products = serializers.BooleanField(
        required=False, help_text="Whether Pinned and Recents list pages from every product."
    )
    position = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, help_text="New index on the rail, 0 for the top."
    )


class AddPlaceItemsSerializer(serializers.Serializer):
    items = PlaceItemDraftSerializer(  # type: ignore[call-arg]
        many=True,
        min_length=1,
        max_length=150,
        help_text="Links and section headings to add, in order. A section groups the links after it.",
    )
    position = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text="Index in the place's item list where the new items go. Leave out to add them last.",
    )


class UpdatePlaceItemSerializer(serializers.Serializer):
    label = serializers.CharField(  # type: ignore[assignment]
        required=False,
        max_length=120,
        help_text="New name. For a link, the name shown in this place; for a section, its heading.",
    )
    icon = serializers.ChoiceField(
        choices=PlaceIcon.choices,
        required=False,
        allow_null=True,
        help_text="New icon of a link. Null shows the page's own icon.",
    )


class MovePlaceItemSerializer(serializers.Serializer):
    to_place_id = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Id of the place to move the item to. Leave out to reorder it inside its place.",
    )
    position = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text="Index in the target place's item list. Leave out to put it last.",
    )
    copy = serializers.BooleanField(default=False, help_text="Keep the item in its place and add a copy to the target.")


class PlaceIconOptionSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="Icon key to pass to the icon tool.")
    label = serializers.CharField(help_text="What the icon shows, for example Rocket.")  # type: ignore[assignment]


class PlaceIconsSerializer(serializers.Serializer):
    icons = PlaceIconOptionSerializer(many=True, help_text="Every icon a place or a link can show.")


class SetPlaceIconSerializer(serializers.Serializer):
    item_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=64,
        help_text="Id of a link inside the place. Leave out to change the icon of the place's tile on the rail.",
    )
    icon = serializers.ChoiceField(
        choices=PlaceIcon.choices,
        required=False,
        allow_null=True,
        help_text="Icon key from the icon list. Leave out to reset: a link or link tile shows its page's own icon, and a place shows the star.",
    )


class RailDisplaySerializer(serializers.Serializer):
    rail_display = serializers.ChoiceField(
        choices=RailDisplay.choices,
        help_text="icons-labels shows names under the icons. icons shows icons only, in a narrower rail.",
    )

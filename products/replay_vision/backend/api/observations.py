import json
import math
import uuid
import datetime
from dataclasses import dataclass
from typing import Any, cast, get_args
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Case, Exists, IntegerField, OuterRef, Q, QuerySet, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast
from django.http.response import HttpResponseBase
from django.utils.timezone import now

import requests
import structlog
import django_filters
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_field,
    extend_schema_view,
)
from pydantic import ValidationError as PydanticValidationError
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, Throttled, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.streaming import sse_streaming_response
from posthog.event_usage import report_user_action
from posthog.models.team import Team
from posthog.models.user import User
from posthog.permissions import is_scout_sandbox_request
from posthog.rate_limit import ReplayVisionSearchBurstRateThrottle, ReplayVisionSearchSustainedRateThrottle
from posthog.renderers import ServerSentEventRenderer
from posthog.session_recordings.models.session_recording import SessionRecording

from products.exports.backend.facade.api import get_export_asset_content_response
from products.exports.backend.models.exported_asset import ExportedAsset
from products.replay_vision.backend.api.cloud_only import ReplayVisionCloudOnly
from products.replay_vision.backend.api.errors import ReplayVisionErrorSerializer
from products.replay_vision.backend.api.filters import (
    MultiChoiceFilter,
    OrderByFilter,
    ordering_enum,
    split_csv,
    validate_csv_choices,
    validate_date_bound,
)
from products.replay_vision.backend.api.observation_progress import stream_observation_progress
from products.replay_vision.backend.api.observation_stats import compute_observation_stats
from products.replay_vision.backend.consent import AI_CONSENT_REQUIRED_CODE, is_ai_data_processing_approved
from products.replay_vision.backend.error_kinds import ERROR_REASON_HELP_TEXT
from products.replay_vision.backend.experiment_variants import UNATTRIBUTED_VARIANT
from products.replay_vision.backend.models.replay_observation import (
    IN_FLIGHT_STATUSES,
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
    annotate_output_number,
    hydrate_for_serialization,
    jsonb_typeof,
)
from products.replay_vision.backend.models.replay_observation_feed_dismissal import (
    FeedDismissalReason,
    ReplayObservationFeedDismissal,
)
from products.replay_vision.backend.models.replay_observation_label import ReplayObservationLabel
from products.replay_vision.backend.models.replay_observation_media import ReplayObservationMedia
from products.replay_vision.backend.models.replay_observation_view import ReplayObservationView
from products.replay_vision.backend.models.replay_scanner import (
    PromptValence,
    ReplayScanner,
    ScannerOrigin,
    ScannerType,
)
from products.replay_vision.backend.observation_formatting import summarize_observation
from products.replay_vision.backend.observation_ranks import CATEGORY_CODES
from products.replay_vision.backend.prompt_questions import question_for_snapshot, valence_for_snapshot
from products.replay_vision.backend.scanner_access import (
    accessible_observations,
    can_read_targeted_experiment,
    readable_observation_scanner_ids,
    readable_scanner_ids_in_scope,
    scanner_for_reading_observations,
)
from products.replay_vision.backend.scanning import RetryOutcome, retry_observation
from products.replay_vision.backend.scout_writes import refuse_scout_scanner_scan
from products.replay_vision.backend.search import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    ObservationSearchFilters,
    ObservationSearchResult,
    is_transient_embedding_error,
    parse_date_bound,
    query_vector_for,
    search_observations,
    warm_query_vectors,
)
from products.replay_vision.backend.semantic_clusters import ClusterKind, cluster_members
from products.replay_vision.backend.temporal.constants import VISION_SIGNALS_SOURCE_PRODUCT, VISION_SIGNALS_SOURCE_TYPE
from products.replay_vision.backend.temporal.scanners.monitor import MonitorVerdict
from products.replay_vision.backend.temporal.types import ScannerResult, ScannerSnapshot
from products.replay_vision.backend.watch_rank import ISSUE_CATEGORIES, current_ranks
from products.replay_vision.backend.watch_themes import MAX_SUGGESTED_QUERIES, theme_suggestions
from products.signals.backend.facade.api import get_reports_for_signal_source_slice
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.profiles import get_task_profile

from ee.hogai.utils.untrusted import as_untrusted_data

logger = structlog.get_logger(__name__)


class EmbeddingUnavailableError(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "Search is unavailable right now because the embedding service didn't respond. Try again in a moment."
    )
    default_code = "embedding_unavailable"


class ScannerSnapshotSerializer(serializers.Serializer):
    """Mirrors `temporal.types.ScannerSnapshot` for OpenAPI generation."""

    name = serializers.CharField(
        help_text="Scanner name at run time.",
    )
    scanner_type = serializers.ChoiceField(
        choices=ScannerType.choices,
        help_text="Scanner type (monitor, classifier, scorer, summarizer, experiment) at run time.",
    )
    scanner_version = serializers.IntegerField(
        help_text="The `ReplayScanner.scanner_version` value at the moment the workflow ran.",
    )
    model = serializers.CharField(
        help_text="Concrete model that ran the observation; historical rows may carry since-retired model ids.",
    )
    provider = serializers.CharField(
        help_text="Concrete provider that ran the observation; historical rows may carry since-retired providers.",
    )
    emits_signals = serializers.BooleanField(
        help_text="Whether the observation was run with Signal emission enabled.",
    )
    scanner_config = serializers.JSONField(
        help_text="Scanner-type-specific configuration at run time (prompt, tags, scale, etc.).",
    )
    variant_sampling_rates = serializers.DictField(
        child=serializers.FloatField(),
        required=False,
        allow_null=True,
        help_text=(
            "Experiment scanners with balanced sampling: the 0..1 rate each watched variant was sampled at "
            "by the tick that dispatched this scan. Null otherwise, so even per-variant counts can be read "
            "against the rates that produced them."
        ),
    )


class ScannerResultSerializer(serializers.Serializer):
    """Mirrors `temporal.types.ScannerResult` for OpenAPI generation."""

    model_output = serializers.JSONField(
        help_text="Validated scanner output. Shape depends on `scanner_snapshot.scanner_type`; always carries `confidence` and `scanner_type`.",
    )
    signals_count = serializers.IntegerField(
        min_value=0,
        help_text="Number of PostHog Signals emitted from this observation.",
    )
    experiment_variant = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Experiment scanners only: the variant the exposure data attributes this session's person to. "
            "Null on the other types and on rows scanned before variant attribution shipped."
        ),
    )
    session_duration_s = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Experiment scanners only: the scanned session's duration in seconds.",
    )


class ReplayObservationLabelSerializer(serializers.Serializer):
    """The team's shared judgement on whether the scanner scored this session correctly."""

    is_correct = serializers.BooleanField(
        help_text="True if the scanner scored this session correctly, false if not.",
    )
    feedback = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=5000,
        help_text=(
            "Optional written context on the rating, for thumbs-up and thumbs-down alike: what the scanner got "
            "right or wrong, or what it should have concluded."
        ),
    )


class ObservationFeedDismissalSerializer(serializers.Serializer):
    """Why the calling user marked an observation not useful in the Highlights feed."""

    reason = serializers.ChoiceField(
        choices=FeedDismissalReason.choices,
        required=False,
        allow_null=True,
        default=None,
        help_text="Optional reason the observation was not useful. Omit or send null when the user gave none.",
    )


class ReplayObservationMediaSerializer(serializers.Serializer):
    """One frame illustrating an observation."""

    id = serializers.UUIDField(read_only=True, help_text="Id of this media entry.")
    kind = serializers.ChoiceField(
        choices=ReplayObservationMedia.Kind.choices,
        read_only=True,
        help_text=(
            "`thumbnail` for the single frame that illustrates the observation, `chapter` for the frame of one "
            "summary chapter."
        ),
    )
    position = serializers.IntegerField(
        read_only=True,
        help_text="Order among media of the same kind. For a `chapter` frame, the index into `model_output.chapters`.",
    )
    asset_id = serializers.IntegerField(
        read_only=True,
        help_text="Export asset holding the bytes; fetch it from the export content endpoint.",
    )
    video_start_ms = serializers.IntegerField(
        read_only=True,
        help_text="Where this media starts in the analysis video, in milliseconds.",
    )


_THUMBNAIL_REDIRECT_MAX_AGE_S = 600


def _is_servable(asset: ExportedAsset | None) -> bool:
    # The prefetch joins the asset row directly, so the manager's TTL filter does not apply
    # and an expired frame would serve until the sweep deletes it.
    return (
        asset is not None
        and bool(asset.content_location)
        and not (asset.expires_after is not None and asset.expires_after <= now())
    )


class ObservationThumbnailQuerySerializer(serializers.Serializer):
    chapter = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "Index into the summary's `model_output.chapters`. Serves that chapter's frame instead of the "
            "observation's thumbnail."
        ),
    )
    size = serializers.ChoiceField(
        choices=ReplayObservationMedia.Size.choices,
        required=False,
        default=ReplayObservationMedia.Size.LARGE,
        help_text=(
            "`large` is up to 1280px wide, for detail views. `small` is up to 480px wide, for lists and grids. "
            "A frame rendered before small copies existed serves the large image for both."
        ),
    )


class ReplayObservationSerializer(serializers.ModelSerializer):
    scanner_id = serializers.UUIDField(read_only=True, help_text="The scanner that produced this observation.")
    scanner_origin = serializers.ChoiceField(
        choices=ScannerOrigin.choices,
        read_only=True,
        help_text=(
            "Where the producing scanner came from. `configured` scanners are saved, named, and have a detail "
            "page; `inline` ones are throwaways minted for a one-off scan and are not addressable, so callers "
            "must not link to them."
        ),
    )
    session_id = serializers.CharField(read_only=True, help_text="Session recording id this scanner was applied to.")
    status = serializers.ChoiceField(
        choices=ObservationStatus.choices,
        read_only=True,
        help_text="Observation status (pending, running, succeeded, failed, ineligible).",
    )
    error_reason = serializers.CharField(read_only=True, allow_blank=True, help_text=ERROR_REASON_HELP_TEXT)
    workflow_id = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Temporal workflow id for progress queries and debugging. Empty until the workflow starts.",
    )
    scanner_snapshot = serializers.SerializerMethodField(
        help_text="Frozen view of the scanner at run time; scanner edits do not retroactively mutate this observation.",
    )
    scanner_result = serializers.SerializerMethodField(
        help_text="Result data persisted on success; null until the observation succeeds.",
    )

    @extend_schema_field(ScannerSnapshotSerializer(allow_null=True))
    def get_scanner_snapshot(self, obj: ReplayObservation) -> dict | None:
        if not obj.scanner_snapshot:
            return None  # Snapshot is supposed to be populated at create; an empty blob is a write-side bug.
        try:
            return ScannerSnapshot.model_validate(obj.scanner_snapshot).model_dump(mode="json")
        except PydanticValidationError:
            logger.exception("replay_vision.observation.malformed_scanner_snapshot", observation_id=str(obj.id))
            return None

    @extend_schema_field(ScannerResultSerializer(allow_null=True))
    def get_scanner_result(self, obj: ReplayObservation) -> dict | None:
        if not obj.scanner_result:
            return None
        try:
            return ScannerResult.model_validate(obj.scanner_result).model_dump(mode="json")
        except PydanticValidationError:
            logger.exception("replay_vision.observation.malformed_scanner_result", observation_id=str(obj.id))
            return None

    triggered_by = serializers.ChoiceField(
        choices=ObservationTrigger.choices,
        read_only=True,
        help_text="Whether this observation came from the schedule, an on-demand request, a retry of a failed or ineligible observation, or a historical backfill.",
    )
    backfill_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="Backfill that dispatched this observation; null for live, on-demand, and retry triggers.",
    )
    triggered_by_user = UserBasicSerializer(
        read_only=True,
        allow_null=True,
        help_text="User who triggered an on-demand observation; null for scheduled observations.",
    )
    distinct_id = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Distinct id of the person in the recorded session (the subject being watched); null if unknown.",
    )
    recording_subject_email = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Email of the person in the recorded session (the subject being watched, not the user who triggered "
            "the observation), captured at scan time. Null when the session had no identified person."
        ),
    )
    previous_observation_id = serializers.SerializerMethodField(
        help_text=(
            "Id of the preceding sibling observation for the same scanner (prev/next nav), honoring any list "
            "filters and ordering passed to retrieve; only set on retrieve, null at the start of the set."
        ),
    )
    next_observation_id = serializers.SerializerMethodField(
        help_text=(
            "Id of the following sibling observation for the same scanner (prev/next nav), honoring any list "
            "filters and ordering passed to retrieve; only set on retrieve, null at the end of the set."
        ),
    )

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_previous_observation_id(self, _obj: ReplayObservation) -> uuid.UUID | None:
        return (self.context.get("neighbors") or {}).get("previous")

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_next_observation_id(self, _obj: ReplayObservation) -> uuid.UUID | None:
        return (self.context.get("neighbors") or {}).get("next")

    # `label` shadows DRF's Field.label attribute; the field name is intentional.
    label = serializers.SerializerMethodField(  # type: ignore[assignment]
        help_text="The team's shared label on this observation (correct/incorrect + feedback), or null if unlabeled.",
    )

    @extend_schema_field(ReplayObservationLabelSerializer(allow_null=True))
    def get_label(self, obj: ReplayObservation) -> dict | None:
        # Reverse one-to-one from select_related("label"); getattr returns None when unlabeled.
        label = getattr(obj, "label", None)
        if label is None:
            return None
        return {"is_correct": label.is_correct, "feedback": label.feedback}

    viewed = serializers.BooleanField(read_only=True, help_text="Whether the calling user has opened this observation.")

    media = serializers.SerializerMethodField(
        help_text="Frames illustrating this observation, in order. Empty until the media render finishes.",
    )

    @extend_schema_field(ReplayObservationMediaSerializer(many=True))
    def get_media(self, obj: ReplayObservation) -> list[dict]:
        return [
            {
                "id": media.id,
                "kind": media.kind,
                "position": media.position,
                "asset_id": media.asset_id,
                "video_start_ms": media.video_start_ms,
            }
            for media in obj.media.all()
            # The thumbnail action serves by the same rule, so a listed frame never 404s when fetched.
            if _is_servable(media.asset)
        ]

    prompt_question = serializers.SerializerMethodField(
        help_text=(
            "The scanner's prompt condensed into the one question it answers about a session. Null when the "
            "prompt has changed since this observation was scanned, since the question then describes a "
            "different prompt; read `scanner_snapshot.scanner_config.prompt` instead."
        ),
    )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_prompt_question(self, obj: ReplayObservation) -> str | None:
        # Annotated by `hydrate_for_serialization`; a queryset that skipped it just has no question.
        return question_for_snapshot(
            snapshot_config=(obj.scanner_snapshot or {}).get("scanner_config"),
            question=getattr(obj, "scanner_prompt_question", "") or "",
            source=getattr(obj, "scanner_prompt_question_source", "") or "",
        )

    prompt_valence = serializers.SerializerMethodField(
        help_text=(
            "For a monitor or scorer: `good` when a yes or a high score is good news for the team, `bad` when it "
            "is a problem, `neutral` when neither. Judged by AI from the prompt. Null for other scanner types, "
            "when not judged, or when the prompt has changed since this observation was scanned."
        ),
    )

    @extend_schema_field(serializers.ChoiceField(choices=PromptValence.choices, allow_null=True))
    def get_prompt_valence(self, obj: ReplayObservation) -> PromptValence | None:
        snapshot = obj.scanner_snapshot or {}
        return valence_for_snapshot(
            snapshot_config=snapshot.get("scanner_config"),
            scanner_type=snapshot.get("scanner_type"),
            valence=getattr(obj, "scanner_prompt_valence", "") or "",
            source=getattr(obj, "scanner_prompt_question_source", "") or "",
        )

    summary_line = serializers.SerializerMethodField(
        help_text=(
            "One line of plain text saying what the scanner found: its verdict, score, tags or title, then its "
            "own words, with markdown flattened and the text truncated. An observation that produced no result "
            "carries the reason instead, and one still in flight carries an empty string. Read this in place of "
            "`scanner_result` when you scan a list of observations."
        ),
    )

    @extend_schema_field(serializers.CharField())
    def get_summary_line(self, obj: ReplayObservation) -> str:
        return summarize_observation(obj)

    class Meta:
        model = ReplayObservation
        fields = [
            "id",
            "scanner_id",
            "scanner_origin",
            "session_id",
            "status",
            "error_reason",
            "workflow_id",
            "scanner_snapshot",
            "scanner_result",
            "prompt_question",
            "prompt_valence",
            "triggered_by",
            "triggered_by_user",
            "backfill_id",
            "distinct_id",
            "recording_subject_email",
            "previous_observation_id",
            "next_observation_id",
            "label",
            "viewed",
            "media",
            "summary_line",
            "started_at",
            "completed_at",
            "created_at",
        ]


class ObservationStatusCountsSerializer(serializers.Serializer):
    total = serializers.IntegerField(help_text="Total observations in the filtered set.")
    succeeded = serializers.IntegerField(help_text="Observations with `status=succeeded`.")
    failed = serializers.IntegerField(help_text="Observations with `status=failed`.")
    ineligible = serializers.IntegerField(help_text="Observations with `status=ineligible`.")
    in_flight = serializers.IntegerField(help_text="Observations not yet in a terminal status.")
    success_rate = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Percentage of (succeeded + failed) observations that succeeded; ineligible rows are excluded. "
            "Null when no observations have completed."
        ),
    )


class MonitorStatsSerializer(serializers.Serializer):
    yes_total = serializers.IntegerField(help_text="Succeeded observations whose verdict was `yes`.")
    no_total = serializers.IntegerField(help_text="Succeeded observations whose verdict was `no`.")
    inconclusive_total = serializers.IntegerField(help_text="Succeeded observations whose verdict was `inconclusive`.")


class TagCountSerializer(serializers.Serializer):
    tag = serializers.CharField(help_text="The tag value.")
    count = serializers.IntegerField(help_text="Number of succeeded observations carrying this tag.")


class ClassifierStatsSerializer(serializers.Serializer):
    fixed_ranked = TagCountSerializer(many=True, help_text="Top fixed-vocabulary tags by emission count.")
    freeform_ranked = TagCountSerializer(many=True, help_text="Top freeform tags by emission count.")
    total_with_tags = serializers.IntegerField(help_text="Succeeded observations that emitted at least one tag.")


class ScorerSummarySerializer(serializers.Serializer):
    min = serializers.FloatField(help_text="Minimum observed score.")
    p25 = serializers.FloatField(help_text="25th-percentile score.")
    median = serializers.FloatField(help_text="Median score.")
    mean = serializers.FloatField(help_text="Mean score.")
    p75 = serializers.FloatField(help_text="75th-percentile score.")
    max = serializers.FloatField(help_text="Maximum observed score.")
    count = serializers.IntegerField(help_text="Number of scored observations summarized.")


class ScorerHistogramSerializer(serializers.Serializer):
    labels = serializers.ListField(
        child=serializers.CharField(),
        help_text="Bucket labels (one per histogram bar) spanning the scanner's configured scale.",
    )
    counts = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="Observation count per bucket; same length as `labels`.",
    )


class ScorerStatsSerializer(serializers.Serializer):
    summary = ScorerSummarySerializer(
        allow_null=True,
        help_text="Score quantile summary; null when no observations have been scored.",
    )
    histogram = ScorerHistogramSerializer(
        allow_null=True,
        help_text="Score histogram; null when no observations have been scored.",
    )


class CoverageStatsSerializer(serializers.Serializer):
    recent_sessions = serializers.IntegerField(
        help_text="Distinct sessions observed within the last `recent_days` days."
    )
    total_sessions = serializers.IntegerField(help_text="Distinct sessions observed overall.")
    recent_days = serializers.IntegerField(help_text="Window size in days used for `recent_sessions`.")


class ObservationLabelDayCountSerializer(serializers.Serializer):
    date = serializers.DateField(help_text="Day (UTC) the observed sessions were scanned.")
    up = serializers.IntegerField(help_text="Observations scanned this day labeled correct (thumbs up).")
    down = serializers.IntegerField(help_text="Observations scanned this day labeled incorrect (thumbs down).")


class ObservationVersionMarkerSerializer(serializers.Serializer):
    date = serializers.DateField(help_text="First day (UTC) this prompt version produced observations.")
    version = serializers.IntegerField(help_text="The scanner (prompt) version number.")
    prompt = serializers.CharField(
        allow_blank=True,
        help_text="The prompt text this version ran with, taken from the observation run snapshots.",
    )
    scanner_config = serializers.JSONField(
        help_text=(
            "The full type-specific config this version ran with (prompt plus, depending on scanner type, "
            "allow_inconclusive, tags, scale, or length), taken from the observation run snapshots."
        ),
    )
    # The remaining version-tracked fields, so the history can name which one bumped a version.
    # Null means this version's run snapshots predate recording that field.
    scanner_type = serializers.CharField(allow_null=True, help_text="The scanner type this version ran as.")
    model = serializers.CharField(allow_null=True, help_text="The model this version ran on.")
    provider = serializers.CharField(allow_null=True, help_text="The provider this version ran on.")
    emits_signals = serializers.BooleanField(allow_null=True, help_text="Whether this version emitted signals.")
    query = serializers.JSONField(
        allow_null=True,
        help_text="The `RecordingsQuery` recording filters this version ran with.",
    )
    sampling_rate = serializers.FloatField(allow_null=True, help_text="The 0..1 downsample this version ran with.")
    up = serializers.IntegerField(help_text="Thumbs-up ratings on this version's observations.")
    down = serializers.IntegerField(help_text="Thumbs-down ratings on this version's observations.")
    total = serializers.IntegerField(help_text="Succeeded (ratable) observations this version produced, rated or not.")


class ObservationLabelStatsSerializer(serializers.Serializer):
    up_total = serializers.IntegerField(help_text="Observations in the filtered set labeled correct (thumbs up).")
    down_total = serializers.IntegerField(help_text="Observations in the filtered set labeled incorrect (thumbs down).")
    by_day = ObservationLabelDayCountSerializer(
        many=True,
        help_text=(
            "Daily label counts over the last `recent_days` days, bucketed by the day the session was scanned "
            "so the series tracks scanner quality over time. Days without labels are omitted."
        ),
    )
    by_rating_day = ObservationLabelDayCountSerializer(
        many=True,
        help_text=(
            "Daily label counts over the last `recent_days` days, bucketed by the day the rating was last set "
            "or changed: the team's rating activity. Days without rating changes are omitted."
        ),
    )
    version_markers = ObservationVersionMarkerSerializer(
        many=True,
        help_text=(
            "Each scanner version that produced observations (all-time), with its first day, the config it ran "
            "with, and rating counts, for chart markers and the config version history."
        ),
    )


class ObservationStatsSerializer(serializers.Serializer):
    status_counts = ObservationStatusCountsSerializer(help_text="Counts of observations by terminal status.")
    coverage = CoverageStatsSerializer(help_text="Session-level scanner coverage.")
    labels = ObservationLabelStatsSerializer(help_text="Team label (thumbs up/down) aggregates over the filtered set.")
    available_tags = serializers.ListField(
        child=serializers.CharField(),
        help_text="All distinct tags (fixed + freeform) emitted by succeeded observations in the filtered set.",
    )
    monitor = MonitorStatsSerializer(
        allow_null=True,
        help_text="Monitor-type aggregates; null when the scanner is not a monitor.",
    )
    classifier = ClassifierStatsSerializer(
        allow_null=True,
        help_text="Classifier-type aggregates; null when the scanner is not a classifier.",
    )
    scorer = ScorerStatsSerializer(
        allow_null=True,
        help_text="Scorer-type aggregates; null when the scanner is not a scorer.",
    )


class RetryResponseSerializer(serializers.Serializer):
    """Async-accepted response for POST /vision/scanners/{id}/observations/{id}/retry/."""

    workflow_id = serializers.CharField(
        help_text=(
            "Temporal workflow id for the re-run. The retried observation row is deleted; look up its "
            "replacement via GET /vision/scanners/{id}/observations/?session_id=<session_id>."
        ),
    )


# Single source of truth for orderable fields; the list endpoint's OpenAPI override mirrors these as a string enum.
OBSERVATION_ORDER_FIELDS = ("created_at", "started_at", "completed_at", "status")

# JSONB-backed sort keys. Numeric values (result_score, result_confidence, scanner_version) need a numeric cast.
_JSONB_ORDER_KEYS = ("result_score", "result_verdict", "result_confidence", "scanner_version")
_ALL_ORDER_KEYS = OBSERVATION_ORDER_FIELDS + _JSONB_ORDER_KEYS + ("recording_subject_email", "label")


# Derived from the scanner output schema so the filter can never drift from what monitors emit.
_MONITOR_VERDICTS = frozenset(get_args(MonitorVerdict))

# Annotation alias for the scorer score bounds; kept apart from the ordering aliases so both can apply at once.
_SCORE_FILTER_ALIAS = "_filter_score"


class _ObservationOrderByFilter(OrderByFilter):
    """Observation-specific ordering: plain columns + JSONB-backed keys with numeric casts and nulls-last."""

    _allowed_keys = frozenset(_ALL_ORDER_KEYS)

    def _handle(self, qs: QuerySet[ReplayObservation], key: str, descending: bool) -> QuerySet[ReplayObservation]:
        if key in ("started_at", "completed_at"):
            # Null until the row starts/settles — keep in-flight rows out of the way regardless of direction.
            return self._order_nulls_last(qs, key, descending)
        if key in OBSERVATION_ORDER_FIELDS:
            return self._order_plain(qs, key, descending)
        if key == "recording_subject_email":
            # Nullable column — keep unidentified subjects out of the way regardless of direction.
            return self._order_nulls_last(qs, "recording_subject_email", descending)
        if key == "label":
            # Sort by the shared label; unlabeled observations sort last regardless of direction so
            # labeled sessions cluster together (asc: incorrect then correct; desc: correct then incorrect).
            return self._order_nulls_last(qs, "label__is_correct", descending)
        if key == "result_score":
            return self._order_nulls_last(
                annotate_output_number(qs, "score", "_order_score"), "_order_score", descending
            )
        if key == "result_confidence":
            return self._order_nulls_last(
                annotate_output_number(qs, "confidence", "_order_confidence"), "_order_confidence", descending
            )
        if key == "scanner_version":
            version_jsonb = KeyTransform("scanner_version", "scanner_snapshot")
            version_text = KeyTextTransform("scanner_version", "scanner_snapshot")
            qs = qs.annotate(
                _version_type=jsonb_typeof(version_jsonb),
                _order_version=Case(
                    When(_version_type="number", then=Cast(version_text, IntegerField())),
                    default=Value(None),
                    output_field=IntegerField(),
                ),
            )
            return self._order_nulls_last(qs, "_order_version", descending)
        qs = qs.annotate(
            _order_verdict=KeyTextTransform("verdict", KeyTextTransform("model_output", "scanner_result")),
        )
        return self._order_nulls_last(qs, "_order_verdict", descending)


class _TeamAwareFilterBackend(DjangoFilterBackend):
    """Passes the viewset's team into the filterset so date bounds can use the project timezone."""

    def get_filterset_kwargs(self, request: Request, queryset: QuerySet, view: Any) -> dict[str, Any]:
        return {**super().get_filterset_kwargs(request, queryset, view), "team": getattr(view, "team", None)}


class ReplayObservationFilter(django_filters.FilterSet):
    status = MultiChoiceFilter(
        field_name="status",
        valid_choices=frozenset(v for v, _ in ObservationStatus.choices),
        help_text="Filter by observation status. Accepts a comma-separated list.",
    )
    triggered_by = MultiChoiceFilter(
        field_name="triggered_by",
        valid_choices=frozenset(v for v, _ in ObservationTrigger.choices),
        help_text="Filter by trigger source (schedule, on_demand, retry, or backfill). Accepts a comma-separated list.",
    )
    backfill_id = django_filters.UUIDFilter(
        field_name="backfill_id", help_text="Only observations dispatched by this backfill."
    )
    verdict = MultiChoiceFilter(
        field_name="scanner_result__model_output__verdict",
        valid_choices=_MONITOR_VERDICTS,
        error_key="verdict",
        help_text="Filter monitor observations by verdict. Accepts a comma-separated list (e.g. `yes,inconclusive`).",
    )
    min_score = django_filters.NumberFilter(
        method="_filter_min_score",
        help_text=(
            "Filter scorer observations to those scoring at or above this value. Rows with no numeric score "
            "(other scanner types, failed or in-flight runs) are excluded."
        ),
    )
    max_score = django_filters.NumberFilter(
        method="_filter_max_score",
        help_text=(
            "Filter scorer observations to those scoring at or below this value. Rows with no numeric score "
            "(other scanner types, failed or in-flight runs) are excluded."
        ),
    )
    tags = django_filters.CharFilter(
        method="_filter_tags",
        help_text=(
            "Filter classifier observations whose fixed or freeform tags include any of the given values "
            "(comma-separated). Matches if the tag appears in either `tags` or `tags_freeform`."
        ),
    )
    variant = django_filters.CharFilter(
        method="_filter_variant",
        help_text=(
            "Experiment scanners only: filter to observations attributed to any of the given variant keys "
            f"(comma-separated). `{UNATTRIBUTED_VARIANT}` matches observations with no attributed variant."
        ),
    )
    session_id = MultiChoiceFilter(
        field_name="session_id",
        help_text="Filter to observations of one or more session recordings. Accepts a comma-separated list.",
    )
    recording_subject = django_filters.CharFilter(
        field_name="recording_subject_email",
        lookup_expr="icontains",
        help_text="Filter to observations whose person email contains this value (case-insensitive).",
    )
    watch_group = django_filters.UUIDFilter(
        method="_filter_watch_group",
        help_text=(
            "Only observations the highlight feed groups with this observation as near duplicates, including itself. "
            "Pair it with the feed's `date_from` to list the sessions a feed card counts."
        ),
    )
    watch_category = django_filters.CharFilter(
        method="_filter_watch_category",
        help_text=(
            "Only observations the watch feed ranks under any of these kinds (comma-separated: "
            "failure, struggle, revenue). Pair it with `watch_group` and the feed's `categories`."
        ),
    )
    theme = django_filters.UUIDFilter(
        method="_filter_theme",
        help_text=(
            "Only issue observations in this search theme, an `id` from the themes list. "
            "Pair it with the same `date_from` and `date_to` to list the observations the theme counted."
        ),
    )
    group = django_filters.UUIDFilter(
        method="_filter_group",
        help_text=(
            "Only issue observations in this group of near duplicates, an `id` from the groups list. "
            "Pair it with the same `date_from`, `date_to`, `include_routine` and `variant` to list the observations "
            "the group counted."
        ),
    )
    include_routine = django_filters.BooleanFilter(
        method="_filter_include_routine",
        help_text="With `group`, also list the group's routine observations, as the groups list does with the same flag.",
    )
    date_from = django_filters.CharFilter(
        method="_filter_date_from",
        help_text=(
            "Only observations created at or after this time. Accepts ISO 8601, a relative date like `-7d`, "
            "or `now`; values without an explicit offset are interpreted in the project's timezone."
        ),
    )
    date_to = django_filters.CharFilter(
        method="_filter_date_to",
        help_text=(
            "Only observations created at or before this time. Accepts ISO 8601, a relative date like `-1d`, "
            "or `now` for the current time; omit it to query through the current time. Date-only values "
            "include the whole day, interpreted in the project's timezone."
        ),
    )
    labeled = django_filters.BooleanFilter(
        method="_filter_labeled",
        help_text=(
            "When true, return only observations that have a shared label (thumbs up or down); "
            "when false, only unlabeled observations."
        ),
    )
    order_by = _ObservationOrderByFilter(
        help_text=(
            "Sort observations by created_at, started_at, completed_at, status, recording_subject_email, "
            "result_score, result_verdict, result_confidence, or scanner_version. Prefix with `-` for descending. "
            "Keys that can be null (started_at, completed_at, recording_subject_email, result_*, scanner_version) "
            "sort nulls last regardless of direction."
        ),
    )

    class Meta:
        model = ReplayObservation
        fields = ["status", "triggered_by", "session_id"]

    def __init__(self, *args: Any, team: Team | None = None, **kwargs: Any) -> None:
        self._team = team
        super().__init__(*args, **kwargs)

    @property
    def _timezone_info(self) -> ZoneInfo:
        # Date bounds come from UI date pickers, so users mean them in the project timezone, not UTC.
        return self._team.timezone_info if self._team else ZoneInfo("UTC")

    @classmethod
    def schema_parameters(cls) -> list[OpenApiParameter]:
        """Mirror declared filters as `OpenApiParameter`s for `@action` methods drf-spectacular can't auto-discover."""
        return [
            OpenApiParameter(
                name,
                # Numeric and boolean filters must not surface as strings, or the generated clients type them
                # differently here than on the list endpoint drf-spectacular discovers on its own.
                float
                if isinstance(field, django_filters.NumberFilter)
                else bool
                if isinstance(field, django_filters.BooleanFilter)
                else str,
                OpenApiParameter.QUERY,
                required=False,
                description=str(field.extra.get("help_text", "")),
            )
            for name, field in cls.declared_filters.items()
            if name != "order_by"
        ]

    def _filter_labeled(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: bool
    ) -> QuerySet[ReplayObservation]:
        return queryset.filter(label__isnull=not value)

    def _filter_date_from(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: str
    ) -> QuerySet[ReplayObservation]:
        return queryset.filter(created_at__gte=self._date_bound(value, end_of_range=False))

    def _filter_date_to(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: str
    ) -> QuerySet[ReplayObservation]:
        return queryset.filter(created_at__lte=self._date_bound(value, end_of_range=True))

    def _date_bound(self, value: str, *, end_of_range: bool) -> datetime.datetime:
        try:
            return parse_date_bound(value, self._timezone_info, end_of_range=end_of_range)
        except ValueError as e:
            raise ValidationError(str(e))

    def _scored(self, queryset: QuerySet[ReplayObservation]) -> QuerySet[ReplayObservation]:
        # min_score and max_score can arrive together, and re-annotating the same alias raises.
        if _SCORE_FILTER_ALIAS in queryset.query.annotations:
            return queryset
        return annotate_output_number(queryset, "score", _SCORE_FILTER_ALIAS)

    # Both bounds look up the annotation `_scored` adds, via a literal key in a `**` dict: a plain
    # keyword can't be used because django-stubs resolves those against the model's real fields.
    # The key is spelled out rather than built from `_SCORE_FILTER_ALIAS` so no variable reaches a
    # filter lookup; rename the alias and these two have to move with it.
    def _filter_min_score(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: float
    ) -> QuerySet[ReplayObservation]:
        return self._scored(queryset).filter(**{"_filter_score__gte": value})

    def _filter_max_score(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: float
    ) -> QuerySet[ReplayObservation]:
        return self._scored(queryset).filter(**{"_filter_score__lte": value})

    def _filter_tags(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: str
    ) -> QuerySet[ReplayObservation]:
        tags = [t for t in (t.strip() for t in value.split(",")) if t]
        if not tags:
            return queryset
        # `__contains` on a JSONB array uses the `@>` operator: matches when the stored array contains the given element.
        q = Q()
        for tag in tags:
            q |= Q(scanner_result__model_output__tags__contains=[tag])
            q |= Q(scanner_result__model_output__tags_freeform__contains=[tag])
        return queryset.filter(q)

    def _filter_theme(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: uuid.UUID
    ) -> QuerySet[ReplayObservation]:
        if self._team is None:
            return queryset.none()
        return cluster_members(queryset, self._team.id, ClusterKind.THEME, value)

    def _filter_group(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: uuid.UUID
    ) -> QuerySet[ReplayObservation]:
        include_routine = self.form.cleaned_data.get("include_routine") is True
        if self._team is None:
            return queryset.none()
        return cluster_members(queryset, self._team.id, ClusterKind.GROUP, value, include_routine=include_routine)

    def _filter_include_routine(
        self, queryset: QuerySet[ReplayObservation], _name: str, _value: bool | None
    ) -> QuerySet[ReplayObservation]:
        # Read by `_filter_group`; on its own it narrows nothing.
        return queryset

    def _filter_watch_group(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: uuid.UUID
    ) -> QuerySet[ReplayObservation]:
        if self._team is None:
            return queryset.none()
        ranks = current_ranks(self._team.id)
        asked = ranks.filter(observation_id=value).values("feed_group_id").first()
        if asked is None:
            return queryset.none()
        # A row without a group stands for itself, as in the feed's builds.
        root = asked["feed_group_id"] or value
        # Matches the rows the feed counts for a card, which leaves out routine rows.
        members = ranks.filter(category__in=[CATEGORY_CODES[category] for category in ISSUE_CATEGORIES]).filter(
            Q(feed_group_id=root) | Q(observation_id=root, feed_group_id__isnull=True)
        )
        return queryset.filter(id__in=members.values("observation_id"))

    def _filter_watch_category(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: str
    ) -> QuerySet[ReplayObservation]:
        categories = validate_csv_choices(value, frozenset(ISSUE_CATEGORIES), "watch_category")
        if not categories:
            return queryset
        if self._team is None:
            return queryset.none()
        codes = [CATEGORY_CODES[category] for category in categories]
        ranked = current_ranks(self._team.id).filter(observation_id=OuterRef("id"), category__in=codes)
        return queryset.filter(Exists(ranked))

    def _filter_variant(
        self, queryset: QuerySet[ReplayObservation], _name: str, value: str
    ) -> QuerySet[ReplayObservation]:
        keys = set(split_csv(value))
        if not keys:
            return queryset
        named = keys - {UNATTRIBUTED_VARIANT}
        q = Q(_variant__in=named) if named else Q(pk__in=[])
        if UNATTRIBUTED_VARIANT in keys:
            q |= Q(_variant__isnull=True)
        # `->>` reads a missing key and a JSON null alike as SQL NULL, so both count as unattributed.
        return queryset.alias(_variant=KeyTextTransform("experiment_variant", "scanner_result")).filter(q)


# OrderingFilter renders as an array by default, which the MCP client serializes as a JSON-bracketed
# string the filter rejects. Declare it as a single-value string enum so it serializes as ?order_by=field.
_ORDER_BY_PARAMETER = OpenApiParameter(
    "order_by",
    str,
    OpenApiParameter.QUERY,
    required=False,
    enum=ordering_enum(_ALL_ORDER_KEYS),
    description=(
        "Sort observations. Plain keys: created_at, started_at, completed_at, status, "
        "recording_subject_email. JSONB keys: result_score (scorer), result_verdict (monitor), "
        "result_confidence, scanner_version. Prefix with `-` for descending; nullable keys sort nulls last either way."
    ),
)


class CreateTaskFromObservationResponseSerializer(serializers.Serializer):
    """The PostHog Task created from an observation."""

    task_id = serializers.UUIDField(
        help_text="ID of the PostHog Task holding this observation's finding, created now (201) or by an earlier call (200).",
    )


class ObservationSignalReportSerializer(serializers.Serializer):
    """An inbox report that this observation's emitted signals were grouped into."""

    id = serializers.UUIDField(help_text="ID of the inbox report, for linking to its inbox page.")
    title = serializers.CharField(
        allow_null=True,
        help_text="Report title, null while the report is still too new to have been summarized.",
    )
    status = serializers.CharField(
        help_text=(
            "The report's status in the inbox: potential, candidate, in_progress, pending_input, ready, "
            "resolved, failed, or suppressed."
        ),
    )
    created_at = serializers.DateTimeField(help_text="When the report was created.")


@dataclass(frozen=True)
class _TaskContent:
    title: str
    description: str


def _observation_task_content(observation: ReplayObservation, scanner: ReplayScanner) -> _TaskContent:
    """Title and description for a Task created from an observation's finding."""
    snapshot = observation.scanner_snapshot or {}
    scanner_name = snapshot.get("name") or scanner.name or "Replay Vision scanner"
    result = observation.scanner_result or {}
    model_output = result.get("model_output")
    # Bound the rendered finding so a large model output can't create an unwieldy task description.
    finding = (
        json.dumps(model_output, indent=2, ensure_ascii=False)[:4000] if model_output is not None else "(no result)"
    )
    title = f"Replay Vision: {scanner_name}"[:255]
    # The description becomes a coding agent's prompt when the task is later run, and the finding is
    # model output derived from recorded sessions. Fence it as untrusted data so agent-directed
    # instructions planted in a recording can't steer the agent (indirect prompt injection).
    fenced_finding = as_untrusted_data("scanner_finding", finding.splitlines())
    description = (
        f"Finding from the Replay Vision scanner '{scanner_name}' on session {observation.session_id}.\n\n"
        f"Observation: {observation.id}\n"
        f"Scanner: {scanner.id}\n\n"
        f"{fenced_finding}\n"
    )
    return _TaskContent(title=title, description=description)


@extend_schema_view(
    list=extend_schema(parameters=[_ORDER_BY_PARAMETER]),
    retrieve=extend_schema(
        parameters=[*ReplayObservationFilter.schema_parameters(), _ORDER_BY_PARAMETER],
        description=(
            "Retrieve one observation. Any list filters passed along (status, tags, order_by, …) scope the "
            "`previous_observation_id`/`next_observation_id` navigation to the matching, identically-ordered "
            "set — so prev/next from a filtered table stays within that filtered list."
        ),
    ),
)
class ReplayObservationViewSet(
    TeamAndOrgViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Read-only access to observations produced by a scanner."""

    # Upper bound on ids materialized for filtered prev/next computation (see `_observation_neighbors`).
    NEIGHBOR_SCAN_LIMIT = 5000

    scope_object = "replay_scanner"
    permission_classes = [ReplayVisionCloudOnly]
    required_scopes = ["replay_scanner:read", "session_recording:read"]
    serializer_class = ReplayObservationSerializer
    queryset = ReplayObservation.objects.all()
    filter_backends = [_TeamAwareFilterBackend]
    filterset_class = ReplayObservationFilter

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if self.action in {"retry"}:
            refuse_scout_scanner_scan(is_scout_sandbox_request(request))

    def _scanner_for_url(self) -> ReplayScanner:
        # Per-request cache so `stats` doesn't re-run the RBAC + scanner-lookup roundtrip.
        cached = getattr(self, "_scanner_for_url_cache", None)
        if cached is not None:
            return cached
        try:
            scanner_id = uuid.UUID(self.kwargs["parent_lookup_scanner_id"])
        except (KeyError, ValueError):
            raise NotFound()
        scanner = scanner_for_reading_observations(self.team_id, scanner_id)
        if scanner is None:
            raise NotFound()
        # Observations expose recording-derived output, so they inherit the scanner's RBAC and also require session_recording read.
        self.check_object_permissions(self.request, scanner)
        if not self.user_access_control.check_access_level_for_resource("session_recording", required_level="viewer"):
            raise PermissionDenied("Reading replay observations requires session_recording read access.")
        # An experiment scanner's observations are that experiment's exposed sessions, so reading them
        # needs experiment access too. Not-found, not 403: a denied experiment scanner reads as if it
        # doesn't exist, matching the serializer's targeting redaction.
        if not can_read_targeted_experiment(self.user_access_control, self.team_id, scanner):
            raise NotFound()
        self._scanner_for_url_cache = scanner
        return scanner

    def safely_get_queryset(self, queryset: QuerySet[ReplayObservation]) -> QuerySet[ReplayObservation]:
        scanner = self._scanner_for_url()
        # `_scanner_for_url` gated the scanner's *current* experiment; this gates each row against the
        # experiment recorded in its own snapshot, so retargeting can't surface historical rows the
        # caller can't access.
        return hydrate_for_serialization(
            accessible_observations(
                self.user_access_control, self.team_id, queryset.filter(team_id=self.team_id, scanner_id=scanner.id)
            ),
            viewer_id=self.request.user.id,
        ).order_by("-created_at", "id")

    def filter_queryset(self, queryset: QuerySet[ReplayObservation]) -> QuerySet[ReplayObservation]:
        # List filters scope prev/next neighbors only; the observation itself must always resolve on a detail read.
        if self.action in {"retrieve", "signal_reports"}:
            return queryset
        return super().filter_queryset(queryset)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        observation = self.get_object()
        context = {**self.get_serializer_context(), "neighbors": self._observation_neighbors(observation)}
        response = Response(self.get_serializer(observation, context=context).data)
        # Viewed step of the created → viewed → rated funnel. In-flight observations are excluded
        # because the observation scene polls this endpoint every few seconds while a scan runs.
        if observation.status not in IN_FLIGHT_STATUSES:
            report_user_action(
                cast(User, request.user),
                "replay_vision_observation_viewed",
                {
                    "observation_id": str(observation.id),
                    "scanner_id": str(observation.scanner_id),
                    "status": observation.status,
                },
                team=self.team,
                request=request,
            )
        return response

    def _observation_neighbors(self, observation: ReplayObservation) -> dict[str, uuid.UUID | None]:
        # Neighbors honor the same filters and ordering as the scanner's list endpoint, so prev/next
        # navigation started from a filtered table stays within the filtered set. Same snapshot gate
        # as the list, so prev/next can't step onto a historical row the caller can't access.
        siblings = accessible_observations(
            self.user_access_control,
            observation.team_id,
            ReplayObservation.objects.filter(team_id=observation.team_id, scanner_id=observation.scanner_id),
        ).order_by("-created_at", "id")
        # Empty values (`?status=`) are no-ops in the filterset, so they must not opt out of the fast path.
        if not any(self.request.query_params.get(key) for key in ReplayObservationFilter.base_filters):
            return self._unfiltered_neighbors(observation, siblings)
        filterset = ReplayObservationFilter(
            self.request.query_params, queryset=siblings, request=self.request, team=self.team
        )
        if not filterset.is_valid():
            # Same 400 the list endpoint gives for the identical bad query string.
            raise ValidationError(filterset.errors)
        # Hard bound on the id scan; past it, degrade to no neighbors rather than unbounded memory.
        ids: list[uuid.UUID] = list(filterset.qs.values_list("id", flat=True)[: self.NEIGHBOR_SCAN_LIMIT])
        try:
            index = ids.index(observation.id)
        except ValueError:
            # Outside the filtered set (stale deep link) or beyond the scan bound — no neighbors.
            return {"previous": None, "next": None}
        return {
            "previous": ids[index - 1] if index > 0 else None,
            "next": ids[index + 1] if index < len(ids) - 1 else None,
        }

    @staticmethod
    def _unfiltered_neighbors(
        observation: ReplayObservation, siblings: QuerySet[ReplayObservation]
    ) -> dict[str, uuid.UUID | None]:
        # Two indexed lookups instead of materializing every sibling id; mirrors the (-created_at, id) order.
        ids = siblings.values_list("id", flat=True)
        return {
            "previous": ids.filter(
                Q(created_at__gt=observation.created_at) | Q(created_at=observation.created_at, id__lt=observation.id)
            )
            .order_by("created_at", "-id")
            .first(),
            "next": ids.filter(
                Q(created_at__lt=observation.created_at) | Q(created_at=observation.created_at, id__gt=observation.id)
            )
            .order_by("-created_at", "id")
            .first(),
        }

    @extend_schema(
        parameters=[
            *ReplayObservationFilter.schema_parameters(),
            OpenApiParameter(
                "recent_days",
                int,
                OpenApiParameter.QUERY,
                description=(
                    "Window size in days for the coverage `recent_sessions` count. Clamped to [1, 365]. "
                    "Defaults to 14 when omitted."
                ),
                required=False,
            ),
        ],
        responses={200: ObservationStatsSerializer},
        description=(
            "Aggregate counts and per-scanner-type distributions over the filtered observation set. "
            "Same filters as the list endpoint apply."
        ),
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def stats(self, request: Request, **kwargs: Any) -> Response:
        scanner = self._scanner_for_url()
        queryset = self.filter_queryset(self.get_queryset())
        recent_days_raw = request.query_params.get("recent_days")
        try:
            recent_days = int(recent_days_raw) if recent_days_raw is not None else 14
        except (TypeError, ValueError):
            recent_days = 14
        payload = compute_observation_stats(scanner, queryset, recent_days=recent_days)
        return Response(payload)

    @extend_schema(
        request=None,
        responses={
            201: CreateTaskFromObservationResponseSerializer,
            200: CreateTaskFromObservationResponseSerializer,
        },
        description=(
            "Create a PostHog Task from this observation's finding so it can be triaged and fixed. "
            "Title and description are derived from the scanner and its result. Record-only: this does "
            "not start the coding agent. Idempotent per observation: once a task exists, repeat calls "
            "return its id with a 200 instead of creating a duplicate."
        ),
    )
    # task:write on top of the source-resource scopes: this mints a durable Task, so a token deliberately
    # limited to replay-vision must not bypass the Tasks endpoint's own scope requirement.
    @action(
        detail=True,
        methods=["post"],
        required_scopes=["replay_scanner:write", "session_recording:read", "task:write"],
    )
    def create_task(self, request: Request, **kwargs: Any) -> Response:
        observation = self.get_object()
        # The nested route already resolved the scanner for RBAC; the session route pays one FK fetch.
        scanner = getattr(self, "_scanner_for_url_cache", None) or observation.scanner
        # Materializing a restricted scanner's finding into a task needs object access to that scanner;
        # the session route's get_object only object-checks the observation row.
        self.check_object_permissions(self.request, scanner)
        user = cast(User, request.user)
        content = _observation_task_content(observation, scanner)
        # Lock the observation row so a client retry or concurrent double submit returns the task the
        # first call minted instead of creating a duplicate to triage.
        with transaction.atomic():
            locked = ReplayObservation.objects.select_for_update().get(pk=observation.pk)
            if locked.created_task_id is not None:
                return Response({"task_id": locked.created_task_id}, status=status.HTTP_200_OK)
            if locked.status != ObservationStatus.SUCCEEDED:
                raise ValidationError("Only succeeded observations can be turned into a task.")
            task_id = tasks_facade.create_task_without_run(
                team=self.team,
                user_id=user.id,
                profile=get_task_profile("user"),
                title=content.title,
                description=content.description,
            )
            locked.created_task_id = task_id
            locked.save(update_fields=["created_task_id"])
        return Response({"task_id": task_id}, status=status.HTTP_201_CREATED)

    @extend_schema(responses={200: ObservationSignalReportSerializer(many=True)})
    @action(
        detail=True,
        methods=["get"],
        url_path="signal_reports",
        pagination_class=None,
        required_scopes=["replay_scanner:read", "session_recording:read", "inbox:read"],
    )
    def signal_reports(self, request: Request, **kwargs: Any) -> Response:
        """The inbox reports this observation's emitted signals were grouped into, newest first."""
        # `required_scopes` only gates API keys, so a session member denied inbox access would
        # otherwise read report titles here that the reports endpoint never shows them.
        if not self.user_access_control.check_access_level_for_resource("task", required_level="viewer"):
            raise PermissionDenied("Reading an observation's signal reports requires inbox read access.")
        observation = self.get_object()
        reports = get_reports_for_signal_source_slice(
            team=self.team,
            source_product=VISION_SIGNALS_SOURCE_PRODUCT,
            source_type=VISION_SIGNALS_SOURCE_TYPE,
            extra_equals={"observation_id": str(observation.id)},
        )
        return Response(ObservationSignalReportSerializer(instance=reports, many=True).data)

    @extend_schema(request=None, responses={204: None})
    @action(
        detail=True,
        methods=["post"],
        url_path="viewed",
        # Per-user state, unlike `label`, so read scope is enough.
        required_scopes=["replay_scanner:read", "session_recording:read"],
    )
    def viewed(self, request: Request, **kwargs: Any) -> Response:
        """Record that the calling user opened this observation. Idempotent."""
        observation = self.get_object()
        ReplayObservationView.objects.for_team(observation.team_id).get_or_create(
            observation=observation, user=cast(User, request.user), defaults={"team_id": observation.team_id}
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        methods=["POST"],
        request=ObservationFeedDismissalSerializer,
        responses={204: None},
        description=(
            "Mark this observation not useful for the calling user, with an optional reason. The Highlights feed stops "
            "showing it to that user. Sending it again replaces the reason."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        responses={204: None},
        description="Undo the calling user's not-useful mark, so the Highlights feed can show the observation again.",
    )
    @action(
        detail=True,
        methods=["post", "delete"],
        url_path="feed_dismissal",
        # Per-user state, like `viewed`, so read scope is enough.
        required_scopes=["replay_scanner:read", "session_recording:read"],
    )
    def feed_dismissal(self, request: Request, **kwargs: Any) -> Response:
        observation = self.get_object()
        user = cast(User, request.user)
        if request.method == "DELETE":
            ReplayObservationFeedDismissal.objects.for_team(observation.team_id).filter(
                observation=observation, user=user
            ).delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        input_serializer = ObservationFeedDismissalSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        ReplayObservationFeedDismissal.objects.for_team(observation.team_id).update_or_create(
            observation=observation,
            user=user,
            defaults={"reason": input_serializer.validated_data["reason"]},
            create_defaults={"team_id": observation.team_id, "reason": input_serializer.validated_data["reason"]},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=None,
        parameters=[ObservationThumbnailQuerySerializer],
        responses={
            302: OpenApiResponse(description="Redirect to the image."),
            404: OpenApiResponse(
                response=ReplayVisionErrorSerializer,
                description="The observation has no such frame, or its render has not landed yet.",
            ),
        },
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path="thumbnail",
        required_scopes=["replay_scanner:read", "session_recording:read"],
    )
    def thumbnail(self, request: Request, **kwargs: Any) -> HttpResponseBase:
        """Redirect to the frame that illustrates this observation, so a caller with only the observation id can show it."""
        query = ObservationThumbnailQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        chapter = query.validated_data.get("chapter")
        kind, position = (
            (ReplayObservationMedia.Kind.THUMBNAIL, 0)
            if chapter is None
            else (ReplayObservationMedia.Kind.CHAPTER, chapter)
        )
        observation = self.get_object()
        # `get_object` already prefetched the observation's media with their assets, so this reads no rows.
        media = next(
            (
                entry
                for entry in observation.media.all()
                if entry.kind == kind and entry.position == position and _is_servable(entry.asset)
            ),
            None,
        )
        if media is None:
            raise NotFound("This observation has no thumbnail." if chapter is None else "This chapter has no frame.")
        # Object-level access to the recording itself, which the export content endpoint used to apply to
        # these bytes before they moved here. A missing row falls back to the resource-level check
        # `_scanner_for_url` already ran.
        recording = SessionRecording.objects.filter(
            team_id=observation.team_id, session_id=observation.session_id
        ).first()
        if recording is not None and not self.user_access_control.check_access_level_for_object(
            recording, required_level="viewer"
        ):
            raise NotFound()
        # Served from here, not through the export content endpoint: that one authorizes a recording
        # export by the recording alone, which would let a reader denied this scanner fetch its frames.
        asset = media.asset
        if query.validated_data["size"] == ReplayObservationMedia.Size.SMALL and _is_servable(media.small_asset):
            asset = media.small_asset
        response = get_export_asset_content_response(asset=asset, download=False)
        # The redirect target is signed for an hour, so a browser keeps the redirect well inside that and a page
        # of posters does not come back through here on every visit.
        response["Cache-Control"] = f"private, max-age={_THUMBNAIL_REDIRECT_MAX_AGE_S}"
        return response

    @extend_schema(
        request=None,
        responses={
            202: RetryResponseSerializer,
            409: OpenApiResponse(
                response=ReplayVisionErrorSerializer, description="The previous run is still finishing."
            ),
            503: OpenApiResponse(response=ReplayVisionErrorSerializer, description="The retry couldn't be started."),
        },
    )
    @action(detail=True, methods=["post"], required_scopes=["replay_scanner:write", "session_recording:read"])
    def retry(self, request: Request, **kwargs: Any) -> Response:
        """Delete a failed or ineligible observation and re-run its scanner on the same recording. Returns 202 with the workflow handle."""
        observation = self.get_object()
        # The nested route already resolved the scanner for RBAC; the session route pays one FK fetch.
        scanner = getattr(self, "_scanner_for_url_cache", None) or observation.scanner
        # Retry writes to the scanner; the session route's get_object only object-checks the observation row.
        self.check_object_permissions(self.request, scanner)
        # Status first, matching the order before this moved: it needs no query, and a succeeded
        # observation should hear that it isn't retryable rather than about consent.
        if observation.status not in (ObservationStatus.FAILED, ObservationStatus.INELIGIBLE):
            raise ValidationError("Only failed or ineligible observations can be retried.")
        # Consent is gated before the row is touched: the replacement workflow fails closed at create
        # time when consent is off, and the sweep never revisits past sessions, so a delete would leave
        # nothing behind.
        if not is_ai_data_processing_approved(self.team.id):
            raise ValidationError(
                "AI data processing is turned off for this organization, so the scan can't run. "
                "An organization admin can turn it on in organization settings."
            )
        outcome, workflow_id = retry_observation(observation=observation, user=cast(User, request.user))
        if outcome is RetryOutcome.NOT_RETRYABLE:
            # Re-read under the row lock disagreed with the check above; a racing retry won.
            raise ValidationError("Only failed or ineligible observations can be retried.")
        if outcome is RetryOutcome.CAPPED:
            raise Throttled(detail="This team is at its in-flight observation limit. Try again in a few minutes.")
        if outcome is RetryOutcome.ALREADY_RUNNING:
            # The prior run is still closing, so its deterministic id blocks the restart and no new row
            # will appear.
            return Response(
                {"detail": "The previous run is still finishing. Retry again in a moment."},
                status=status.HTTP_409_CONFLICT,
            )
        if outcome is RetryOutcome.FAILED:
            # `detail` (not `error`) so ApiError carries the message into the frontend toast.
            return Response(
                {"detail": "Failed to start the retry. The failed observation was kept; retry again in a moment."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(RetryResponseSerializer({"workflow_id": workflow_id}).data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        methods=["POST"],
        request=ReplayObservationLabelSerializer,
        responses={200: ReplayObservationLabelSerializer},
        description=(
            "Set or update the observation's shared label: whether the scanner scored the session correctly, "
            "plus optional feedback on what it got wrong. One label per observation, shared across the team; "
            "these labels feed prompt improvement. Requires editor access to the scanner."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        responses={204: None},
        description="Remove the observation's shared label. Requires editor access to the scanner.",
    )
    @action(
        detail=True,
        methods=["post", "delete"],
        url_path="label",
        # Shared team data: writing requires the scanner write scope, mirroring the scanner-edit gate.
        required_scopes=["replay_scanner:write", "session_recording:read"],
    )
    def label(self, request: Request, **kwargs: Any) -> Response:
        observation = self.get_object()
        # Label writes are scanner writes; the session route's get_object only object-checks the observation row.
        # `label`'s required_scopes carries replay_scanner:write, so this already resolves to an editor-level
        # check — object-level too, so a per-scanner grant correctly overrides a resource-wide "none" default.
        scanner = getattr(self, "_scanner_for_url_cache", None) or observation.scanner
        self.check_object_permissions(self.request, scanner)
        user = cast(User, request.user)
        if request.method == "DELETE":
            # Same parent lock the write path takes, so a concurrent re-rate cannot interleave. Unlocked,
            # the re-rate reads the old label, this delete reports the removal, and the re-rate then
            # rewrites identical values and reports nothing: a label that exists, counted as removed.
            with transaction.atomic():
                ReplayObservation.objects.select_for_update().only("pk").filter(
                    pk=observation.pk, team_id=observation.team_id
                ).first()
                deleted, _ = ReplayObservationLabel.objects.filter(
                    observation=observation, team_id=observation.team_id
                ).delete()
            # Without this the rated-session count only ever grows, because un-rating leaves no trace.
            # Reported after the commit, since it leaves the process and cannot be rolled back.
            if deleted:
                report_user_action(
                    user,
                    "replay_vision_observation_rating_removed",
                    {
                        "observation_id": str(observation.id),
                        "scanner_id": str(observation.scanner_id),
                    },
                    team=self.team,
                    request=request,
                )
            return Response(status=204)
        input_serializer = ReplayObservationLabelSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        # Lock the parent row so two concurrent first-time ratings serialize: unlocked, both see no label,
        # both insert, and the loser hits the OneToOne constraint as a 500.
        with transaction.atomic():
            # `only("pk")`: the lock is the point, and the full row drags its JSONB columns along.
            ReplayObservation.objects.select_for_update().only("pk").filter(
                pk=observation.pk, team_id=observation.team_id
            ).first()
            # Read under the same lock as the write, so the before/after comparison can't miss a
            # concurrent edit and report a change as a no-op.
            previous = (
                ReplayObservationLabel.objects.filter(observation=observation, team_id=observation.team_id)
                .values("is_correct", "feedback")
                .first()
            )
            # team_id in the lookup keeps the query team-scoped.
            label, is_new = ReplayObservationLabel.objects.update_or_create(
                observation=observation,
                team_id=observation.team_id,
                defaults={
                    "is_correct": input_serializer.validated_data["is_correct"],
                    "feedback": input_serializer.validated_data.get("feedback", ""),
                    "created_by": user,
                },
            )
        verdict_changed = previous is None or previous["is_correct"] != label.is_correct
        feedback_changed = previous is None or previous["feedback"] != label.feedback
        # The core rating signal: thumbs up/down on whether the scanner got the session right.
        # The feedback box autosaves while the user types and resends the whole label each time, so a save
        # that changes nothing reaches here often. Reporting those counts one rated session many times over.
        if verdict_changed or feedback_changed:
            report_user_action(
                user,
                "replay_vision_observation_rated",
                {
                    "observation_id": str(observation.id),
                    "scanner_id": str(observation.scanner_id),
                    "is_correct": label.is_correct,
                    "has_feedback": bool(label.feedback),
                    # Count `is_new` for rated sessions; count the event itself for rating activity.
                    "is_new": is_new,
                    "verdict_changed": verdict_changed,
                },
                team=self.team,
                request=request,
            )
        return Response(ReplayObservationLabelSerializer(label).data)


class ObservationSearchQuerySerializer(serializers.Serializer):
    q = serializers.CharField(
        max_length=2000,
        help_text="Natural-language description of what to find, e.g. 'users confused by the pricing page'.",
    )
    scanner_id = serializers.UUIDField(
        required=False,
        help_text="Search a single scanner's observations. Defaults to every scanner you can read.",
    )
    verdict = serializers.CharField(
        required=False,
        help_text="Comma-separated monitor verdicts to keep, e.g. `yes,inconclusive`.",
    )
    tags = serializers.CharField(
        required=False,
        help_text="Comma-separated classifier tags to keep. Matching is case- and format-insensitive. "
        "Unlike `verdict`, tags are not validated against a fixed list, so an unknown tag matches nothing.",
    )
    min_score = serializers.FloatField(
        required=False, help_text="Keep only scorer observations with a score at or above this value."
    )
    max_score = serializers.FloatField(
        required=False, help_text="Keep only scorer observations with a score at or below this value."
    )
    date_from = serializers.CharField(
        required=False,
        help_text=(
            "Only observations analyzed at or after this time. Accepts ISO 8601, a relative date like `-7d`, "
            "or `now`; values without an explicit offset are interpreted in the project's timezone."
        ),
    )
    date_to = serializers.CharField(
        required=False,
        help_text=(
            "Only observations analyzed at or before this time. Accepts ISO 8601, a relative date like `-1d`, "
            "or `now` for the current time; omit it to query through the current time. Date-only values "
            "include the whole day, interpreted in the project's timezone."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_SEARCH_LIMIT,
        default=DEFAULT_SEARCH_LIMIT,
        help_text=f"Maximum number of results (default {DEFAULT_SEARCH_LIMIT}, at most {MAX_SEARCH_LIMIT}).",
    )

    def validate_date_from(self, value: str) -> str:
        return validate_date_bound(value)

    def validate_date_to(self, value: str) -> str:
        return validate_date_bound(value)

    def validate_verdict(self, value: str) -> str:
        # Same contract as the list endpoint's verdict filter: an unknown verdict is a 400, not a silent empty result.
        invalid = sorted({v for v in split_csv(value) if v not in _MONITOR_VERDICTS})
        if invalid:
            raise serializers.ValidationError(f"Invalid value(s) {invalid}; allowed: {sorted(_MONITOR_VERDICTS)}.")
        return value

    def validate_min_score(self, value: float) -> float:
        return self._finite_score(value)

    def validate_max_score(self, value: float) -> float:
        return self._finite_score(value)

    @staticmethod
    def _finite_score(value: float) -> float:
        # FloatField accepts `nan` and `inf`, which would reach the ClickHouse parameter binding.
        if not math.isfinite(value):
            raise serializers.ValidationError("Must be a finite number.")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        min_score, max_score = attrs.get("min_score"), attrs.get("max_score")
        # An empty-by-construction range is a caller mistake; a 400 here is cheaper than an embedding
        # call plus a ClickHouse scan that can only return nothing.
        if min_score is not None and max_score is not None and min_score > max_score:
            raise serializers.ValidationError("`min_score` cannot be greater than `max_score`.")
        return attrs


class ObservationSearchResultSerializer(serializers.Serializer):
    observation = ReplayObservationSerializer(help_text="The matching observation.")
    distance = serializers.FloatField(
        help_text="Cosine distance between the search text and the observation's closest embedding. Lower is a "
        "closer match. Only comparable to other results in the same response.",
    )
    matched_content = serializers.CharField(
        allow_blank=True,
        help_text="Excerpt of the observation text that best matched the search, truncated. Empty for "
        "observations analyzed before excerpts were stored.",
    )


class ObservationSearchResponseSerializer(serializers.Serializer):
    results = ObservationSearchResultSerializer(many=True, help_text="Matching observations, most relevant first.")
    truncated = serializers.BooleanField(
        help_text="True when more matches may exist beyond `results`, so the response is a top slice "
        "rather than everything that matched."
    )
    reranked = serializers.BooleanField(
        help_text="True when a relevance model reordered the top results after the embedding match. False when "
        "the results are in embedding distance order, for example because the model did not answer in time."
    )


class SearchSuggestionsQuerySerializer(serializers.Serializer):
    scanner_id = serializers.UUIDField(
        required=False,
        help_text="Scope to a single scanner's observations. Defaults to every scanner you can read.",
    )


class SearchSuggestionsResponseSerializer(serializers.Serializer):
    queries = serializers.ListField(
        child=serializers.CharField(),
        help_text=f"Up to {MAX_SUGGESTED_QUERIES} example searches naming the largest active themes in recent "
        "issue observations. Empty until a scanner has a named theme.",
    )


def _csv_values(raw: str | None) -> list[str] | None:
    return split_csv(raw) or None if raw else None


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "session_id",
                str,
                OpenApiParameter.QUERY,
                required=True,
                description="Session recording id to return observations for.",
            )
        ]
    ),
)
class SessionReplayObservationViewSet(ReplayObservationViewSet):
    """A session's observations across every scanner the caller can read, plus the team-level semantic
    `search` action, which resolves its own scanner scope instead of this queryset."""

    # The dock fetches one session's observations; `session_id` is required and enforced in
    # safely_get_queryset, so this viewset needs none of the base's optional list filters.
    filter_backends: list = []

    def safely_get_queryset(self, queryset: QuerySet[ReplayObservation]) -> QuerySet[ReplayObservation]:
        # Observations expose recording-derived output, so reading them requires session_recording read.
        if not self.user_access_control.check_access_level_for_resource("session_recording", required_level="viewer"):
            raise PermissionDenied("Reading replay observations requires session_recording read access.")
        # Observations inherit their scanner's RBAC. The generic access filter keys on the ReplayObservation
        # row rather than its scanner, so scope explicitly to the scanners this caller can read (current
        # targeting included), then gate each row against the experiment in its own snapshot so a
        # retargeted scanner can't surface historical rows the caller can't access.
        readable_scanner_ids = readable_observation_scanner_ids(self.user_access_control, self.team_id)
        queryset = queryset.filter(team_id=self.team_id, scanner_id__in=readable_scanner_ids)
        # Scope to the session before the experiment gate runs: the replay page always has a session, so
        # filtering session_id first keeps the access lookup off the team's whole observation history.
        # A bare list would scan that history.
        if self.action == "list":
            session_id = self.request.query_params.get("session_id")
            if not session_id:
                raise ValidationError("The `session_id` query parameter is required.")
            queryset = queryset.filter(session_id=session_id)
        return hydrate_for_serialization(
            accessible_observations(self.user_access_control, self.team_id, queryset), viewer_id=self.request.user.id
        ).order_by("-created_at", "id")

    # Hide `stats/` on the session-scoped viewset — it has no `parent_lookup_scanner_id` to dispatch on.
    def stats(self, request: Request, **kwargs: Any) -> Response:  # type: ignore[override]
        raise NotFound()

    @extend_schema(
        parameters=[ObservationSearchQuerySerializer],
        responses={
            200: ObservationSearchResponseSerializer,
            503: OpenApiResponse(
                response=ReplayVisionErrorSerializer, description="The embedding service did not respond."
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        throttle_classes=[ReplayVisionSearchBurstRateThrottle, ReplayVisionSearchSustainedRateThrottle],
    )
    def search(self, request: Request, **kwargs: Any) -> Response:
        """Rank observations by semantic similarity to the search text, optionally filtered by exact outcome
        (verdict, score, tags)."""
        params = ObservationSearchQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        validated = params.validated_data

        scanner_ids = readable_scanner_ids_in_scope(self.user_access_control, self.team_id, validated.get("scanner_id"))
        if not scanner_ids:
            return self._search_response([])
        # Gate before the embedding call so an opted-out org gets an actionable 400, not an opaque failure.
        if not is_ai_data_processing_approved(self.team.id):
            raise ValidationError(
                "AI data processing is turned off for your organization. Turn it on in organization settings "
                "to search Replay Vision observations.",
                code=AI_CONSENT_REQUIRED_CODE,
            )
        filters = ObservationSearchFilters.from_raw(
            verdict=_csv_values(validated.get("verdict")),
            tags=_csv_values(validated.get("tags")),
            min_score=validated.get("min_score"),
            max_score=validated.get("max_score"),
            date_from=validated.get("date_from"),
            date_to=validated.get("date_to"),
            timezone_info=self.team.timezone_info,
        )
        team, query = self.team, validated["q"]
        try:
            response = search_observations(
                self.team,
                self.user_access_control,
                scanner_ids,
                lambda: query_vector_for(team, query),
                validated["limit"],
                filters,
                rerank_query=validated["q"],
            )
        except requests.RequestException as error:
            # The embedding worker is unreachable, slow, or failing, so the caller can retry. A rejected
            # request is a bug on our side, not retryable, and should surface as a 500.
            if not is_transient_embedding_error(error):
                raise
            logger.warning("replay_vision.observation_search.embedding_failed", team_id=self.team_id, exc_info=True)
            raise EmbeddingUnavailableError()
        return self._search_response(response.results, truncated=response.truncated, reranked=response.reranked)

    @extend_schema(
        parameters=[SearchSuggestionsQuerySerializer],
        responses={200: SearchSuggestionsResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="search_suggestions",
        throttle_classes=[ReplayVisionSearchBurstRateThrottle, ReplayVisionSearchSustainedRateThrottle],
    )
    def search_suggestions(self, request: Request, **kwargs: Any) -> Response:
        """Example searches for the Search tab's empty state: the labels of the largest active themes the
        embedding consumer named from recent issue observations. Reads only, with no side effect."""
        params = SearchSuggestionsQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        scanner_ids = readable_scanner_ids_in_scope(
            self.user_access_control, self.team_id, params.validated_data.get("scanner_id")
        )
        queries = theme_suggestions(self.team_id, scanner_ids, now())
        return Response(SearchSuggestionsResponseSerializer({"queries": queries}).data)

    @extend_schema(request=SearchSuggestionsQuerySerializer, responses={204: None})
    @action(
        detail=False,
        methods=["POST"],
        url_path="search_viewed",
        throttle_classes=[ReplayVisionSearchBurstRateThrottle, ReplayVisionSearchSustainedRateThrottle],
    )
    def search_viewed(self, request: Request, **kwargs: Any) -> Response:
        """Warm the query vectors for the suggestions the Search tab showed, so a click on one searches at once.
        It embeds text, so it is a POST rather than part of the read."""
        params = SearchSuggestionsQuerySerializer(data=request.data)
        params.is_valid(raise_exception=True)
        scanner_ids = readable_scanner_ids_in_scope(
            self.user_access_control, self.team_id, params.validated_data.get("scanner_id")
        )
        # The phrases derive from recordings, so they reach the embedding service only with AI data processing on.
        if is_ai_data_processing_approved(self.team.id):
            warm_query_vectors(self.team, theme_suggestions(self.team_id, scanner_ids, now()))
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _search_response(
        self, results: list[ObservationSearchResult], truncated: bool = False, reranked: bool = False
    ) -> Response:
        serializer = ObservationSearchResponseSerializer(
            {"results": results, "truncated": truncated, "reranked": reranked}, context=self.get_serializer_context()
        )
        return Response(serializer.data)

    @extend_schema(exclude=True)
    @action(detail=True, methods=["GET"], url_path="progress", renderer_classes=[ServerSentEventRenderer])
    def progress(self, request: Request, **kwargs: Any) -> HttpResponseBase:
        """Stream live progress (phase + rendering frame counts) for one in-flight observation as SSE.

        `get_object()` applies the same RBAC scoping as retrieve, so this can't leak observations the caller
        can't read. The stream self-terminates once the observation reaches a terminal state.
        """
        # The generator is `async def` — WSGI can't consume an async iterator, so fail loudly there.
        if getattr(settings, "SERVER_GATEWAY_INTERFACE", "ASGI") != "ASGI":
            raise RuntimeError("observation progress stream requires ASGI.")
        observation = self.get_object()
        return sse_streaming_response(stream_observation_progress(observation), endpoint="replay_vision_observation")

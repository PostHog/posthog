"""The scanner model serializer and its validation."""

from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn, cast
from uuid import UUID

from django.db import IntegrityError, models, transaction
from django.db.models import Exists, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

import structlog
from drf_spectacular.utils import extend_schema_field
from pydantic import ValidationError as PydanticValidationError
from rest_framework import serializers

from posthog.schema import RecordingsQuery

from posthog.api.shared import UserBasicSerializer
from posthog.api.tagged_item import TaggedItemSerializerMixin
from posthog.event_usage import EventSource, get_event_source, report_user_action
from posthog.models.integer_field_bounds import INTEGER_FIELD_MAX
from posthog.models.tag import tagify
from posthog.models.team import Team
from posthog.permissions import get_authenticator_scopes, scopes_caller_lacks

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.presentation.access_control import UserAccessControlSerializerMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.resources import resource_for_object
from products.replay_vision.backend.billing import observation_credits_for_model, projected_monthly_credits
from products.replay_vision.backend.consent import require_ai_consent
from products.replay_vision.backend.core.scanners.stored_config import parse_experiment_config
from products.replay_vision.backend.facade.enums import ScannerProvider
from products.replay_vision.backend.models.replay_observation import ReplayObservation, snapshot_version
from products.replay_vision.backend.models.replay_scanner import (
    ReplayScanner,
    ScannerDisabledReason,
    ScannerModel,
    ScannerType,
)
from products.replay_vision.backend.models.replay_scanner_sweep_state import (
    ReplayScannerSweepState,
    load_sweep_state_or_default,
)
from products.replay_vision.backend.models.vision_alert import VisionAlertConfiguration
from products.replay_vision.backend.prompt_questions import question_fields_for_save, scanner_question
from products.replay_vision.backend.queries import ESTIMATE_STALE_AFTER, MIN_SAMPLING_RATE
from products.replay_vision.backend.queries.filter_errors import REDACTED_FILTER_ERROR
from products.replay_vision.backend.queries.recent_recordings import has_recent_recordings
from products.replay_vision.backend.quota import (
    FREE_CREDITS_USED_CODE,
    QuotaState,
    ScannerBudget,
    ScannerSpend,
    compute_scanner_budgets,
    credits_used_by_scanner,
    free_credits_used_up,
    quota_state,
)
from products.replay_vision.backend.scanner_access import (
    SCANNER_CREATOR_LOST_ACCESS_CODE,
    accessible_experiment_ids,
    accessible_observations,
    can_read_targeted_experiment,
    creator_can_scan,
    is_experiment_accessible,
    recording_viewer_access,
)
from products.replay_vision.backend.scanner_config import acting_user, analytics_source_kwargs, scanner_config_error
from products.replay_vision.backend.scanner_dashboard import (
    DASHBOARD_SUGGESTION_MIN_OBSERVATIONS,
    live_dashboard_ids,
    scanners_ready_for_dashboard,
)
from products.replay_vision.backend.scanner_lifecycle import scanner_lifecycle_properties
from products.replay_vision.backend.scanner_status import (
    ObservationPresence,
    ScannerStatus,
    ScannerStatusInputs,
    ScannerStatusReason,
    ScannerStatusResult,
    no_matches_possible,
    scanner_status,
)
from products.replay_vision.backend.scope.experiment import ExperimentScope
from products.replay_vision.backend.scope.flag import scope_api_enabled
from products.replay_vision.backend.scope.load import experiment_id_of, scope_for
from products.replay_vision.backend.scout_pause import pause_scouts_for_person
from products.replay_vision.backend.scout_writes import check_scout_scanner_credit_limit
from products.replay_vision.backend.temporal.read_meter_types import (
    current_sweep_throttle_factor,
    scheduled_sweep_throttle_factor,
)
from products.replay_vision.backend.temporal.sweep_cadence import SweepCadenceInputs, sweep_interval

from . import lifecycle, scanner_fields

logger = structlog.get_logger(__name__)


class ScannerCreationMethod(models.TextChoices):
    """How a person built a scanner in the UI. Reported once at creation, never stored.

    Shares its values with the `creation_method` property on `replay_vision_scanner_creation_started`,
    which the app sends when the person picks a path. Same words at both ends, so a report can see
    who switched paths between starting and saving.

    These are the values a caller may send. The property reported on the event can also hold an
    `EventSource` — see `_reported_creation_method`.
    """

    AI = "ai", "AI draft"
    TEMPLATE = "template", "Template"
    SCRATCH = "scratch", "From scratch"


def _event_source(context: dict[str, Any]) -> EventSource | None:
    request = context.get("request")
    return get_event_source(request) if request is not None else context.get("event_source")


def _reported_creation_method(context: dict[str, Any], claimed: str | None) -> str | None:
    """What `creation_method` says on the created event.

    The field answers how a person filled the creation form, so only a request from the app can
    answer it at all. Every other surface reports its own source instead, which keeps the values
    mutually exclusive: `ai`/`template`/`scratch` mean a person in the editor, anything else names
    the caller. An agent creating a scanner over MCP is not someone building one by hand, and
    letting it report `scratch` inflates the hand-built side of any comparison between the paths.

    Worth the override rather than only filling in a missing value: the wizard creates several times
    more scanners than the app does, and it already sends a method on some of its calls.

    Max reaches the serializer directly with no HTTP request, so it declares its surface in the
    context the same way it passes `user`. Without that it would fall through as unattributed, which
    is the one gap a request-derived source cannot close.
    """
    source = _event_source(context)
    if source is None:
        return claimed
    return claimed if source == EventSource.WEB else source.value


def _reported_entry_point(context: dict[str, Any], claimed: str | None) -> str | None:
    """What `entry_point` says on the created event: the in-app surface, or the caller for anything else.

    Only the app has in-app surfaces, so any other caller reports its own source, whatever it
    sends. Otherwise an agent could claim `replay_filters` and count toward that surface.
    """
    source = _event_source(context)
    if source is None or source == EventSource.WEB:
        return claimed
    return source.value


# Size caps enforced at the write boundary; scanner_config and query are copied into every observation's snapshot.
_MAX_DESCRIPTION_LENGTH = 1_000

# Each tag costs get_or_create round trips in set_tags_on_object, so cap the list.
_MAX_TAGS = 32
_EVER_OBSERVED_LOOKBACK_ROWS = 200


def _consume_the_launch_marker(instance: ReplayScanner, validated_data: dict[str, Any], *, was_enabled: bool) -> None:
    """Clear a scope's launch marker on the enable that honours it.

    The launch receiver clears the marker when it starts a scanner, so a later turn-off and
    relaunch does not start it again. An enable by hand has to do the same. Written into
    `validated_data` rather than into the validated attrs, because a scope in the attrs would also
    retire the row's legacy store.
    """
    scope = validated_data.get("scope", instance.scope)
    if was_enabled or not validated_data.get("enabled"):
        return
    if isinstance(scope, dict) and scope.get("start_on_launch"):
        validated_data["scope"] = {k: v for k, v in scope.items() if k != "start_on_launch"}


class ReplayScannerSerializer(TaggedItemSerializerMixin, UserAccessControlSerializerMixin, serializers.ModelSerializer):
    """A Replay Vision scanner: its type, targeting query, and AI configuration."""

    experiment_targeting = scanner_fields.ScannerExperimentTargetingField(
        required=False,
        allow_null=True,
        help_text=(
            "The experiment this scanner's targeting watches, if any. "
            "Set null when the experiment targeting is removed."
        ),
    )
    scope = scanner_fields.ScannerScopeField(
        required=False,
        allow_null=True,
        help_text=(
            "Which sessions the scanner watches beyond its filters, and the label it gives each "
            "one. Null on a scanner that has no scope watches every session the filters match. A "
            "stored scope can be narrowed or widened but not removed, because its experiment is "
            "fixed after creation; make a new scanner to watch every session instead."
        ),
    )
    scope_summary = serializers.SerializerMethodField(
        help_text="What this scanner's scope watches, for a reader that cannot see the experiment.",
    )
    name = serializers.CharField(
        max_length=255,
        help_text="Human-readable scanner name. Unique within the team.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=_MAX_DESCRIPTION_LENGTH,
        help_text="Free-form description shown in the scanner management UI.",
    )
    # Redeclared over the mixin's bare ListField so the generated types get string[] instead of unknown[].
    tags = serializers.ListField(
        child=serializers.CharField(max_length=255),  # Tag.name column limit.
        required=False,
        max_length=_MAX_TAGS,
        help_text=(
            "Organizational tags for this scanner. Distinct from a classifier's categories in scanner_config. "
            "Tags cannot contain commas."
        ),
    )
    scanner_type = serializers.ChoiceField(
        choices=ScannerType.choices,
        help_text="What the scanner does: monitor, classifier, scorer, or summarizer.",
    )
    goal = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=2000,
        help_text=(
            "The goal an AI draft was built from, in the creator's own words, so the scanner keeps "
            "what it was meant to find. Set on create only and ignored on update."
        ),
    )
    creation_method = serializers.ChoiceField(
        choices=ScannerCreationMethod.choices,
        required=False,
        allow_null=True,
        write_only=True,
        help_text=(
            "How the creator built this scanner: from an AI draft, from a template, or from scratch. "
            "Reported to product analytics at creation and not stored on the scanner. Independent of "
            "any experiment the creator is in, since a person offered the AI flow can still fill the "
            "form by hand. Only the app can answer this, so a request from anywhere else reports the "
            "calling surface instead of whatever it sends here. Ignored on update."
        ),
    )
    entry_point = serializers.RegexField(
        r"^[a-z0-9_]{1,64}$",
        required=False,
        allow_null=True,
        write_only=True,
        help_text=(
            "The app surface the creator started from, such as `replay_filters`. Reported to product "
            "analytics at creation so a scanner can be attributed to its entry point, and not stored "
            "on the scanner. Only the app's value is kept: any other caller is reported as its own "
            "source, such as `mcp`. Ignored on update."
        ),
    )
    scanner_config = serializers.JSONField(
        help_text=(
            "Type-specific configuration. All scanner types require `prompt`; monitors add optional `allow_inconclusive`, "
            "classifiers add `tags`, scorers add `scale`, summarizers add optional `length`."
        ),
    )
    prompt_question = serializers.SerializerMethodField(
        help_text=(
            "The current prompt condensed by AI into the one question the scanner answers about a session. "
            "Falls back to the prompt's first line when no question matches the current prompt."
        ),
    )
    query = scanner_fields.RecordingsQueryField(
        required=False,
        help_text=(
            "Persisted `RecordingsQuery` shape used to pick candidate sessions. "
            "`date_from`/`date_to` are stripped on save — the schedule controls time, not the user."
        ),
    )
    sampling_rate = serializers.FloatField(
        required=False,
        min_value=0.0,
        max_value=1.0,
        help_text=(
            "0..1 random downsample applied after the query matches. Defaults to 1.0 (no downsampling). "
            "Use exactly 0 to pause scanning; non-zero rates below 0.0001 (0.01%) are rejected as below "
            "the sampling precision."
        ),
    )
    credit_limit = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        # int4 bound: DRF never runs full_clean, so an over-int4 value would 500 in Postgres, not 400.
        max_value=INTEGER_FIELD_MAX,
        help_text=(
            "Optional cap on this scanner's own credit spend per billing period. Null means no scanner-level "
            "cap. When reached, this scanner stops scanning until the period resets. It stays enabled and "
            "does not scan the sessions it skipped."
        ),
    )
    provider = serializers.ChoiceField(
        choices=ScannerProvider.choices,
        required=False,
        help_text="LLM provider. v1 is Google-only.",
    )
    model = serializers.ChoiceField(
        choices=ScannerModel.choices,
        help_text="Concrete model to use for this scanner.",
    )
    enabled = serializers.BooleanField(
        required=False,
        help_text="When false, the reconciler removes the scanner's Temporal schedule. On-demand triggers still work.",
    )
    take_over_as_creator = serializers.BooleanField(
        required=False,
        write_only=True,
        help_text=(
            "Set with `enabled: true` to turn on a scanner whose creator can no longer view recordings. "
            "The caller becomes the scanner's creator, and scheduled scans then run as the caller. "
            f"Without it, that request fails with code `{SCANNER_CREATOR_LOST_ACCESS_CODE}`."
        ),
    )
    emits_signals = serializers.BooleanField(
        required=False,
        help_text="When true, the prompt is augmented with the Signal side mission and the scanner emits PostHog Signals.",
    )

    scanner_version = serializers.IntegerField(
        read_only=True,
        help_text="Increments on every config-changing save. Observations snapshot this value.",
    )
    estimated_monthly_observations = serializers.IntegerField(
        source="sweep_state.estimated_monthly_observations",
        read_only=True,
        allow_null=True,
        help_text="Latest projected observations/month for this scanner. Null until first computed.",
    )
    estimated_at = serializers.DateTimeField(
        source="sweep_state.estimated_at",
        read_only=True,
        allow_null=True,
        help_text=(
            "When `estimated_monthly_observations` was last computed. Null means the estimate is being recomputed "
            "after a config change or has never run, so the stored number may be stale."
        ),
    )
    credits_per_observation = serializers.SerializerMethodField(
        help_text="Credits one observation by this scanner costs (1 credit = $0.01), derived from `model`.",
    )
    estimated_monthly_credits = serializers.SerializerMethodField(
        help_text=(
            "`estimated_monthly_observations` priced at `credits_per_observation`, capped at `credit_limit` when one "
            "is set. Null until the estimate is first computed."
        ),
    )
    credits_this_month = serializers.SerializerMethodField(
        help_text=(
            "Credits billed for this scanner's observations created in the current billing period "
            "(1 credit = $0.01), each at the price frozen when it succeeded. Deleted observations still count."
        ),
    )
    observations_this_month = serializers.SerializerMethodField(
        help_text="Billed observations this scanner created in the current billing period, including deleted ones.",
    )
    credits_used_against_limit = serializers.SerializerMethodField(
        help_text=(
            "Credits counted against `credit_limit` for the current billing period: settled receipts plus "
            "in-flight observations, priced from their frozen snapshot model. This "
            "is what the limit gate measures, so it includes work still in progress. It is not the same as "
            "`credits_this_month`, which counts only succeeded observations. For a `free_only` scanner bound by the "
            "organization's free credits, this is the organization's usage, not the scanner's own."
        ),
    )
    limit_from_free_credits = serializers.SerializerMethodField(
        help_text=(
            "True when the organization's free credits bind this `free_only` scanner rather than its own "
            "`credit_limit`. `credits_used_against_limit` is then the organization's usage, measured against "
            "its free credits."
        ),
    )
    limit_reached = serializers.SerializerMethodField(
        help_text=(
            "Whether this scanner has stopped because of its own credit limit, or, for a `free_only` scanner, "
            "because the organization has used its free credits. True when the budget left cannot cover one "
            "more observation, which is the same test the scanner's enforcement gates apply. Always false when "
            "no limit is set and `free_only` is false."
        ),
    )
    sweep_throttle_factor = serializers.SerializerMethodField(
        help_text=(
            "How much the scheduled sweep is slowed to keep this scanner inside its daily ClickHouse read "
            "budget. 1 means it checks for new recordings on the normal schedule; N means it checks once "
            "every N schedule intervals. Expensive filters raise it."
        ),
    )
    sweep_interval_minutes = serializers.SerializerMethodField(
        help_text=(
            "How often, in minutes, the scheduled sweep checks this scanner for new recordings. Null when the "
            "scanner is off or its sweep is paused because it cannot scan. Scanners that rarely find recordings, "
            "or read a lot of data, are checked less often. Scanners created or edited in the last day, or with "
            "an enabled alert, are checked as often as their read budget allows."
        ),
    )
    dashboard_id = serializers.SerializerMethodField(
        help_text=(
            "Dashboard created for this scanner with the create_dashboard action. Null when none was created "
            "or the user deleted it."
        ),
    )
    dashboard_suggested = serializers.SerializerMethodField(
        help_text=(
            f"Whether to offer the user a dashboard for this scanner: true when the scanner has no dashboard and at "
            f"least {DASHBOARD_SUGGESTION_MIN_OBSERVATIONS} succeeded observations to chart. Offer it once and do not "
            "repeat the offer if the user declines."
        ),
    )
    status = serializers.SerializerMethodField(
        help_text=(
            "What the scanner is doing now. `off`: turned off, see `status_reason`. `no_sampling`: sampling is 0%, "
            "so nothing is scanned. `replay_off`: session replay is off for the project. `no_recordings`: the "
            "project has no recordings from the last 30 days. `limit_reached`: a credit limit stopped it. "
            "`quota_exhausted`: the organization's Replay Vision credits are used up. `filter_error`: its filters "
            "fail, see `filter_error`. `paused`: on, but its sweep is paused until it can scan again. `starting`: "
            "the first sweep has not finished. `delayed`: the sweep is behind schedule. `no_matches`: a day or more "
            "after its last edit, sweeps since that edit found nothing to observe, see `status_reason`. "
            "`throttled`: its filters read a lot of data, so it is checked less often. `running`: scanning normally. "
            "Only callers who can read session recordings get `replay_off`, `no_recordings` or `no_matches`."
        ),
    )
    status_reason = serializers.SerializerMethodField(
        help_text=(
            "Why the scanner has its `status`, or null when no reason applies. For `off`: the same values as "
            "`disabled_reason`, null when it was created off. For `limit_reached`: `free_credits_used` when the "
            "organization's free credits stopped a free-only scanner, otherwise `credit_limit`. For `paused`: "
            "`experiment_not_running` (its experiment is paused, ended, or archived), `credit_limit`, "
            "`filter_error`, or `no_principal`. For `no_matches`: `never_matched` when the scanner never produced an "
            "observation, otherwise `no_matches_since_change`."
        ),
    )
    disabled_reason = serializers.ChoiceField(
        choices=ScannerDisabledReason.choices,
        read_only=True,
        allow_null=True,
        help_text=(
            "Why the scanner is off, or null when it is on or was created off. `manual`: a person turned it off. "
            "`free_credits_used`: a `free_only` scanner stopped when the free credits ran out. `no_ai_consent`: the "
            "organization has not approved AI data processing. `creator_lost_access`: the creator can no longer "
            "view recordings, which the sweep reads as them, so turning the scanner on requires "
            "`take_over_as_creator`. `experiment_deleted`: its experiment was deleted."
        ),
    )
    last_swept_at = serializers.DateTimeField(
        source="sweep_state.last_swept_at",
        read_only=True,
        help_text="Watermark for the scanner's last scheduled fire. Mirrors Temporal schedule state for recovery.",
    )
    filter_error = serializers.CharField(
        source="sweep_state.filter_error",
        read_only=True,
        allow_null=True,
        style={"base_template": "textarea.html"},
        help_text=(
            "Why the scanner's recording filter cannot run, from the last sweep or estimate that tried it. "
            "Cleared when the filter changes or a sweep runs it."
        ),
    )
    created_by = UserBasicSerializer(
        read_only=True,
        allow_null=True,
        help_text="User who created the scanner.",
    )

    class Meta:
        model = ReplayScanner
        fields = [
            "id",
            "name",
            "description",
            "tags",
            "scanner_type",
            "goal",
            "creation_method",
            "entry_point",
            "take_over_as_creator",
            "scanner_config",
            "prompt_question",
            "query",
            "sampling_rate",
            "credit_limit",
            "free_only",
            "provider",
            "model",
            "enabled",
            "emits_signals",
            "experiment_targeting",
            "scope",
            "scope_summary",
            "scanner_version",
            "estimated_monthly_observations",
            "estimated_at",
            "credits_per_observation",
            "estimated_monthly_credits",
            "credits_this_month",
            "observations_this_month",
            "credits_used_against_limit",
            "limit_from_free_credits",
            "limit_reached",
            "sweep_throttle_factor",
            "sweep_interval_minutes",
            "status",
            "status_reason",
            "dashboard_id",
            "dashboard_suggested",
            "last_swept_at",
            "filter_error",
            "disabled_reason",
            "created_at",
            "created_by",
            "updated_at",
            "user_access_level",
        ]
        read_only_fields = [
            "id",
            "prompt_question",
            "scanner_version",
            "estimated_monthly_observations",
            "estimated_at",
            "credits_per_observation",
            "estimated_monthly_credits",
            "credits_this_month",
            "observations_this_month",
            "credits_used_against_limit",
            "limit_from_free_credits",
            "limit_reached",
            "sweep_throttle_factor",
            "sweep_interval_minutes",
            "status",
            "status_reason",
            "dashboard_id",
            "dashboard_suggested",
            "last_swept_at",
            "filter_error",
            "created_at",
            "created_by",
            "updated_at",
            "user_access_level",
        ]

    @extend_schema_field(serializers.CharField())
    def get_prompt_question(self, scanner: ReplayScanner) -> str:
        return scanner_question(scanner)

    @extend_schema_field(serializers.IntegerField())
    def get_credits_per_observation(self, scanner: ReplayScanner) -> int:
        return observation_credits_for_model(scanner.model)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_estimated_monthly_credits(self, scanner: ReplayScanner) -> int | None:
        return projected_monthly_credits(
            scanner.model, scanner.sweep_state.estimated_monthly_observations, scanner.credit_limit
        )

    def _page_scanners(self) -> list[ReplayScanner] | None:
        """The list page's scanners, or None when serializing a single scanner."""
        root = self.root
        instance = root.instance if isinstance(root, serializers.ListSerializer) else None
        return list(instance) if instance is not None else None

    def _page_scanner_ids(self, scanner: ReplayScanner) -> list[UUID]:
        page = self._page_scanners()
        return [s.id for s in page] if page is not None else [scanner.id]

    def _scanner_spend(self, scanner: ReplayScanner) -> ScannerSpend:
        # The context dict is shared across the list's children, so the page's totals are computed once.
        totals = self.context.get("_scanner_credits_used")
        if totals is None:
            totals = credits_used_by_scanner(
                self.context["get_team"]().organization_id, self._page_scanner_ids(scanner)
            )
            self.context["_scanner_credits_used"] = totals
        return totals.get(scanner.id, ScannerSpend(0, 0))

    def _scanner_budget(self, scanner: ReplayScanner) -> ScannerBudget:
        """The limit-facing figure. Separate from `_scanner_spend` on purpose: that one counts settled
        receipts only, this one also reserves in-flight observations, as the cap enforcement does."""
        budgets = self.context.get("_scanner_budgets")
        if budgets is None:
            budgets = compute_scanner_budgets(
                self.context["get_team"]().organization_id,
                self._page_scanner_ids(scanner),
                org_state=self._org_quota_state(),
            )
            self.context["_scanner_budgets"] = budgets
        # Indexed, not `.get(default)` like `_scanner_spend`: a missing entry means the page id list didn't
        # cover this scanner, and defaulting a limit figure to zero would report a blocked scanner as fine.
        # Displayed spend can safely fall back to zero; this cannot.
        try:
            return budgets[scanner.id]
        except KeyError:
            raise KeyError(
                f"Scanner {scanner.id} missing from the page's budget batch; the serializer ran outside "
                f"the list context that precomputes _page_scanner_ids"
            ) from None

    @extend_schema_field(serializers.IntegerField())
    def get_credits_this_month(self, scanner: ReplayScanner) -> int:
        return self._scanner_spend(scanner).credits

    @extend_schema_field(serializers.IntegerField())
    def get_observations_this_month(self, scanner: ReplayScanner) -> int:
        return self._scanner_spend(scanner).observations

    @extend_schema_field(serializers.IntegerField())
    def get_credits_used_against_limit(self, scanner: ReplayScanner) -> int:
        return self._scanner_budget(scanner).credits_used

    @extend_schema_field(serializers.BooleanField())
    def get_limit_from_free_credits(self, scanner: ReplayScanner) -> bool:
        return self._scanner_budget(scanner).free_credits_bound

    @extend_schema_field(serializers.IntegerField())
    def get_sweep_throttle_factor(self, scanner: ReplayScanner) -> int:
        return current_sweep_throttle_factor(
            scanner.sweep_state.fast_read_bytes_by_hour,
            scanner.sweep_state.sweep_read_bytes_by_hour,
            scanner.sweep_throttle_factor_override,
            datetime.now(UTC),
        )

    def _scanner_status(self, scanner: ReplayScanner) -> ScannerStatusResult:
        statuses = self.context.setdefault("_scanner_statuses", {})
        if scanner.id not in statuses:
            budget = self._scanner_budget(scanner)
            sweep_state = scanner.sweep_state
            # Project-wide checks are skipped for a scanner that can't scan anyway, so an off page reads nothing.
            can_scan = scanner.enabled and scanner.sampling_rate > 0
            can_read_recordings = can_scan and self._can_read_recordings()
            # Both describe the project's recordings, so a viewer who can't read recordings learns neither.
            replay_off = can_read_recordings and self.context["get_team"]().session_recording_opt_in is False
            statuses[scanner.id] = scanner_status(
                ScannerStatusInputs(
                    enabled=scanner.enabled,
                    disabled_reason=scanner.disabled_reason,
                    sampling_rate=scanner.sampling_rate,
                    limit_reached=budget.blocked,
                    stopped_by_free_credits=budget.free_credits_bound,
                    has_filter_error=bool(sweep_state.filter_error),
                    sweep_interval=self._sweep_interval(scanner),
                    sweep_pause_reason=sweep_state.sweep_pause_reason,
                    created_at=scanner.created_at,
                    last_swept_at=sweep_state.last_swept_at,
                    throttle_factor=self.get_sweep_throttle_factor(scanner),
                    updated_at=scanner.updated_at,
                    replay_off=replay_off,
                    has_recent_recordings=self._team_has_recent_recordings()
                    if can_read_recordings and not replay_off
                    else None,
                    quota_exhausted=self._org_quota_state().exhausted if can_scan else False,
                    observation_presence=self._page_observation_presence(scanner).get(scanner.id)
                    if can_read_recordings
                    else None,
                ),
                datetime.now(UTC),
            )
        return statuses[scanner.id]

    def _can_read_recordings(self) -> bool:
        if "_can_read_recordings" not in self.context:
            request = self.context.get("request")
            # No request means internal serialization with no viewer, and a key without the recordings scope is denied even when its owner is not.
            self.context["_can_read_recordings"] = request is None or (
                not scopes_caller_lacks(request, ["session_recording:read"])
                and authorization.check(
                    resource=Resource(type=ResourceType.SESSION_RECORDING, project_id=self.context["get_team"]().id),
                    action=Action.VIEW,
                )
            )
        return self.context["_can_read_recordings"]

    def _team_has_recent_recordings(self) -> bool | None:
        if "_team_has_recent_recordings" not in self.context:
            self.context["_team_has_recent_recordings"] = has_recent_recordings(self.context["get_team"]())
        return self.context["_team_has_recent_recordings"]

    def _org_quota_state(self) -> QuotaState:
        # One snapshot per request, shared by the budgets and the status, so a page reads the org's usage once.
        if "_org_quota_state" not in self.context:
            self.context["_org_quota_state"] = quota_state(self.context["get_team"]().organization_id)
        return self.context["_org_quota_state"]

    def _page_observation_presence(self, scanner: ReplayScanner) -> dict[UUID, ObservationPresence]:
        """Shared across the list's children, so the no-matches check costs one query per page."""
        presence = self.context.get("_scanner_observation_presence")
        if presence is None:
            now = datetime.now(UTC)
            page = self._page_scanners() or [scanner]
            for s in page:
                # The page's other scanners have not reached `to_representation` yet, so guard their rows here.
                load_sweep_state_or_default(s)
            ids = [
                s.id
                for s in page
                if s.enabled
                and s.sampling_rate > 0
                and no_matches_possible(s.updated_at, s.sweep_state.last_swept_at, now)
                # Without the date its version last changed, the lookup below would read an edited scanner's whole history; a never-edited one matches on its first observation.
                and (s.version_changed_at is not None or s.scanner_version == 1)
                # Its observations are filtered out below for this viewer, so any answer would read as matching nothing.
                and self._can_view_scanner_experiment(s)
            ]
            presence = {}
            if ids:
                observations = ReplayObservation.objects.filter(scanner_id=OuterRef("pk"))
                if self.user_access_control is not None:
                    # A viewer denied an experiment must not learn from its observations whether it matched.
                    observations = accessible_observations(
                        cast(UserAccessControl, self.user_access_control), scanner.team_id, observations
                    )
                rows = (
                    ReplayScanner.all_origins.filter(team_id=scanner.team_id, id__in=ids)
                    .annotate(
                        # The snapshot version is checked too, because a backfill started before an edit keeps creating observations from the old version.
                        current=Exists(
                            observations.annotate(snapshot_version=snapshot_version()).filter(
                                # Versions only increase, so this bound limits the rows read and the version check alone decides the answer.
                                created_at__gte=Coalesce(OuterRef("version_changed_at"), OuterRef("created_at")),
                                snapshot_version=OuterRef("scanner_version"),
                            )
                        ),
                        # Looked for among the newest rows only, because the access filter reads snapshots no index covers and a scanner whose history the viewer cannot see would otherwise be read in full.
                        ever=Exists(
                            observations.filter(
                                pk__in=Subquery(
                                    ReplayObservation.objects.filter(scanner_id=OuterRef(OuterRef("pk")))
                                    .order_by("-created_at")
                                    .values("pk")[:_EVER_OBSERVED_LOOKBACK_ROWS]
                                )
                            )
                        ),
                    )
                    .values_list("id", "current", "ever")
                )
                presence = {
                    scanner_id: ObservationPresence(since_current_version=current, ever=ever)
                    for scanner_id, current, ever in rows
                }
            self.context["_scanner_observation_presence"] = presence
        return presence

    @extend_schema_field(serializers.ChoiceField(choices=ScannerStatus.choices))
    def get_status(self, scanner: ReplayScanner) -> str:
        return self._scanner_status(scanner).status

    @extend_schema_field(serializers.ChoiceField(choices=ScannerStatusReason.choices, allow_null=True))
    def get_status_reason(self, scanner: ReplayScanner) -> str | None:
        return self._scanner_status(scanner).reason

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_sweep_interval_minutes(self, scanner: ReplayScanner) -> int | None:
        interval = self._sweep_interval(scanner)
        return None if interval is None else int(interval.total_seconds() // 60)

    def _sweep_interval(self, scanner: ReplayScanner) -> timedelta | None:
        if not scanner.enabled:
            return None
        return sweep_interval(
            SweepCadenceInputs(
                created_at=scanner.created_at,
                updated_at=scanner.updated_at,
                last_found_candidates_at=scanner.sweep_state.last_found_candidates_at,
                sweep_paused_until=scanner.sweep_state.sweep_paused_until,
                # The stored factor, not the live one, so the interval shown is the one the schedule runs at.
                throttle_factor=scheduled_sweep_throttle_factor(
                    scanner.sweep_state.sweep_throttle_factor, scanner.sweep_throttle_factor_override
                ),
                has_enabled_alert=scanner.id in self._page_alerting_scanner_ids(scanner),
            ),
            datetime.now(UTC),
        )

    def _page_alerting_scanner_ids(self, scanner: ReplayScanner) -> set[UUID]:
        # Shared across the list's children, so a page costs one query rather than one per scanner.
        alerting = self.context.get("_scanner_alerting_ids")
        if alerting is None:
            alerting = set(
                VisionAlertConfiguration.objects.for_team(scanner.team_id)
                .filter(scanner_id__in=self._page_scanner_ids(scanner), enabled=True)
                .values_list("scanner_id", flat=True)
            )
            self.context["_scanner_alerting_ids"] = alerting
        return alerting

    def _page_dashboard_state(self, scanner: ReplayScanner) -> tuple[dict[UUID, int], set[UUID]]:
        # Shared across the list's children, so a page costs two queries rather than two per scanner.
        state = self.context.get("_scanner_dashboard_state")
        if state is None:
            root = self.root
            page = root.instance if isinstance(root, serializers.ListSerializer) else None
            scanners = list(page) if page is not None else [scanner]
            live = live_dashboard_ids(scanner.team_id, scanners)
            ready = scanners_ready_for_dashboard(scanner.team_id, [s.id for s in scanners if s.id not in live])
            state = (live, ready)
            self.context["_scanner_dashboard_state"] = state
        return state

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_dashboard_id(self, scanner: ReplayScanner) -> int | None:
        return self._page_dashboard_state(scanner)[0].get(scanner.id)

    @extend_schema_field(serializers.BooleanField())
    def get_dashboard_suggested(self, scanner: ReplayScanner) -> bool:
        # Readiness is only computed for scanners without a live dashboard.
        return scanner.id in self._page_dashboard_state(scanner)[1]

    @extend_schema_field(serializers.BooleanField())
    def get_limit_reached(self, scanner: ReplayScanner) -> bool:
        # `blocked`, not `exhausted`: the enforcement gates admit an observation only when its full cost
        # fits, so a scanner with under one observation of headroom is already stopped. Reporting
        # `exhausted` here would tell the user a blocked scanner is fine.
        return self._scanner_budget(scanner).blocked

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # Surface the (team_id, name) uniqueness as a 400 instead of letting the DB raise 500.
        name = attrs.get("name")
        if name is not None:
            team = self.context["get_team"]()
            duplicates = ReplayScanner.objects.filter(team=team, name=name)
            if self.instance is not None:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists():
                raise serializers.ValidationError({"name": "A scanner with this name already exists in this team."})
        self._reject_scanner_type_change(attrs)
        self._check_turning_on(attrs)
        self._restore_redacted_experiment_config(attrs)
        self._validate_scanner_config(attrs)
        self._validate_experiment_scanner(attrs)
        self._drop_redacted_targeting_clear(attrs)
        self._drop_redacted_scope_clear(attrs)
        self._validate_scope(attrs)
        self._retire_the_legacy_store_behind_an_accepted_scope(attrs)
        self._refuse_legacy_shapes_under_the_flag(attrs)
        scout_caller = bool(self.context.get("scout_sandbox_caller"))
        check_scout_scanner_credit_limit(
            scout_caller,
            instance=self.instance,
            attrs=attrs,
            max_credit_limit=quota_state(self.context["get_team"]().organization_id).credit_limit
            if scout_caller
            else None,
        )
        return attrs

    def _check_turning_on(self, attrs: dict[str, Any]) -> None:
        # The sweep turns a scanner without consent or a creator with recording access straight back off.
        # Kept in attrs only when this save hands the scanner over, so `update` can act on it.
        take_over = attrs.pop("take_over_as_creator", False)
        if self.instance is None or self.instance.enabled or not attrs.get("enabled"):
            return
        require_ai_consent(self.context["get_team"]().id, "turn on a Replay Vision scanner")
        if not creator_can_scan(self.instance):
            if not take_over:
                raise serializers.ValidationError(
                    "This scanner's creator can no longer view recordings, so turning it on makes you its creator. "
                    "Confirm the take-over to turn it on.",
                    code=SCANNER_CREATOR_LOST_ACCESS_CODE,
                )
            self._check_can_take_over(self.instance)
            attrs["take_over_as_creator"] = True
        if attrs.get("free_only", self.instance.free_only) and free_credits_used_up(
            self.context["get_team"]().organization_id,
            credits_per_observation=observation_credits_for_model(attrs.get("model", self.instance.model)),
        ):
            raise serializers.ValidationError(
                {
                    "enabled": "Your free credits for this billing period are used up. "
                    'Turn off "Free credits only" to turn this scanner on.'
                },
                code=FREE_CREDITS_USED_CODE,
            )

    def _check_can_take_over(self, scanner: ReplayScanner) -> None:
        # The creator scans as themselves and manages the scanner's access, so the new one needs all of it.
        if recording_viewer_access(acting_user(self.context), scanner.team) is None:
            raise serializers.ValidationError(
                {"enabled": "You need access to session recordings to take over this scanner."}
            )
        access = cast(UserAccessControl, self.user_access_control)
        with authorization.authorization_session():
            # Max calls this serializer outside a request, so the check reuses the rules `access` already loaded.
            authorization.reuse_current_rules(access)
            can_manage_access = authorization.check(
                resource=resource_for_object(scanner),
                action=Action.MANAGE_ACCESS,
                subject=Subject(user_id=acting_user(self.context).pk),
            )
        if not can_manage_access:
            raise serializers.ValidationError(
                {"enabled": "You need permission to manage this scanner's access to take it over."}
            )
        if not can_read_targeted_experiment(access, scanner.team_id, scanner):
            raise serializers.ValidationError(
                {"enabled": "You need access to this scanner's experiment to take it over."}
            )

    def _drop_redacted_targeting_clear(self, attrs: dict[str, Any]) -> None:
        # to_representation redacts experiment_targeting to null for callers denied the experiment,
        # and the editor form writes the whole object back on save. Without this, any save by such
        # a caller would carry experiment_targeting=None and silently clear targeting they can't
        # see. Dropping the key treats it as untouched; a caller who can view the experiment can
        # still clear it explicitly.
        if (
            "experiment_targeting" in attrs
            and attrs["experiment_targeting"] is None
            and self.instance is not None
            and self.instance.experiment_targeting
            and not self._can_view_targeted_experiment(self.instance.experiment_targeting)
        ):
            attrs.pop("experiment_targeting")

    def _drop_redacted_scope_clear(self, attrs: dict[str, Any]) -> None:
        # `scope` redacts to null for a caller denied the experiment, and the editor writes the
        # whole object back on save, so without this such a save would clear a scope the caller
        # cannot see. Dropping the key treats it as untouched.
        if (
            "scope" in attrs
            and attrs["scope"] is None
            and self.instance is not None
            and isinstance(self.instance.scope, dict)
            and not self._can_view_scope(self.instance.scope)
        ):
            attrs.pop("scope")

    def _refuse_turning_on_a_scope_waiting_for_launch(self, attrs: dict[str, Any]) -> None:
        """Refuse enabling a scope-based scanner whose experiment has not launched.

        `_validate_scope` returns early when the scope is unchanged, which an enable leaves it, so
        the launch check there never runs for this edit. The experiment type refuses the same
        transition in `_validate_experiment_scanner`.
        """
        if self.instance is None or self.instance.enabled or not attrs.get("enabled"):
            return
        stored = self.instance.scope if isinstance(self.instance.scope, dict) else None
        if not stored or stored.get("kind") != ExperimentScope.kind:
            return
        # The read path redacts a scope this caller cannot view, so answering with the experiment's
        # launch status here would disclose what that redaction hides. Such a caller takes the same
        # path as a scanner with no scope.
        if not self._can_view_scope(stored):
            return
        experiment_id = stored.get("experiment_id")
        if not isinstance(experiment_id, int):
            return
        get_team = self.context.get("get_team")
        if get_team is None:  # no request context; the endpoint path always has one
            return
        from products.experiments.backend.facade.replay import experiment_status  # noqa: PLC0415

        status = experiment_status(get_team(), experiment_id=experiment_id)
        if status is not None and status.start_date is None:
            raise serializers.ValidationError(
                {"enabled": "This experiment hasn't launched. Turn the scanner on after launch."}
            )

    def _check_the_scope_is_watchable(
        self, attrs: dict[str, Any], scope: dict[str, Any], *, team: Team, experiment_id: int
    ) -> None:
        """Refuse a scope whose experiment cannot be watched, and hold the launch marker.

        A draft has no exposures to read, so a scope waiting for launch takes the checks a draft
        can answer. The rule `_validate_experiment_scanner` applies, so both stores agree.
        """
        # Deferred for the same reason as in `_validate_experiment_scanner`: the experiments replay
        # facade circles back into this package's importers.
        from products.experiments.backend.facade.replay import (  # noqa: PLC0415
            experiment_status,
            resolve_exposure_linkage,
            validate_draft_experiment_scope,
        )

        enabled = attrs.get("enabled", self.instance.enabled if self.instance is not None else True)
        status = experiment_status(team, experiment_id=experiment_id)
        waits_for_launch = (
            status is not None and status.start_date is None and not enabled and scope.get("start_on_launch") is True
        )
        # Rejects a variant the experiment's flag does not define, so an unwatchable scope cannot be stored.
        if waits_for_launch:
            validate_draft_experiment_scope(team, experiment_id=experiment_id, variants=scope.get("variants"))
            return
        resolve_exposure_linkage(team, experiment_id=experiment_id, variants=scope.get("variants"))
        if scope.get("start_on_launch"):
            # Only a draft has a launch to wait for. A stale key would turn the scanner on at a
            # later relaunch.
            attrs["scope"] = {k: v for k, v in scope.items() if k != "start_on_launch"}

    def _validate_scope(self, attrs: dict[str, Any]) -> None:
        """Access-check a written scope, and hold the keys that are fixed after creation.

        The shape is already validated by the field. This is the part that needs the team and the
        instance: whether the caller may watch that experiment, and whether this edit moves a key
        the scope model treats as immutable.
        """
        self._refuse_a_legacy_write_that_moves_the_scope(attrs)
        self._refuse_clearing_the_store_a_scope_mirrors(attrs)
        self._refuse_turning_on_a_scope_waiting_for_launch(attrs)
        if "scope" not in attrs:
            return
        if attrs["scope"] is None:
            self._refuse_clearing_a_stored_scope()
            return
        scope = attrs["scope"]
        self._refuse_a_new_scope_that_names_no_variant(scope)
        # Keeps `resolve_exposure_linkage` off the request path when nothing changed, because it
        # can run a cold exposure precompute.
        if self.instance is not None and scope == self.instance.scope:
            return
        if scope.get("kind") != ExperimentScope.kind:
            return
        get_team = self.context.get("get_team")
        if get_team is None:  # no request context; the endpoint path always has one
            return
        team = get_team()
        experiment_id = scope["experiment_id"]
        # A denied or cross-team id reads as not-found, the way validate_experiment_targeting does,
        # so a caller cannot probe for an experiment they may not see.
        if not is_experiment_accessible(self.user_access_control, team.id, experiment_id):
            raise serializers.ValidationError({"scope": "Experiment not found."})
        self._check_the_scope_is_watchable(attrs, scope, team=team, experiment_id=experiment_id)
        if self.instance is None:
            return
        stored = self.instance.scope if isinstance(self.instance.scope, dict) else None
        if stored is None:
            return
        if stored.get("kind") != scope["kind"]:
            raise serializers.ValidationError({"scope": "A scanner's scope kind is fixed after creation."})
        if stored.get("experiment_id") != experiment_id:
            raise serializers.ValidationError(
                {"scope": "A scanner's experiment is fixed after creation. Make a new scanner instead."}
            )

    def _refuse_clearing_a_stored_scope(self) -> None:
        """Hold the experiment fixed across a clear, not only across an edit.

        The immutability check below compares a written scope against the stored one, so it has
        nothing to compare after a clear. Allowing one would let two writes do what a single
        retarget cannot: `scope: null`, then a scope naming another experiment. The scanner's
        earlier observations stay, and a later per-variant readout counts them under the new
        experiment, which is the comparison the fixed-experiment rule exists to protect.

        Nothing offers clearing a scope: the editor narrows or widens one, and a scanner that
        should watch every session is a new scanner without one.
        """
        if self.instance is None or not isinstance(self.instance.scope, dict):
            return
        raise serializers.ValidationError({"scope": "A scanner's scope cannot be removed. Make a new scanner instead."})

    def _refuse_clearing_the_store_a_scope_mirrors(self, attrs: dict[str, Any]) -> None:
        """Refuse a legacy clear that would take the scope with it.

        Clearing `experiment_targeting` on a row whose scope the mirror derived from it makes
        `save()` derive None and write it, so the scope goes too. That is the same removal
        `_refuse_clearing_a_stored_scope` refuses, reached through the older store: empty it, and
        the fixed-experiment check has nothing left to compare, so the next write may name another
        experiment. The scanner's earlier observations stay, and a per-variant readout then counts
        them under the experiment they were never scanned for.
        """
        if self.instance is None or "experiment_targeting" not in attrs or attrs["experiment_targeting"]:
            return
        if not isinstance(self.instance.experiment_targeting, dict):
            return
        if not isinstance(self.instance.scope, dict):
            return
        # Only under the flag. With it off a scope cannot be written, so there is no scope edit to
        # protect and clearing the older store is the ordinary way to stop watching an experiment.
        get_team = self.context.get("get_team")
        if get_team is None or not scope_api_enabled(get_team(), acting_user(self.context)):
            return
        raise serializers.ValidationError(
            {
                "experiment_targeting": (
                    "A scanner's experiment is fixed after creation, and clearing this would remove "
                    "its scope. Make a new scanner instead."
                )
            }
        )

    def _refuse_a_new_scope_that_names_no_variant(self, scope: dict[str, Any]) -> None:
        """Keep the variant-less shape to the rows that already carry it.

        The field accepts a scope without `variants` so an editor can resend one the mirror
        derived from a legacy store that named no variant. A scope written from scratch has no
        such history, and storing one would mean the wildcard the scope model exists to replace,
        silently watching variants added to the experiment later.
        """
        if scope.get("kind") != ExperimentScope.kind or scope.get("variants"):
            return
        if self.instance is not None and scope in (self.instance.scope, self._mirrored_scope()):
            return
        raise serializers.ValidationError({"scope": {"variants": "Name every variant the scanner watches."}})

    def _retire_the_legacy_store_behind_an_accepted_scope(self, attrs: dict[str, Any]) -> None:
        """Clear the older store when the scope being written would be mirrored over.

        `save()` derives `scope` from the older stores whenever one of them holds an experiment, so
        a row whose older store is left in place would have the accepted scope replaced by the
        mirror and the request would return 200 without applying the edit. Clearing that store in
        the same save leaves the written scope as the only source.

        For the experiment type that store is `scanner_config`, which is also where
        `ExperimentScanner` reads its required `experiment_id`. Clearing it leaves a row that no
        longer builds, so a scope write against an experiment-type scanner is only safe once that
        field is optional and the scanner reads its experiment from `scope`.
        """
        scope = attrs.get("scope")
        if not scope or self.instance is None:
            return
        if scope == self._mirrored_scope():
            return
        if self.instance.experiment_targeting:
            attrs["experiment_targeting"] = None
        if self.instance.scanner_type == ScannerType.EXPERIMENT:
            # The native type keeps its experiment in `scanner_config`, where the mirror reads it.
            config = dict(attrs.get("scanner_config") or self.instance.scanner_config or {})
            if config.pop("experiment_id", None) is not None:
                config.pop("variants", None)
                attrs["scanner_config"] = config

    def _mirrored_scope(self) -> dict[str, Any] | None:
        """The scope this row's save would derive from its own older stores, or None for a create."""
        if self.instance is None:
            return None
        from products.replay_vision.backend.scope.load import derive_scope  # noqa: PLC0415

        return derive_scope(self.instance)

    def _refuse_a_legacy_write_that_moves_the_scope(self, attrs: dict[str, Any]) -> None:
        """Stop the two stores from disagreeing about which experiment a scanner watches.

        `scope` mirrors the older stores on save, so a legacy write would move a scope that this
        serializer treats as fixed, and a request carrying both would store the legacy one after
        validating the scope. Refusing the combination keeps one writer per row.
        """
        targeting = attrs.get("experiment_targeting")
        if not targeting:
            return
        scope = attrs.get("scope")
        # A read returns both fields, so the editor sends both back. Only a scope that disagrees
        # with the targeting is a second writer.
        if scope and scope != self._mirrored_scope():
            raise serializers.ValidationError(
                {"experiment_targeting": "Set either `scope` or `experiment_targeting`, not both."}
            )
        stored = self.instance.scope if self.instance is not None else None
        if not isinstance(stored, dict):
            return
        if targeting.get("experiment_id") != stored.get("experiment_id"):
            raise serializers.ValidationError(
                {"experiment_targeting": "This scanner's experiment is set by its `scope`. Edit the scope instead."}
            )

    def _refuse_legacy_shapes_under_the_flag(self, attrs: dict[str, Any]) -> None:
        """Under the flag, a scope is the only way to watch an experiment.

        Both older shapes still read, so existing scanners keep working; this refuses only new
        writes of them, which is what stops a team from creating rows the new editor cannot show.
        """
        get_team = self.context.get("get_team")
        if get_team is None:  # no request context (internal serialization); nothing to gate
            return
        instance = self.instance
        # On *change*, not presence: the editor PATCHes the whole form back, so an unchanged
        # `scanner_type` or targeting rides along on an ordinary rename. Refusing those would make
        # every scanner that already watches an experiment uneditable the moment the flag goes on.
        becomes_experiment_type = attrs.get("scanner_type") == ScannerType.EXPERIMENT and (
            instance is None or instance.scanner_type != ScannerType.EXPERIMENT
        )
        targeting = attrs.get("experiment_targeting")
        # Compare the experiment, not the blob: the field normalizes a missing `variant` to None,
        # so an unchanged resend never equals the stored value byte for byte.
        stored_experiment = (instance.experiment_targeting or {}).get("experiment_id") if instance else None
        retargets = bool(targeting) and (targeting or {}).get("experiment_id") != stored_experiment
        stored_scope = instance.scope if instance is not None and isinstance(instance.scope, dict) else None
        writes_a_scope = "scope" in attrs and attrs["scope"] is not None and attrs["scope"] != stored_scope
        if not (becomes_experiment_type or retargets or writes_a_scope):
            return
        if not scope_api_enabled(get_team(), acting_user(self.context)):
            # Off, so the API behaves as it did before this layer: the older shapes write and the
            # new one is refused, rather than letting a team store rows nothing else reads yet.
            if writes_a_scope:
                raise serializers.ValidationError({"scope": "Scopes are not enabled for this project yet."})
            return
        if becomes_experiment_type:
            raise serializers.ValidationError(
                {"scanner_type": "The experiment type is retired. Pick an answer format and set `scope` instead."}
            )
        if retargets:
            raise serializers.ValidationError(
                {"experiment_targeting": "Experiment targeting is retired. Set `scope` instead."}
            )

    def _restore_redacted_experiment_config(self, attrs: dict[str, Any]) -> None:
        """Normalize an experiment scanner's config on update, where the experiment itself is fixed.

        The experiment decides the population, the prompt, and the meaning of every observation,
        so it is as identity-defining as the scanner type: retargeting is a new scanner, not an
        edit (and per-scanner readouts would otherwise mix two populations). That also makes a
        written-back config with no experiment_id unambiguous, so the stored id is restored.
        """
        if self.instance is None or self.instance.scanner_type != ScannerType.EXPERIMENT:
            return
        config = attrs.get("scanner_config")
        if not isinstance(config, dict):
            return
        stored = self.instance.scanner_config if isinstance(self.instance.scanner_config, dict) else {}
        if stored.get("experiment_id") is None:
            return
        if not self._can_view_targeted_experiment({"experiment_id": stored["experiment_id"]}):
            # A caller denied the experiment can't write this config at all. The scan injects the
            # experiment's own description into the prompt (see resolve_experiment_variant), so a
            # prompt they wrote could instruct the model to copy that private text into output that
            # lands on the team-visible $recording_observed event. One uniform answer for every
            # write also keeps the hidden id and variants from being enumerated by probing PATCHes.
            raise serializers.ValidationError({"scanner_config": "Experiment not found in this project."})
        if config.get("experiment_id") is not None and config["experiment_id"] != stored["experiment_id"]:
            raise serializers.ValidationError(
                {
                    "scanner_config": (
                        "The experiment is fixed after creation. Create a new scanner to watch a different experiment."
                    )
                }
            )
        attrs["scanner_config"] = {**config, "experiment_id": stored["experiment_id"]}

    def _validate_experiment_scanner(self, attrs: dict[str, Any]) -> None:
        """The experiment-type checks that need a viewer or the experiments product, which the
        pydantic config validation has no access to: experiment access, and a resolvable exposed
        population (launched, person-aggregated, variants exist). A draft experiment passes only
        for a scanner saved off with `start_on_launch`, which `experiment_launch` turns on."""
        scanner_type = attrs.get("scanner_type", getattr(self.instance, "scanner_type", None))
        if scanner_type != ScannerType.EXPERIMENT:
            return
        if attrs.get("experiment_targeting"):
            raise serializers.ValidationError(
                {"experiment_targeting": "An experiment scanner keeps its experiment in scanner_config."}
            )
        # Deferred: the experiments replay facade pulls in the recordings query modules, which
        # circle back into this package's importers.
        from products.experiments.backend.facade.replay import (  # noqa: PLC0415
            experiment_status,
            resolve_exposure_linkage,
            validate_draft_experiment_scope,
        )

        team = self.context["get_team"]()
        config = attrs.get("scanner_config", getattr(self.instance, "scanner_config", None)) or {}
        enabled = attrs.get("enabled", self.instance.enabled if self.instance is not None else True)
        if (
            self.instance is not None
            and parse_experiment_config(config).experiment_scope() == self.instance.experiment_scope()
        ):
            # Unchanged scope (the restore already required experiment access on updates): the
            # linkage was checked when the scope was written. Only the launch can have moved since.
            experiment_id = config.get("experiment_id")
            turning_on = enabled and not self.instance.enabled
            writes_marker = "start_on_launch" in config and "scanner_config" in attrs
            if isinstance(experiment_id, int) and (turning_on or writes_marker):
                status = experiment_status(team, experiment_id=experiment_id)
                if turning_on and status is not None and status.start_date is None:
                    raise serializers.ValidationError(
                        {"enabled": "This experiment hasn't launched. Turn the scanner on after launch."}
                    )
                launched = status is not None and status.start_date is not None
                if "start_on_launch" in config and (turning_on or (writes_marker and launched)):
                    # A stale form can send the marker back after the launch consumed it, and the
                    # reconciler's launch catch-up would then turn the scanner on.
                    attrs["scanner_config"] = {k: v for k, v in config.items() if k != "start_on_launch"}
            return
        experiment_id = config.get("experiment_id")
        if not isinstance(experiment_id, int):
            # scanner_config_error already rejected this shape; kept as the type narrow.
            raise serializers.ValidationError({"scanner_config": "Experiment is required."})
        # Filtered by the caller's experiment access (not just the team), mirroring
        # validate_experiment_targeting: a denied or cross-team id reads as not-found.
        if not self._can_view_targeted_experiment({"experiment_id": experiment_id}):
            raise serializers.ValidationError({"scanner_config": "Experiment not found in this project."})
        status = experiment_status(team, experiment_id=experiment_id)
        waits_for_launch = (
            status is not None and status.start_date is None and not enabled and config.get("start_on_launch") is True
        )
        try:
            if waits_for_launch:
                validate_draft_experiment_scope(team, experiment_id=experiment_id, variants=config.get("variants"))
            else:
                resolve_exposure_linkage(team, experiment_id=experiment_id, variants=config.get("variants"))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"scanner_config": exc.detail}) from exc
        if not waits_for_launch and "start_on_launch" in config and "scanner_config" in attrs:
            # Only a draft has a launch to wait for. A stale key would turn the scanner on at a
            # later relaunch.
            attrs["scanner_config"] = {k: v for k, v in config.items() if k != "start_on_launch"}

    def validate_experiment_targeting(self, value: dict[str, Any] | None) -> dict[str, Any] | None:
        # The field already validated the blob's shape; this adds the access check, which needs the
        # request context the field lacks. Filtered by the caller's experiment access (not just the
        # team) so a scanner-editor can't confirm an experiment they can't view exists — a denied or
        # cross-team id reads as not-found.
        if value is None:
            return None
        if not self._can_view_targeted_experiment(value):
            raise serializers.ValidationError("Experiment not found in this project.")
        return value

    def validate_sampling_rate(self, value: float) -> float:
        # Below one modulo bucket the candidate query samples nothing — reject instead of silently scanning zero.
        if 0 < value < MIN_SAMPLING_RATE:
            raise serializers.ValidationError(
                f"Sampling rate must be 0 (paused) or at least {MIN_SAMPLING_RATE} (0.01%)."
            )
        return value

    def validate_tags(self, value: list[str]) -> list[str]:
        # The list endpoint's tags filter is comma-separated, so a comma inside a tag name
        # would make the tag impossible to filter on.
        if any("," in tag for tag in value):
            raise serializers.ValidationError("Tags cannot contain commas.")
        return value

    def _reject_scanner_type_change(self, attrs: dict[str, Any]) -> None:
        if self.instance is None or "scanner_type" not in attrs:
            return
        if attrs["scanner_type"] != self.instance.scanner_type:
            raise serializers.ValidationError(
                {"scanner_type": "Scanner type is fixed after creation. Create a new scanner to use a different type."}
            )

    def _validate_scanner_config(self, attrs: dict[str, Any]) -> None:
        # Skip when neither field is touched on PATCH — the existing combination has already been validated.
        if "scanner_config" not in attrs and "scanner_type" not in attrs:
            return
        scanner_type = attrs.get("scanner_type", getattr(self.instance, "scanner_type", None))
        scanner_config = attrs.get("scanner_config", getattr(self.instance, "scanner_config", None))
        if scanner_type is None:
            return  # Upstream `scanner_type` ChoiceField rejects this on create; PATCH with no instance is unreachable.
        message = scanner_config_error(ScannerType(scanner_type), scanner_config)
        if message is not None:
            raise serializers.ValidationError({"scanner_config": message})

    def validate_query(self, value: dict[str, Any]) -> dict[str, Any]:
        # Persist exactly what the user sent (validated), minus the date keys the schedule controls.
        query = scanner_fields._clean_query(value)
        request = self.context.get("request")
        if error := scanner_fields.query_reference_error(
            query,
            team=self.context["get_team"](),
            user_access_control=cast(UserAccessControl, self.user_access_control),
            allowed_scopes=get_authenticator_scopes(request.successful_authenticator) if request else None,
        ):
            raise serializers.ValidationError(error)
        return query

    def to_representation(self, instance: ReplayScanner) -> dict[str, Any]:
        # One scanner without its sweep-state row must not fail the whole list.
        load_sweep_state_or_default(instance)
        data = super().to_representation(instance)
        # `is not None` (not falsy) so empty-dict queries still revalidate against future schema changes.
        if data.get("query") is not None:
            try:
                RecordingsQuery.model_validate(data["query"])
            except PydanticValidationError:
                logger.exception("replay_vision.scanner.malformed_query", scanner_id=str(instance.id))
                data["query"] = None
        # Don't disclose an experiment (its id and variants) to a viewer who can't access it: a
        # scanner is viewable at a coarser grain than its targeted experiment. Mirrors the write-side
        # check in validate_experiment_targeting — a caller without experiment access sees null.
        experiment_hidden = False
        if data.get("experiment_targeting") and not self._can_view_targeted_experiment(data["experiment_targeting"]):
            experiment_hidden = True
            data["experiment_targeting"] = None
            # The query error can quote the experiment's exposure filter, so a denied caller gets the fact only.
            if data.get("filter_error"):
                data["filter_error"] = REDACTED_FILTER_ERROR
        # The experiment type keeps its scope in scanner_config; hide only the experiment keys from
        # a denied caller, so the rest of the config (prompt, length) stays readable. Writes are a
        # separate question: `_restore_redacted_experiment_config` refuses every config write from a
        # denied caller.
        if instance.scanner_type == ScannerType.EXPERIMENT and isinstance(data.get("scanner_config"), dict):
            experiment_id = data["scanner_config"].get("experiment_id")
            if experiment_id is not None and not self._can_view_targeted_experiment({"experiment_id": experiment_id}):
                experiment_hidden = True
                data["scanner_config"] = {
                    key: value
                    for key, value in data["scanner_config"].items()
                    if key not in ("experiment_id", "variants")
                }
                if data.get("filter_error"):
                    data["filter_error"] = REDACTED_FILTER_ERROR
        # Same rule for the scope column: it carries the same experiment id the older stores do.
        if isinstance(data.get("scope"), dict) and not self._can_view_scope(data["scope"]):
            experiment_hidden = True
            data["scope"] = None
            if data.get("filter_error"):
                data["filter_error"] = REDACTED_FILTER_ERROR
        # Every pause reason is hidden, because hiding only the experiment's would leave a null reason that names it.
        if experiment_hidden and (
            data.get("status") == ScannerStatus.PAUSED
            or data.get("status_reason") == ScannerStatusReason.EXPERIMENT_DELETED
        ):
            data["status_reason"] = None
        if experiment_hidden and data.get("disabled_reason") == ScannerDisabledReason.EXPERIMENT_DELETED:
            data["disabled_reason"] = None
        return data

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_scope_summary(self, instance: ReplayScanner) -> str | None:
        """One line naming what the scope watches, readable by a caller denied the experiment.

        The scope itself redacts to null for that caller, so without this the editor could not say
        why a scanner watches fewer sessions than its filters imply.

        The variant count is withheld from a denied caller. The bare fact that an experiment narrows
        the scanner is what the editor needs, and it is what `?experiment_id=` already concedes. How
        many arms that experiment has is structure the caller may not read.
        """
        scope = scope_for(instance)
        if scope is None:
            return None
        experiment_id = experiment_id_of(instance)
        if experiment_id is not None and not self._can_view_targeted_experiment({"experiment_id": experiment_id}):
            return "An experiment"
        variants = scope.settings.variants
        if not variants:
            return "An experiment"
        return f"An experiment, {len(variants)} variant{'s' if len(variants) != 1 else ''}"

    def _can_view_scanner_experiment(self, scanner: ReplayScanner) -> bool:
        experiment_id = experiment_id_of(scanner)
        return experiment_id is None or self._can_view_targeted_experiment({"experiment_id": experiment_id})

    def _can_view_scope(self, scope: dict[str, Any]) -> bool:
        if scope.get("kind") != ExperimentScope.kind:
            return True
        return self._can_view_targeted_experiment(scope)

    def _can_view_targeted_experiment(self, targeting: dict[str, Any]) -> bool:
        experiment_id = targeting.get("experiment_id")
        if experiment_id is None:
            return False
        get_team = self.context.get("get_team")
        if get_team is None:  # no request context (e.g. internal serialization); don't over-redact
            return True
        page_access = self._page_experiment_access(get_team().id)
        if experiment_id not in page_access:
            page_access[experiment_id] = is_experiment_accessible(
                self.user_access_control, get_team().id, experiment_id
            )
        return page_access[experiment_id]

    def _page_experiment_access(self, team_id: int) -> dict[int, bool]:
        """Whether the caller may view each experiment the list page targets, checked in one query.

        Shared through the context like `_scanner_spend`, so a page of experiment scanners costs one
        access check instead of one per row. Outside a list it is empty and callers check one id.
        """
        cached = self.context.get("_page_experiment_access")
        if cached is not None:
            return cached
        page_ids = {
            experiment_id
            for scanner in self._page_scanners() or ()
            if (experiment_id := experiment_id_of(scanner)) is not None
        }
        accessible = accessible_experiment_ids(self.user_access_control, team_id, page_ids) if page_ids else set()
        page_access = {experiment_id: experiment_id in accessible for experiment_id in page_ids}
        self.context["_page_experiment_access"] = page_access
        return page_access

    def create(self, validated_data: dict[str, Any]) -> ReplayScanner:
        team = self.context["get_team"]()
        user = acting_user(self.context)
        require_ai_consent(team.id, "create a Replay Vision scanner")
        # Tags become TaggedItem rows below, not a scanner column.
        tags = validated_data.pop("tags", None)
        # Telemetry only, so it must not reach the model constructor.
        creation_method = validated_data.pop("creation_method", None)
        entry_point = validated_data.pop("entry_point", None)
        # A model call, so it runs before the transaction opens.
        validated_data.update(
            question_fields_for_save(
                team_id=team.id,
                scanner_type=validated_data["scanner_type"],
                scanner_config=validated_data.get("scanner_config", {}),
            )
        )
        # One transaction so a failed tag write can't leave an untagged scanner behind. Side effects stay outside.
        with transaction.atomic():
            try:
                # last_swept_at is seeded a settle-interval back by the model default (initial_watermark) to avoid a cold start.
                scanner = ReplayScanner.objects.create(team=team, created_by=user, **validated_data)
            except IntegrityError as e:
                self._reraise_unique_name_violation(e)
            self._attempt_set_tags(tags, scanner)
        lifecycle._refresh_estimate_fail_soft(scanner)
        report_user_action(
            user,
            "replay_vision_scanner_created",
            # `creation_method` is what the person actually did, which is what says whether AI-built
            # scanners turn out better. It names the calling surface when the caller is not the app,
            # since only the UI knows how the form was filled.
            {
                **scanner_lifecycle_properties(scanner),
                "creation_method": _reported_creation_method(self.context, creation_method),
                "entry_point": _reported_entry_point(self.context, entry_point),
            },
            team=team,
            **analytics_source_kwargs(self.context),
        )
        return scanner

    def update(self, instance: ReplayScanner, validated_data: dict[str, Any]) -> ReplayScanner:
        # Tags are not a scanner column: keep them out of the before/after getattr diff below.
        # The mixin's update (reached via super()) persists them as TaggedItem rows.
        tags = validated_data.pop("tags", None)
        takes_over = validated_data.pop("take_over_as_creator", False)
        # A scanner is built once, so this says nothing about an edit. Dropped here because the UI
        # PATCHes the whole form back and would otherwise send it into the getattr diff below.
        validated_data.pop("creation_method", None)
        validated_data.pop("entry_point", None)
        # The goal records what the scanner was first built for, so an edit never rewrites it.
        validated_data.pop("goal", None)
        # Compared as tagify()d names, since that is what set_tags_on_object stores.
        tags_changed = tags is not None and {tagify(t) for t in tags} != set(
            instance.tagged_items.values_list("tag__name", flat=True)
        )
        # The UI PATCHes the whole form on save, so edits are detected by comparing values, not keys.
        before = {field: getattr(instance, field) for field in validated_data}
        was_enabled = instance.enabled
        _consume_the_launch_marker(instance, validated_data, was_enabled=was_enabled)
        if takes_over:
            # Set after `before`, so the handover is not reported as an edit.
            validated_data["created_by"] = acting_user(self.context)
        limit_changed = any(
            field in validated_data and validated_data[field] != getattr(instance, field)
            for field in ("credit_limit", "free_only")
        )
        # After `before`, so the question is not reported as an edit. A model call, so before the transaction.
        if "scanner_config" in validated_data:
            validated_data.update(
                question_fields_for_save(
                    team_id=instance.team_id,
                    scanner_type=validated_data.get("scanner_type", instance.scanner_type),
                    scanner_config=validated_data["scanner_config"],
                    current_source=instance.prompt_question_source,
                )
            )
        # One transaction so a failed tag write can't leave the columns updated with stale tags. Side effects stay outside.
        with transaction.atomic():
            try:
                scanner = super().update(instance, validated_data)
            except IntegrityError as e:
                self._reraise_unique_name_violation(e)
            # In the transaction, so a failed pause also keeps the scanner on and the person can retry.
            if was_enabled and not scanner.enabled:
                pause_scouts_for_person(
                    scanner,
                    user=acting_user(self.context),
                    authenticator=getattr(self.context.get("request"), "successful_authenticator", None),
                )
        if limit_changed:
            # A changed limit starts a fresh notification cycle: reaching the new limit is news.
            ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(limit_notified_period_start=None)
        # Model save clears `estimated_at` when volume inputs change. Re-enables only refresh inline when
        # the background refresher has fallen behind, so a stale number never enters the quota sum.
        estimated_at = scanner.sweep_state.estimated_at
        needs_refresh = estimated_at is None or (
            scanner.enabled and not was_enabled and timezone.now() - estimated_at >= ESTIMATE_STALE_AFTER
        )
        if needs_refresh:
            lifecycle._refresh_estimate_fail_soft(scanner)
        changed_fields = sorted(field for field, value in before.items() if getattr(scanner, field) != value)
        if tags_changed:
            changed_fields = sorted([*changed_fields, "tags"])
        source_kwargs = analytics_source_kwargs(self.context)
        user = acting_user(self.context)
        team = self.context["get_team"]()
        if scanner.enabled != was_enabled:
            report_user_action(
                user,
                "replay_vision_scanner_enabled" if scanner.enabled else "replay_vision_scanner_disabled",
                scanner_lifecycle_properties(scanner),
                team=team,
                **source_kwargs,
            )
        # A pure enable/disable toggle is not a config edit. A save that also flips enabled fires both events.
        if any(field not in ("enabled", "disabled_reason") for field in changed_fields):
            report_user_action(
                user,
                "replay_vision_scanner_edited",
                {
                    **scanner_lifecycle_properties(scanner),
                    "edited_fields": changed_fields,
                    # Applying a recommendation edits the scanner too, and reports itself as such.
                    "edit_source": "manual",
                },
                team=team,
                **source_kwargs,
            )
        return scanner

    @staticmethod
    def _reraise_unique_name_violation(error: IntegrityError) -> NoReturn:
        # Narrow to the unique-name constraint so other future constraints aren't mis-reported as duplicates.
        if "replay_scanner_unique_configured_team_name" in str(error):
            raise serializers.ValidationError({"name": "A scanner with this name already exists in this team."})
        raise error

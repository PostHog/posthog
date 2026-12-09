"""Request and response serializers for the scanner viewset's custom actions."""

from typing import Any

from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from posthog.api.shared import UserBasicSerializer
from posthog.models.integer_field_bounds import BIG_INTEGER_FIELD_MAX

from products.replay_vision.backend.api.schema_fields import ScannerConfigField
from products.replay_vision.backend.built_in_scans import BUILT_IN_SCANS, BuiltInScanKey
from products.replay_vision.backend.facade.contracts import MAX_SESSION_ID_LENGTH
from products.replay_vision.backend.impact import DEFAULT_IMPACT_WINDOW_DAYS
from products.replay_vision.backend.models.replay_observation import ObservationVerdict
from products.replay_vision.backend.models.replay_scanner import ScannerModel, ScannerType
from products.replay_vision.backend.scan_outcomes import ScanOutcome
from products.replay_vision.backend.scanner_config import MAX_PROMPT_LENGTH, MAX_TAG_LENGTH, scanner_config_error
from products.replay_vision.backend.scanner_query import ScannerQueryError, chosen_scope
from products.replay_vision.backend.scanning import MAX_SESSIONS_PER_SCAN

from . import scanner_fields


class ObserveRequestSerializer(serializers.Serializer):
    """Body of POST /vision/scanners/{id}/observe/."""

    session_id = serializers.CharField(
        max_length=MAX_SESSION_ID_LENGTH,
        help_text="ID of the session recording to apply the scanner to.",
    )


class ObserveResponseSerializer(serializers.Serializer):
    """Async-accepted response for POST /vision/scanners/{id}/observe/."""

    workflow_id = serializers.CharField(
        help_text=(
            "Temporal workflow id for this scanner application. Look up the resulting "
            "ReplayObservation via GET /vision/scanners/{id}/observations/?session_id=<session_id>."
        ),
    )


# One request can start at most this many scans. Bounds the fan-out of a single bulk trigger well
# under the in-flight caps; the frontend selects from one loaded page, so this is rarely the binding
# limit — the concurrency headroom usually is.


class BulkObserveRequestSerializer(serializers.Serializer):
    """Body of POST /vision/scanners/{id}/bulk_observe/."""

    session_ids = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SESSION_ID_LENGTH),
        allow_empty=False,
        max_length=MAX_SESSIONS_PER_SCAN,
        help_text=(
            f"Session recording IDs to scan on demand, at most {MAX_SESSIONS_PER_SCAN} per request. "
            "Scans start until the in-flight limit or monthly credit quota is reached; the rest are "
            "reported as skipped rather than failing the whole batch. Already-running sessions are a no-op."
        ),
    )


class BulkObserveResultSerializer(serializers.Serializer):
    """Per-session outcome of a bulk scan trigger."""

    session_id = serializers.CharField(help_text="The session recording this outcome is for.")
    # Named scan_outcome (not outcome) so its generated enum doesn't collide with other products'
    # `outcome` enums — a bare `outcome` ChoiceField forces the shared OutcomeEnum to be renamed.
    scan_outcome = serializers.ChoiceField(
        choices=ScanOutcome.choices,
        help_text=(
            "'started' - a scan workflow was kicked off; 'already_running' - a scan for this session is "
            "already in flight (no-op, not recharged); 'already_scanned' - this scanner already has a "
            "finished observation for this session, so nothing was started and nothing was charged (read "
            "it back, or use the retry action to run it again); 'skipped_limit' - the in-flight cap was "
            "reached before this session; 'skipped_quota' - the org's credit quota for this period would "
            "be exceeded; 'skipped_scanner_limit' - this scanner's own credit limit would be exceeded; "
            "'failed' - the workflow failed to start."
        ),
    )


class ObserveAlreadyScannedSerializer(serializers.Serializer):
    """200 from POST /vision/scanners/{id}/observe/ - nothing started, the answer already exists."""

    observation_id = serializers.UUIDField(
        help_text=(
            "The settled observation this scanner already has for the session. Nothing was started and "
            "nothing was charged; read it from /vision/scanners/{id}/observations/, or use the retry "
            "action on it to scan the session again."
        ),
    )


class BulkObserveResponseSerializer(serializers.Serializer):
    """Result of POST /vision/scanners/{id}/bulk_observe/ — partial success by design."""

    started = serializers.IntegerField(help_text="How many new scans were started.")
    results = BulkObserveResultSerializer(
        many=True,
        help_text="Per-session outcomes, in request order (deduplicated).",
    )


class InlineScanConfigSerializer(serializers.Serializer):
    """A question asked inline, without saving a scanner first."""

    built_in = serializers.ChoiceField(
        choices=BuiltInScanKey.choices,
        required=False,
        help_text=(
            "Run a scan PostHog defines instead of your own prompt. `summarize_recording` is the AI summary the "
            "Summarize button in the replay player runs, so its results are shared with that button. Leave out "
            "`prompt`, `scanner_type` and `scanner_config` when this is set."
        ),
    )
    prompt = serializers.CharField(
        max_length=MAX_PROMPT_LENGTH,
        required=False,
        help_text=(
            "What to look for in these sessions, in plain language. The same instruction a saved scanner carries. "
            "Required unless `built_in` is set."
        ),
    )
    scanner_type = serializers.ChoiceField(
        choices=ScannerType.choices,
        required=False,
        help_text=(
            "What the scan produces. Defaults to monitor, an open-ended observation against the prompt. "
            "Use `summarizer` for a summary in your own words; use `built_in: summarize_recording` for the "
            "Summarize button's summary. An inline scan is keyed by its whole config, so asking the same "
            "question again reuses its answers."
        ),
    )
    scanner_config = serializers.JSONField(
        required=False,
        help_text=(
            "Type-specific configuration beyond the prompt: `tags` for a classifier, `scale` for a scorer, "
            "optional `length` for a summarizer. Omit it for a monitor. `prompt` belongs in the `prompt` "
            "field and is rejected here."
        ),
    )
    model = serializers.ChoiceField(
        choices=ScannerModel.choices,
        required=False,
        default=ScannerModel.GEMINI_3_FLASH_PREVIEW,
        help_text="Model to scan with. Determines what each observation costs in credits.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if (built_in := attrs.pop("built_in", None)) is not None:
            if given := sorted({"prompt", "scanner_type", "scanner_config"} & attrs.keys()):
                raise serializers.ValidationError(
                    {"built_in": f"A built-in scan defines its own {', '.join(given)}, so leave those fields out."}
                )
            scan = BUILT_IN_SCANS[built_in]
            return {
                **attrs,
                "prompt": scan.prompt,
                "scanner_type": scan.scanner_type,
                "scanner_config": scan.scanner_config(),
            }
        if not attrs.get("prompt"):
            raise serializers.ValidationError({"prompt": "Set a prompt, or a built-in scan."})
        attrs.setdefault("scanner_type", ScannerType.MONITOR)
        config = attrs.setdefault("scanner_config", {})
        if attrs["scanner_type"] == ScannerType.EXPERIMENT:
            # Inline scans skip the saved-scanner path that access-checks the experiment and, for
            # now, the workflow step that attributes a session's variant. Until those run for
            # inline scans, the type would scan without its experiment context.
            raise serializers.ValidationError(
                {"scanner_type": "Experiment scanners can't run as inline scans. Create the scanner instead."}
            )
        if not isinstance(config, dict):
            raise serializers.ValidationError({"scanner_config": "Scanner configuration must be a JSON object."})
        if "prompt" in config:
            raise serializers.ValidationError({"scanner_config": "Set the prompt in `prompt`, not here."})
        # One config from here on, validated exactly like a saved scanner's. The key covers it whole.
        merged = {**config, "prompt": attrs["prompt"]}
        message = scanner_config_error(ScannerType(attrs["scanner_type"]), merged)
        if message is not None:
            raise serializers.ValidationError({"scanner_config": message})
        attrs["scanner_config"] = merged
        return attrs


class InlineScanRequestSerializer(InlineScanConfigSerializer):
    """Body of POST /vision/scanners/inline_scan/ - a prompt or built-in scan plus the sessions to point it at."""

    session_ids = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SESSION_ID_LENGTH),
        allow_empty=False,
        max_length=MAX_SESSIONS_PER_SCAN,
        help_text=(
            f"Session recording IDs to scan, at most {MAX_SESSIONS_PER_SCAN} per request. Scans start "
            "until the in-flight limit or monthly credit quota is reached; the rest are reported as "
            "skipped rather than failing the whole batch."
        ),
    )


class InlineScanResponseSerializer(BulkObserveResponseSerializer):
    """`bulk_observe`'s partial-success shape plus the id to read the results back through."""

    scan_id = serializers.UUIDField(
        allow_null=True,
        help_text=(
            "Read results from `/vision/scanners/{scan_id}/observations/`. Stable for a given prompt and "
            "model, so asking the same question again returns the same id. Null when nothing was started "
            "and nothing existed to read, which happens when the quota is already used up."
        ),
    )


class EstimateExperimentScopeSerializer(serializers.Serializer):
    experiment_id = serializers.IntegerField(min_value=1, help_text="The experiment an experiment scanner watches.")
    variants = serializers.ListField(
        child=serializers.CharField(max_length=400),
        required=False,
        allow_null=True,
        default=None,
        min_length=1,
        help_text="The variant keys it watches. Null or omitted means every variant.",
    )


class EstimateRequestSerializer(serializers.Serializer):
    """Body of POST /vision/scanners/estimate/ — a proposed, unsaved scanner config."""

    query = scanner_fields.RecordingsQueryField(
        required=False,
        help_text=(
            "Proposed `RecordingsQuery` for the candidate filter. `date_from`/`date_to` are "
            "ignored — the estimate scans a recent window (`window_days` in the response) and "
            "scales it to 30 days. Omit to estimate against all recordings."
        ),
    )
    sampling_rate = serializers.FloatField(
        required=False,
        default=1.0,
        min_value=0.0,
        max_value=1.0,
        help_text="0..1 downsample applied to matched sessions. Defaults to 1.0 (no downsampling).",
    )
    scanner_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "The scanner being edited, excluded from `other_enabled_scanners_monthly_credits` so its stored estimate "
            "isn't double-counted in the forecast. Omit (or null) when estimating a brand-new scanner."
        ),
    )
    model = serializers.ChoiceField(
        choices=ScannerModel.choices,
        required=False,
        default=ScannerModel.GEMINI_3_FLASH_PREVIEW,
        help_text="Proposed model; determines `credits_per_observation` in the response.",
    )

    experiment_targeting = scanner_fields.ScannerExperimentTargetingField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Proposed experiment targeting, merged into the query as its exposure filter the same "
            "way a saved scanner derives it. The estimate then runs as the requesting user."
        ),
    )
    experiment = EstimateExperimentScopeSerializer(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "For an experiment scanner: the `experiment_id` and `variants` it will keep in its config, merged "
            "into the query as its exposure filter so the estimate counts only exposed sessions. Not "
            "combined with `experiment_targeting`."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("experiment") and attrs.get("experiment_targeting"):
            raise serializers.ValidationError({"experiment": "Pass `experiment` or `experiment_targeting`, not both."})
        return attrs

    def validate_query(self, value: dict[str, Any]) -> dict[str, Any]:
        return scanner_fields._clean_query(value)


class ScannerTypeStatsSerializer(serializers.Serializer):
    """Per-scanner-type count of enabled vs total scanners."""

    enabled = serializers.IntegerField(help_text="Number of enabled scanners of this type.")
    total = serializers.IntegerField(help_text="Number of scanners of this type (enabled + disabled).")


class ScannerStatsByTypeSerializer(serializers.Serializer):
    """One `ScannerTypeStats` per scanner type — explicit fields give callers a typed shape, not `Record<string, …>`."""

    monitor = ScannerTypeStatsSerializer()
    classifier = ScannerTypeStatsSerializer()
    scorer = ScannerTypeStatsSerializer()
    summarizer = ScannerTypeStatsSerializer()
    experiment = ScannerTypeStatsSerializer()


class ScannerStatsResponseSerializer(serializers.Serializer):
    """Team-wide scanner counts independent of any list-filter state."""

    total = serializers.IntegerField(help_text="Total scanners on the team.")
    enabled = serializers.IntegerField(help_text="Number of enabled scanners on the team.")
    by_type = ScannerStatsByTypeSerializer(
        help_text="Per-scanner-type breakdown (monitor / classifier / scorer / summarizer / experiment)."
    )


class ScannerCreatorsResponseSerializer(serializers.Serializer):
    """Distinct creators across all scanners on the team — feeds the `Created by` filter dropdown."""

    creators = UserBasicSerializer(
        many=True,
        help_text=(
            "Users who created at least one scanner on this team. Returned regardless of pagination state "
            "so the dropdown stays stable across pages."
        ),
    )


class EstimateResponseSerializer(serializers.Serializer):
    """Forward-looking volume and credit-cost estimate for a proposed scanner."""

    matched_sessions_in_window = serializers.IntegerField(
        help_text=(
            "Distinct sessions matching the query within the scanned window (`window_days`), before random sampling."
        ),
    )
    window_days = serializers.IntegerField(
        help_text=(
            "Days of recordings the estimate scanned before scaling to 30. Up to a week (shorter when the query's "
            "operand rules out sampling); smaller when the team has fewer days of recordings."
        ),
    )
    estimated_observations_per_month = serializers.IntegerField(
        help_text=(
            "Projected monthly observations: matched sessions scaled from `window_days` to 30 days, "
            "times sampling_rate."
        ),
    )
    credits_per_observation = serializers.IntegerField(
        help_text="Credits one observation costs at the proposed `model` (1 credit = $0.01).",
    )
    estimated_credits_per_month = serializers.IntegerField(
        help_text="`estimated_observations_per_month` priced at `credits_per_observation`.",
    )
    other_enabled_scanners_monthly_credits = serializers.IntegerField(
        help_text=(
            "Credit-weighted projected monthly spend of the org's other enabled scanners (excluding `scanner_id`), "
            "from their cached estimates. Read from the same snapshot as this estimate so the forecast can't "
            "double-count the edited scanner."
        ),
    )
    active_backfill_credits = serializers.IntegerField(
        help_text=(
            "Committed-but-unspent credits of the org's active backfills, the same figure the quota snapshot's "
            "projection carries. A one-off charge rather than a monthly rate, so the forecast shows it as its own "
            "segment instead of adding it to a per-month total."
        ),
    )
    free_only_monthly_credits_left = serializers.IntegerField(
        help_text=(
            "The monthly credit rate the organization's free credits still cover for one more free-only scanner, "
            "after the other free-only scanners and backfills. The forecast caps a free-only scanner at this rate, "
            "because free-only scanners share one pool."
        ),
    )
    sampling_rate = serializers.FloatField(
        help_text="Sampling rate applied to the projection. Echoed from the request.",
    )


class DraftScannerRequestSerializer(serializers.Serializer):
    """Body of POST /vision/scanners/draft/ — the user's goal, stated in their own words."""

    goal = serializers.CharField(
        max_length=2000,
        help_text="What the user wants to accomplish, e.g. 'find out where users get stuck during onboarding'.",
    )
    monthly_credit_budget = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=100_000_000,
        help_text=(
            "Credits a month to spend (1 credit = $0.01). The draft picks the `model`, then solves "
            "`sampling_rate` so the projected spend lands on this number, and sets "
            "`credit_limit` to it as a hard cap. Ask the person for it rather than guessing. "
            "Required unless `free_only` is true, and not allowed with it."
        ),
    )
    free_only = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Draft a scanner that runs only on the organization's free monthly credits, so it never adds "
            "to the bill and stops when they run out. The draft is sized to those free credits and comes "
            "back with `free_only` true and no `credit_limit`. Use instead of `monthly_credit_budget`."
        ),
    )
    experiment_id = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=BIG_INTEGER_FIELD_MAX,
        help_text=(
            "A launched experiment the person picked for the scanner to watch. "
            "The draft is then an `experiment` scanner on it."
        ),
    )
    query = scanner_fields.RecordingsQueryField(
        required=False,
        help_text=(
            "A `RecordingsQuery` the person already chose, as the replay list holds it. The draft starts from "
            "it and never removes or widens it. When the goal asks for narrower recordings, the draft can AND "
            "its own page, event, action or cohort filters onto it. It keeps them only when the combined "
            "filter still matches recent recordings, returns them in `query_additions`, and sizes the "
            "sampling rate against the combined `query`. `experiment_exposure` becomes the scanner's "
            "experiment and variants, which the draft keeps as they are. `date_from`/`date_to` are dropped, "
            "because a scanner's schedule owns time. `comment_text`, `hide_viewed_recordings` and in-session "
            "exposure are refused, because a scanner cannot apply them. A query with no filters starts from "
            "every new recording. Omit to let the draft pick the sessions."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        has_budget = attrs.get("monthly_credit_budget") is not None
        if attrs["free_only"] == has_budget:
            raise ValidationError(
                {"monthly_credit_budget": "Set either a monthly credit budget or free_only, but not both."}
            )
        if "query" in attrs:
            try:
                scope = chosen_scope(attrs["query"], experiment_id=attrs.get("experiment_id"))
            except ScannerQueryError as error:
                raise ValidationError({error.field: str(error)})
            attrs["chosen_scope"] = scope
            attrs["experiment_id"] = scope.experiment_id
        return attrs


class DraftScannerResponseSerializer(serializers.Serializer):
    """An AI-drafted scanner configuration, ready to seed the creation wizard. Nothing is persisted."""

    name = serializers.CharField(help_text="Drafted scanner name.")
    description = serializers.CharField(help_text="Drafted one-sentence description.")
    scanner_type = serializers.ChoiceField(
        choices=ScannerType.choices, help_text="The scanner type the draft picked for the goal."
    )
    scanner_config = ScannerConfigField(
        help_text="Type-specific config for the drafted `scanner_type`; always includes `prompt`."
    )
    rationale = serializers.CharField(
        allow_blank=True,
        help_text="Why the draft picked this scanner type and configuration, addressed to the user.",
    )
    query = scanner_fields.RecordingsQueryField(
        allow_null=True,
        help_text=(
            "`RecordingsQuery` narrowing which sessions get scanned; null when the draft targets every session."
        ),
    )
    query_additions = scanner_fields.RecordingsQueryField(
        allow_null=True,
        help_text=(
            "When the request passed a `query`: the filters the draft ANDed onto it, which `query` already "
            "includes. Show them to the person as added by AI. Null when nothing was added or no `query` "
            "was passed."
        ),
    )
    sampling_rate = serializers.FloatField(
        allow_null=True,
        help_text=(
            "The random sampling rate solved from `monthly_credit_budget`, 0..1. "
            "1.0 when the budget covers every matching recording. Floored at the minimum rate, so a "
            "budget below that floor keeps the minimum. Null when the costing estimate failed, in which "
            "case the wizard keeps its defaults."
        ),
    )
    model = serializers.ChoiceField(
        choices=ScannerModel.choices,
        allow_null=True,
        help_text=("The observation model the draft chose for the goal, by how much judgment it needs."),
    )
    credit_limit = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "The monthly credit cap, set to `monthly_credit_budget` so a mis-estimate stops the "
            "scanner at the credits the user agreed to. Null for a free-only draft."
        ),
    )
    free_only = serializers.BooleanField(
        help_text="Whether the draft runs only on the organization's free monthly credits. Pass it on to create."
    )
    scope = scanner_fields.ScannerScopeField(
        allow_null=True,
        help_text=(
            "The experiment the draft watches, to pass on to create. Null when the draft watches "
            "every session the filters match, and on a project without `vision-scanner-scope`, "
            "where a drafted experiment stays in the experiment type's `scanner_config` instead."
        ),
    )
    estimated_monthly_observations = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Recordings a month the drafted scanner is projected to watch under "
            "the solved rate. Its credit cost lands at or under `monthly_credit_budget`, except when "
            "the budget is below what the minimum sampling rate can reach, where this is the floor and "
            "exceeds the budget. Null whenever `sampling_rate` is."
        ),
    )


class ScannerImpactSerializer(serializers.Serializer):
    """Who this scanner's findings affected in the window; counted from observations, not estimated."""

    affected_sessions = serializers.IntegerField(
        read_only=True,
        help_text=(
            "Distinct sessions with an affected observation in the window. For monitors only observations with "
            "the requested verdict count (yes by default); for other scanner types every succeeded observation counts."
        ),
    )
    affected_users = serializers.IntegerField(
        read_only=True,
        help_text=(
            "Distinct users behind the affected sessions, by distinct ID. May include anonymous "
            "device IDs when the recorded sessions were not identified."
        ),
    )
    sessions_without_user = serializers.IntegerField(
        read_only=True,
        help_text="Affected sessions whose recording carried no distinct ID at all.",
    )
    window_days = serializers.IntegerField(
        read_only=True,
        help_text="Trailing window the counts cover, in days.",
    )


class _ImpactQualifiersSerializer(serializers.Serializer):
    """Shared impact parameters. Monitors take an optional `verdict`; classifiers require `tag`; scorers require a score bound."""

    window_days = serializers.IntegerField(
        required=False,
        default=DEFAULT_IMPACT_WINDOW_DAYS,
        min_value=1,
        max_value=90,
        help_text="Trailing window of observations to count. Defaults to 30 days.",
    )
    verdict = serializers.ChoiceField(
        choices=ObservationVerdict.choices,
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Monitor scanners only: count sessions with this verdict. Defaults to `yes`. "
            "Not applicable to other scanner types."
        ),
    )
    tag = serializers.CharField(
        required=False,
        allow_null=True,
        default=None,
        max_length=MAX_TAG_LENGTH,
        help_text=(
            "Classifier scanners only, required for them: count sessions carrying this tag "
            "(fixed or freeform). Not applicable to other scanner types."
        ),
    )
    min_score = serializers.FloatField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Scorer scanners only: count sessions scoring at or above this value. Scorers require "
            "`min_score` and/or `max_score`. Not applicable to other scanner types."
        ),
    )
    max_score = serializers.FloatField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Scorer scanners only: count sessions scoring at or below this value.",
    )


class ScannerImpactQuerySerializer(_ImpactQualifiersSerializer):
    """Query parameters of GET /vision/scanners/:id/impact/."""


class AffectedCohortRequestSerializer(_ImpactQualifiersSerializer):
    """Body of POST /vision/scanners/:id/affected_cohort/. Same qualifiers as the impact GET."""


class AffectedCohortResponseSerializer(serializers.Serializer):
    """The static cohort created from the scanner's affected users."""

    cohort_id = serializers.IntegerField(
        read_only=True,
        help_text="ID of the created static cohort; usable anywhere cohorts are (funnels, surveys, experiments).",
    )
    name = serializers.CharField(
        read_only=True,
        help_text="Generated cohort name, stamped with the creation date since the snapshot doesn't live-update.",
    )
    users_in_cohort = serializers.IntegerField(
        read_only=True,
        help_text=(
            "Persons actually in the created cohort. Can be lower than `affected_users`: matched "
            "distinct IDs without a person profile are dropped, and merged persons deduplicate."
        ),
    )
    window_days = serializers.IntegerField(
        read_only=True,
        help_text="Trailing window the cohort was drawn from, in days.",
    )


# The lists only feed a menu of links; the counts beside them stay exact.
MAX_SELF_DRIVING_LINKS = 20


class SelfDrivingReportSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Signal report ID, for linking to it in the inbox.")
    title = serializers.CharField(allow_null=True, help_text="Report title. Null until the report is summarized.")
    status = serializers.CharField(help_text="The report's inbox status.")


class SelfDrivingPullRequestSerializer(serializers.Serializer):
    url = serializers.CharField(help_text="URL of the implementation pull request.")
    merged = serializers.BooleanField(help_text="Whether the pull request has merged.")


class ScannerDashboardResponseSerializer(serializers.Serializer):
    dashboard_id = serializers.IntegerField(help_text="Id of the scanner's dashboard.")
    name = serializers.CharField(help_text="Name of the dashboard.")
    created = serializers.BooleanField(
        help_text="True when this call created the dashboard. False when the scanner already had one, which is returned instead."
    )


class ScannerSelfDrivingStatsSerializer(serializers.Serializer):
    """Response of GET /vision/scanners/:id/self_driving_stats/."""

    signals_emitted = serializers.IntegerField(
        help_text="Signals this scanner has pushed into the Signals inbox, all time."
    )
    reports_contributed = serializers.IntegerField(
        help_text=(
            "Signal reports that include at least one of this scanner's signals. Reports usually "
            "aggregate signals from several sources, so this counts contributions, not sole causes."
        )
    )
    prs_opened = serializers.IntegerField(help_text="Implementation PRs opened by self-driving on those reports.")
    prs_merged = serializers.IntegerField(help_text="Of the opened PRs, how many have merged.")
    reports = SelfDrivingReportSerializer(
        many=True, help_text=f"The newest reports counted in `reports_contributed`, at most {MAX_SELF_DRIVING_LINKS}."
    )
    pull_requests = SelfDrivingPullRequestSerializer(
        many=True, help_text=f"The newest PRs counted in `prs_opened`, at most {MAX_SELF_DRIVING_LINKS}."
    )

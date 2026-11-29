"""Request and response serializers for the scanner viewset's custom actions."""

from typing import Any

from django.db import models

from rest_framework import serializers

from products.replay_vision.backend.built_in_scans import BUILT_IN_SCANS, BuiltInScanKey
from products.replay_vision.backend.models.replay_scanner import ScannerModel, ScannerType
from products.replay_vision.backend.scanner_config import MAX_PROMPT_LENGTH, scanner_config_error
from products.replay_vision.backend.scanning import MAX_SESSIONS_PER_SCAN
from products.replay_vision.backend.session_limits import MAX_SESSION_ID_LENGTH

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


class ScanOutcome(models.TextChoices):
    STARTED = "started", "Started"
    ALREADY_RUNNING = "already_running", "Already running"
    ALREADY_SCANNED = "already_scanned", "Already scanned"
    SKIPPED_LIMIT = "skipped_limit", "Skipped, in-flight limit reached"
    SKIPPED_QUOTA = "skipped_quota", "Skipped, the org's credit quota for this period was reached"
    SKIPPED_SCANNER_LIMIT = "skipped_scanner_limit", "Skipped, scanner's own credit limit reached"
    FAILED = "failed", "Failed to start"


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

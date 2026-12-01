from typing import Any, cast

from django.db import models, transaction
from django.db.models.fields.reverse_related import ForeignObjectRel

from posthog.models.scoping.root_mixin import TeamScopedRootMixin

from products.replay_vision.backend.models.replay_scanner import ReplayScanner, SweepPauseReason, initial_watermark

# What the system writes about a scanner and no person edits. The scanner table still has columns by these names, which nothing reads or writes.
SWEEP_STATE_FIELDS = (
    "last_swept_at",
    "last_seen_session_id",
    "deep_swept_through",
    "deep_seen_session_id",
    "deep_attempted_at",
    "primed_at",
    "sweep_read_bytes_by_hour",
    "fast_read_bytes_by_hour",
    "deep_read_bytes_by_hour",
    "sweep_throttle_factor",
    "last_found_candidates_at",
    "sweep_paused_until",
    "sweep_pause_reason",
    "estimated_monthly_observations",
    "estimated_at",
    "estimate_attempted_at",
    "filter_error",
    "filter_error_at",
    "limit_notified_period_start",
)


class ReplayScannerSweepState(TeamScopedRootMixin):
    """What the sweep, the read meter and the estimate refresher record about one scanner."""

    # No DB constraint: adding one locks the scanner table, which every sweep tick writes. Django still cascades the delete.
    scanner = models.OneToOneField(
        "replay_vision.ReplayScanner",
        on_delete=models.CASCADE,
        primary_key=True,
        db_constraint=False,
        related_name="sweep_state",
    )
    # No DB constraint: adding one locks posthog_team, a hot table. Django still cascades the delete.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)

    last_swept_at = models.DateTimeField(
        default=initial_watermark,
        help_text="Watermark for the scanner schedule's last fire; mirrors Temporal schedule state for recovery.",
    )
    last_seen_session_id = models.CharField(
        max_length=200,
        blank=True,
        default="",
        db_default="",
        help_text="Keyset tiebreaker; set when the last batch saturated so the next sweep resumes past session_end ties.",
    )
    deep_swept_through = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Watermark for the full-events-lookback catch-up pass; null until the first regular sweep seeds it.",
    )
    deep_seen_session_id = models.CharField(
        max_length=200,
        blank=True,
        default="",
        db_default="",
        help_text="Keyset tiebreaker paired with deep_swept_through, because a watermark moved without its tiebreaker skips every session tied at that timestamp.",
    )
    deep_attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the deep pass last started; its cadence gates on this rather than on progress, so a cut-short pass still waits out its interval.",
    )
    primed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the one-off priming pass over recent recordings ran; null until the first sweep primes the scanner.",
    )
    sweep_read_bytes_by_hour = models.JSONField(
        null=True,
        blank=True,
        help_text="Total ClickHouse read bytes per hour bucket (ISO hour -> bytes) across every pass, maintained by the read-metering workflow. Reporting only: each pass throttles on its own bucket.",
    )
    fast_read_bytes_by_hour = models.JSONField(
        null=True,
        blank=True,
        help_text="ClickHouse read bytes per hour bucket for the frequent sweep's own queries; drives its throttle, so backfill and catch-up reads do not stretch the cadence users see.",
    )
    deep_read_bytes_by_hour = models.JSONField(
        null=True,
        blank=True,
        help_text="ClickHouse read bytes per hour bucket for the deep catch-up pass only; drives its own cadence stretch independently of the frequent sweep.",
    )
    sweep_throttle_factor = models.PositiveSmallIntegerField(
        default=1,
        db_default=1,
        help_text="The frequent sweep's read-budget throttle factor as of the read meter's last run, without the override. Read by the reconciler to pick the sweep schedule's interval.",
    )
    last_found_candidates_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a sweep last found sessions to scan. Scanners that rarely find any are swept less often.",
    )
    sweep_paused_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text="The sweep schedule is removed until then, because the scanner cannot scan: credit limit reached, experiment not running, or a broken filter. Any save of the scanner clears it.",
    )
    sweep_pause_reason = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_default="",
        choices=SweepPauseReason.choices,
        help_text="Why the sweep was last paused. Kept past the pause, so the first sweep after it knows whether to skip the paused window.",
    )
    estimated_monthly_observations = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Latest projected observations/month for this scanner; enabled scanners are summed org-wide for the quota prognosis.",
    )
    estimated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the estimate was last computed. Refreshed on config saves and by the sweep when stale.",
    )
    estimate_attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When an estimate was last attempted, success or failure. Backs off the refresher on scanners whose estimate query keeps failing.",
    )
    filter_error = models.TextField(
        null=True,
        blank=True,
        help_text="Why the scanner's recording filter cannot run, from the last sweep or estimate that tried it. Cleared when the filter changes or a sweep runs it.",
    )
    filter_error_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the filter error was recorded. Sweeps skip the scanner until it is a few hours old, then try the filter again.",
    )
    limit_notified_period_start = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Billing period start this scanner was last reported as having reached its credit limit. Keeps the notification to one per period.",
    )


def load_sweep_state_or_default(scanner: ReplayScanner) -> None:
    """Give a scanner whose sweep-state row is missing an unsaved default one, so presenting it does not raise.

    For code that shows many scanners at once, where one broken row must not fail the rest. The sweep itself
    reads `scanner.sweep_state` directly and fails on a missing row, which is what makes the row get noticed.
    """
    try:
        scanner.sweep_state  # noqa: B018
    except ReplayScannerSweepState.DoesNotExist:
        relation = cast(ForeignObjectRel, ReplayScanner._meta.get_field("sweep_state"))
        relation.set_cached_value(scanner, ReplayScannerSweepState(scanner_id=scanner.pk, team_id=scanner.team_id))


def update_sweep_state_if_scanners_match(scanners: models.QuerySet[ReplayScanner], **values: Any) -> int:
    """Write sweep state for the scanners `scanners` still selects, and return how many rows were written.

    For a write that is only valid while the scanner row still matches a condition, such as an unchanged
    `scanner_version`: the condition and the write are on different tables, so one UPDATE cannot do both.
    """
    locked = scanners.order_by("pk").select_for_update(no_key=True, of=("self",))
    with transaction.atomic(using=locked.db):
        # Locked before the sweep-state rows, the order a scanner save and delete take them in, so the condition holds until the write commits.
        ids = list(locked.values_list("pk", flat=True))
        if not ids:
            return 0
        return ReplayScannerSweepState.objects.unscoped().filter(pk__in=ids).update(**values)

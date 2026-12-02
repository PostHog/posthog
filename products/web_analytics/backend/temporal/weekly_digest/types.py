import dataclasses

from posthog.temporal.common.digest import DigestBatchTotals


@dataclasses.dataclass(frozen=False)
class OrgDigestCounts:
    """`skipped_reason` is set when the org was skipped before any email attempt
    (no teams, no targeted members, etc.) — present means the org should be
    counted as skipped, not processed.
    """

    sent: int = 0
    skipped_optout: int = 0
    skipped_no_data: int = 0
    failed: int = 0
    team_count: int = 0
    teams_failed: int = 0
    teams_zero_traffic: int = 0
    teams_not_needed: int = 0
    teams_runner: int = 0
    build_duration: float = 0.0
    send_duration: float = 0.0
    skipped_reason: str | None = None


@dataclasses.dataclass(frozen=True)
class WAWeeklyDigestInput:
    dry_run: bool = False
    batch_size: int = 25
    max_concurrent: int = 4
    failure_threshold: float = 0.2
    active_since_days: int | None = 30
    org_ids: list[str] | None = None
    use_batch_path: bool = False
    fast_path_batch_size: int = 200
    parity_sample_rate: float = 0.02
    emails_per_hour: int | None = None
    use_weekly_snapshots: bool = False

    def validation_error(self) -> str | None:
        if self.emails_per_hour is not None and not (_is_number(self.emails_per_hour) and self.emails_per_hour >= 1):
            return "emails_per_hour must be at least 1, or unset to send without pacing"
        if not (_is_number(self.fast_path_batch_size) and self.fast_path_batch_size >= 1):
            return "fast_path_batch_size must be at least 1"
        if not (_is_number(self.parity_sample_rate) and 0 <= self.parity_sample_rate <= 1):
            return "parity_sample_rate must be between 0 and 1"
        return None


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


@dataclasses.dataclass
class OrgBatchPageInput:
    workflow_input: WAWeeklyDigestInput
    cursor: str | None = None
    page_size: int = 5000


@dataclasses.dataclass(frozen=True)
class DigestBatchInput:
    org_ids: list[str]
    dry_run: bool = False
    use_batch_path: bool = False
    parity_sample_rate: float = 0.02
    emails_per_hour: int | None = None
    snapshot_anchor: str | None = None


@dataclasses.dataclass(frozen=False)
class DigestBatchResult(DigestBatchTotals):
    emails_sent: int = 0
    emails_skipped_optout: int = 0
    emails_skipped_no_data: int = 0
    emails_failed: int = 0
    teams_fast_path: int = 0
    teams_runner: int = 0
    teams_zero_traffic: int = 0
    teams_not_needed: int = 0
    teams_fallback: int = 0
    parity_checked: int = 0
    parity_mismatched: int = 0
    parity_skipped: int = 0
    parity_errors: int = 0
    wall_clock_duration: float = 0.0


@dataclasses.dataclass
class SendTestDigestInput:
    """Input for the test activity.

    Two modes:
    - email only: send the user's full real digest (one email per org they're in)
    - email + team_id: preview that single team's digest as if the user were receiving it

    Bypasses notification settings and feature flags. Always enforces org membership
    and team access.
    """

    email: str
    team_id: int | None = None


WA_DIGEST_THRESHOLD_EXCEEDED_TYPE = "WADigestThresholdExceeded"
WA_DIGEST_INVALID_INPUT_TYPE = "WADigestInvalidInput"
WA_DIGEST_EMAIL_UNAVAILABLE_TYPE = "WADigestEmailUnavailable"

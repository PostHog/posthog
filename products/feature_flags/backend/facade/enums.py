"""Exported enums for feature_flags."""

from posthog.enums import LabeledIntEnum, LabeledStrEnum


class FlagEvaluationsMode(LabeledIntEnum):
    """Which table the product reads an organization's $feature_flag_called data from, and whether ingestion still
    writes it to events. On PostHog Cloud, ingestion copies every team's flag calls to flag_evaluations on every
    mode, except the teams in INGESTION_FLAG_EVALUATIONS_EXCLUDED_TEAMS.
    """

    # Every reader of $feature_flag_called reads the events table.
    EVENTS = 0, "Events"
    # These readers read flag_evaluations:
    # - The flag Usage tab, the per-project counts on a flag's Projects tab, events lists filtered to only
    #   $feature_flag_called, and the "For you today" highlights that count flag calls and experiment enrollments.
    # - A HogQL read of events that pins `event` to $feature_flag_called, pins `$feature_flag` to string keys, and
    #   starts within the FLAG_EVALUATIONS_COMPLETE_DAYS that flag_evaluations covers. Insights, SQL and the cohort
    #   batch calculation go through this swap. A default experiment exposure, which also reads $experiment_exposure,
    #   does not match it and reads events.
    # The event pickers also hide $feature_flag_called. The actions API refuses a new step on it, and the cohorts
    # API refuses a new criterion on it that the batch calculation would read from events.
    # Ingestion still writes every flag call to events, so FLAG_EVALUATIONS_READS_FORCE_EVENTS can move all of this
    # back to events.
    READ_FLAG_EVALUATIONS = 1, "Read flag evaluations"
    # As READ_FLAG_EVALUATIONS, and ingestion stops writing $feature_flag_called to events for the teams it copies to
    # flag_evaluations. INGESTION_FLAG_EVALUATIONS_ONLY_DISABLED makes ingestion treat this mode as
    # READ_FLAG_EVALUATIONS for every organization. Because events holds no new flag calls:
    # - The HogQL swap drops its date and `$feature_flag` conditions. A HogQL read of only flag calls that cannot
    #   swap raises a QueryError instead of reading events.
    # - HogQL reads the flag calls of a query that mixes them with other events from events and flag_evaluations
    #   together. FLAG_EVALUATIONS_UNION_DISABLED makes those queries read events only.
    # - The cohorts API also refuses a new flag-call criterion on a realtime cohort.
    # - Flags keep no `last_called_at` unless FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE is "flag_evaluations".
    # With `keep_writing_flag_calls_to_events` on the organization's row, ingestion keeps writing every flag call to
    # events. Every HogQL read still behaves as above, so the mode can be validated while events stays a complete copy.
    # The facts above that depend on events lacking the calls do not hold then, and
    # FLAG_EVALUATIONS_READS_FORCE_EVENTS moves the organization back to events.
    FLAG_EVALUATIONS_ONLY = 2, "Flag evaluations only"


# The activity log trigger `job_type` of a flag save that a scheduled change applies.
SCHEDULED_CHANGE_JOB_TYPE = "scheduled_change"

# The activity log trigger `job_type` of a flag save that restores a past version. Its `payload` carries
# `restored_from_version`, the version the flag was set back to.
VERSION_RESTORE_JOB_TYPE = "version_restore"


class FeatureFlagReplicatedPart(LabeledStrEnum):
    """A part of a flag that its replicas can keep in sync with the source, or keep per project."""

    CONDITIONS = "conditions", "Release conditions"
    PAYLOADS = "payloads", "Payloads"


class FlagWindowVerdict(LabeledStrEnum):
    """The flag rollback scout's verdict on a suspicious observation window."""

    # The errors come from the edit, so the scout would report it.
    REPORT = "report", "Report"
    DISMISS = "dismiss", "Dismiss"


class FlagWindowReversibility(LabeledStrEnum):
    REVERSIBLE = "reversible", "Reversible"
    IRREVERSIBLE = "irreversible", "Irreversible"
    # No code search, no usage of the key found, or not enough confidence. The scout treats it as irreversible.
    UNKNOWN = "unknown", "Unknown"

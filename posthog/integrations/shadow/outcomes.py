from enum import StrEnum


class ShadowOutcome(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"
    MISSING_IN_SERVICE = "missing_in_service"
    EXTRA_IN_SERVICE = "extra_in_service"
    SERVICE_BEHIND = "service_behind"
    SERVICE_AHEAD = "service_ahead"
    UNREADABLE = "unreadable"
    EXCLUDED_LOSSY_NUMBER = "excluded_lossy_number"
    FORBIDDEN = "forbidden"
    UNAVAILABLE = "unavailable"
    DUAL_WRITE_OFF = "dual_write_off"
    SKIPPED_LARGE = "skipped_large"
    SKIPPED_BUDGET = "skipped_budget"
    DROPPED_QUEUE_FULL = "dropped_queue_full"
    ERROR = "error"

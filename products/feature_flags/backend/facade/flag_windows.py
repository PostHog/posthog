"""The contracts of the suspicious flag observation windows, which the flag rollback scout judges."""

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from posthog.dataclasses import frozen

from products.feature_flags.backend.facade.enums import FlagWindowReversibility, FlagWindowVerdict


class FlagWindowNotFound(Exception):
    pass


class FlagWindowNotSuspicious(Exception):
    pass


@frozen
class FlagWindow:
    id: uuid.UUID
    flag_id: int
    flag_key: str
    activity_log_id: uuid.UUID
    edited_at: datetime
    suspicious_at: datetime | None
    score: float | None
    # The fields of the flag that decide who gets which value, before and after the edit.
    config_before: Mapping[str, Any]
    config_after: Mapping[str, Any]


@frozen
class FlagWindowVerdictInput:
    verdict: FlagWindowVerdict
    reason: str
    reversibility: FlagWindowReversibility
    reversibility_reason: str
    analyzed_commit: str | None

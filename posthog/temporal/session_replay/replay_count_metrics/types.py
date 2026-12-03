from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ReplayCountMetricsInput:
    scheduled_hour: datetime | None = None

"""Which logs alerts count PostHog pipeline logs, which property access rules hide from some members."""

from collections.abc import Mapping
from typing import Any

from posthog.hogql.database.schema.logs import PIPELINE_LOG_SERVICE_NAMES


def reads_pipeline_logs(filters: Mapping[str, Any]) -> bool:
    services = set(filters.get("serviceNames") or [])
    return not services or bool(services & PIPELINE_LOG_SERVICE_NAMES)

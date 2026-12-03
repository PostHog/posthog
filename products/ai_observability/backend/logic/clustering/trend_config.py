from uuid import UUID

from django.conf import settings

import posthoganalytics

PILOT_FLAG = "ai-observability-generation-trends"


def enabled_jobs() -> set[tuple[int, UUID]]:
    flag = posthoganalytics.get_feature_flag_result(
        PILOT_FLAG, "generation-trend-scheduler", send_feature_flag_events=False
    )
    if not flag or not flag.enabled or not isinstance(flag.payload, dict):
        return set()
    entries = flag.payload.get(settings.CLOUD_DEPLOYMENT or "DEV", {})
    if not isinstance(entries, dict):
        return set()
    targets = set()
    for team, jobs in entries.items():
        if isinstance(team, str) and team.isdecimal() and isinstance(jobs, list):
            for job in jobs:
                if isinstance(job, str):
                    try:
                        targets.add((int(team), UUID(job)))
                    except ValueError:
                        continue
    return targets


def history_scope(job_scope: str) -> str:
    return f"bertrend-0.4.28-v1:{job_scope}"

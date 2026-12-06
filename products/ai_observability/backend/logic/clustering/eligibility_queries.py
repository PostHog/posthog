from threading import RLock

import posthoganalytics
from cachetools import TTLCache, cached

from ...models.clustering_config import ClusteringConfig

_skip_list_cache: TTLCache[tuple, frozenset[int]] = TTLCache(maxsize=1, ttl=30)


@cached(_skip_list_cache, lock=RLock())
def _skipped_clustering_team_ids() -> frozenset[int]:
    payload = posthoganalytics.get_feature_flag_payload(
        "llm-analytics-clustering-workflows", "internal_llma_team_discovery"
    )
    skipped = payload.get("skip_team_ids", []) if isinstance(payload, dict) else []
    if not isinstance(skipped, list) or any(not isinstance(value, int) for value in skipped):
        skipped = []
    return frozenset(skipped)


def load_clustering_enabled_team_ids(team_ids: list[int] | None = None) -> set[int]:
    """The projects with clustering on whose organization approved AI data processing. Reads the database only, so a
    user request can call it."""
    configs = ClusteringConfig.objects.filter(enabled=True, team__organization__is_ai_data_processing_approved=True)
    if team_ids is not None:
        configs = configs.filter(team_id__in=team_ids)
    return set(configs.values_list("team_id", flat=True))


def eligible_clustering_team_ids(team_ids: list[int] | None = None) -> set[int]:
    """The projects the clustering scheduler runs: those with clustering enabled, less the ones its feature flag skips.
    Reads the flag, so only the scheduler and its jobs call it."""
    return load_clustering_enabled_team_ids(team_ids) - _skipped_clustering_team_ids()

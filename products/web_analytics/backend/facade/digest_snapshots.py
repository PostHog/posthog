from posthog.temporal.health_checks.rollups.store import delete_rollup_rows_for_teams

from ..models.digest_snapshot import WebAnalyticsDigestSnapshot


def delete_digest_snapshots_for_teams(team_ids: list[int]) -> None:
    delete_rollup_rows_for_teams(WebAnalyticsDigestSnapshot, team_ids)

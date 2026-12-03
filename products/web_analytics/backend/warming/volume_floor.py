import logging

from django.conf import settings

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.clickhouse.query_tagging import Feature, Product, tags_context

from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import publish_volume_floor_teams
from products.web_analytics.backend.warming import demand_selection


def publish_volume_floor(log: logging.Logger) -> None:
    """Refresh the above-floor team set the shared eligibility gate reads.

    The count reads only the timestamp column over a 7-day window on the
    OFFLINE workload; publishing before selection means this hour's warming
    pass and all reads share one fresh floor. Fail-open by design: on any
    error the previous set (or its expiry) governs and warming proceeds.
    """
    floor = settings.WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS
    if floor <= 0:
        log.info("Volume floor disabled (WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS <= 0).")
        return
    try:
        # Scan down to the exit floor (half the entry floor) so hysteresis has
        # the candidates it needs: existing members stay until they fall below
        # the exit floor instead of flapping around the entry threshold.
        exit_floor = max(1, floor // 2)
        with tags_context(
            feature=Feature.CACHE_WARMUP,
            trigger="webAnalyticsQueryWarming",
            product=Product.WEB_ANALYTICS,
            query_type="web_cache_warming_volume_floor",
            ch_user=ClickHouseUser.WEB_ANALYTICS,
        ):
            rows = sync_execute(
                """
                SELECT team_id, count() AS ev7d
                FROM events
                WHERE timestamp > now() - INTERVAL 7 DAY AND timestamp < now()
                GROUP BY team_id
                HAVING ev7d >= %(exit_floor)s
                """,
                {"exit_floor": exit_floor},
                workload=Workload.OFFLINE,
                # Bound the fleet scan like the shape-selection query: a marks-only
                # count still reads the timestamp column across every team, so cap it
                # rather than let a plan regression drain offline capacity to timeout.
                settings={
                    "max_bytes_to_read": demand_selection.SELECTION_MAX_BYTES_TO_READ,
                    "max_execution_time": 300,
                },
            )
        above_floor = [int(r[0]) for r in rows if int(r[1]) >= floor]
        above_exit_floor = [int(r[0]) for r in rows]
        if not above_floor:
            # On any real fleet an empty result means the scan broke, not that
            # every team shrank below the floor at once. Skip the publish so
            # the previous set (or its 48h expiry, which fails open) governs.
            log.error("Volume floor scan returned no teams; skipping publish (previous set governs).")
            return
        publish_volume_floor_teams(above_floor, above_exit_floor=above_exit_floor)
        log.info(
            f"Published {len(above_floor)} teams at/above the {floor}-events/7d precompute floor "
            f"(hysteresis band down to {exit_floor})."
        )
    except Exception:
        log.exception("Volume floor refresh failed; readers keep the previous set (fail-open).")

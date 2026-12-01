import datetime as dt
from collections.abc import Mapping
from itertools import chain

from products.alerts_platform.backend.facade.contracts import AlertBatchKey, AlertDemand, SourceKind
from products.alerts_platform.backend.facade.enums import PlatformAlertKind
from products.alerts_platform.backend.logic.platform_lifecycle import due_q, slot_of, suppressed
from products.alerts_platform.backend.models import PlatformAlertConfiguration

# Keys per source in one manifest. A key is a team id and a minute, so unlike an id list it does not
# grow with a team's alert count, and this bound is about how many distinct chunks one tick starts.
DISCOVERY_LIMIT_PER_SOURCE = 1000


def discover_demand(cutoff: str, limits_by_source: Mapping[SourceKind, int] | None = None) -> AlertDemand:
    """A source `limits_by_source` does not name gets `DISCOVERY_LIMIT_PER_SOURCE` keys."""
    cutoff_time = dt.datetime.fromisoformat(cutoff)
    if cutoff_time.utcoffset() is None:
        raise ValueError("Demand discovery cutoff must include a timezone")
    limits = limits_by_source or {}
    if any(limit < 1 for limit in limits.values()):
        raise ValueError("Demand discovery limit must be at least 1")

    # Discovery is cross-team by definition, so it opts out of team scoping rather than running
    # once per team. Oldest due first, so a key the bound leaves out grows more overdue and wins a
    # later tick; any stable ordering that is not by due time starves the same keys every tick.
    due = (
        PlatformAlertConfiguration.objects.unscoped()
        .filter(enabled=True)
        .filter(due_q(cutoff_time))
        # A broken or snoozed alert would otherwise mint a key every tick that its own evaluation
        # then drops.
        .exclude(suppressed())
    )
    # A never-checked configuration has a NULL due time and belongs to this tick, so it goes first.
    # Two reads rather than one NULLS FIRST sort, because `platform_alert_cfg_due_idx` stores NULL
    # last: each read follows that index in order and Postgres sorts nothing. The never-checked read
    # orders by `next_check_at` too, although every value is NULL, because Postgres sorts by `id`
    # alone instead of reading that order from the index.
    never_checked = due.filter(next_check_at__isnull=True).order_by("next_check_at", "id")
    overdue = due.filter(next_check_at__lte=cutoff_time).order_by("next_check_at", "id")
    rows = chain.from_iterable(
        query.values_list("source_kind", "team_id", "next_check_at", "alert_kind").iterator()
        for query in (never_checked, overdue)
    )

    keys_by_source: dict[SourceKind, list[AlertBatchKey]] = {}
    seen: dict[SourceKind, set[AlertBatchKey]] = {}
    omitted_by_source: dict[SourceKind, int] = {}
    for raw_source, team_id, next_check_at, alert_kind in rows:
        source = SourceKind(raw_source)
        key = AlertBatchKey(
            team_id=team_id, slot=slot_of(next_check_at, cutoff_time), alert_kind=PlatformAlertKind(alert_kind)
        )
        source_seen = seen.setdefault(source, set())
        if key in source_seen:
            continue
        source_seen.add(key)
        keys = keys_by_source.setdefault(source, [])
        if len(keys) < limits.get(source, DISCOVERY_LIMIT_PER_SOURCE):
            keys.append(key)
        else:
            omitted_by_source[source] = omitted_by_source.get(source, 0) + 1
    return AlertDemand(batch_keys_by_source=keys_by_source, omitted_by_source=omitted_by_source)

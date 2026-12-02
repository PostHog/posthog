import math
import datetime as dt
from collections.abc import Iterator, Mapping
from itertools import chain
from uuid import UUID

from django.conf import settings

from products.alerts_platform.backend.facade.contracts import AlertBatchKey, AlertDemand, SourceKind
from products.alerts_platform.backend.logic.platform_lifecycle import chunk_of, due_q, slot_of, suppressed
from products.alerts_platform.backend.models import PlatformAlertConfiguration

# Keys per source in one manifest. A key is a team id and a minute, so unlike an id list it does not
# grow with a team's alert count, and this bound is about how many distinct chunks one tick starts.
DISCOVERY_LIMIT_PER_SOURCE = 1000

# Sources whose batch reads only its own chunk of a key. Every other source evaluates a whole key,
# so splitting one of its keys would run the same checks once per chunk.
CHUNKED_SOURCES = frozenset({SourceKind.METRICS})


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
        query.values_list("source_kind", "team_id", "next_check_at", "id").iterator()
        for query in (never_checked, overdue)
    )

    configurations_by_key: dict[SourceKind, dict[AlertBatchKey, list[UUID]]] = {}
    for raw_source, team_id, next_check_at, configuration_id in rows:
        source = SourceKind(raw_source)
        key = AlertBatchKey(team_id=team_id, slot=slot_of(next_check_at, cutoff_time))
        configurations = configurations_by_key.setdefault(source, {}).setdefault(key, [])
        if source in CHUNKED_SOURCES:
            configurations.append(configuration_id)

    keys_by_source: dict[SourceKind, list[AlertBatchKey]] = {}
    omitted_by_source: dict[SourceKind, int] = {}
    for source, configurations_of in configurations_by_key.items():
        limit = limits.get(source, DISCOVERY_LIMIT_PER_SOURCE)
        keys = keys_by_source.setdefault(source, [])
        for key, configuration_ids in configurations_of.items():
            for chunk_key in _chunked(key, configuration_ids):
                if len(keys) < limit:
                    keys.append(chunk_key)
                else:
                    omitted_by_source[source] = omitted_by_source.get(source, 0) + 1
    return AlertDemand(batch_keys_by_source=keys_by_source, omitted_by_source=omitted_by_source)


def _chunked(key: AlertBatchKey, configuration_ids: list[UUID]) -> Iterator[AlertBatchKey]:
    """One key per chunk that holds a configuration, sized to `ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY`.

    A configuration's chunk follows from its id and the count, so a check whose chunk moves when the
    count changes runs under another key on a later tick rather than being lost.
    """
    chunks = math.ceil(len(configuration_ids) / settings.ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY)
    if chunks <= 1:
        yield key
        return
    for chunk in sorted({chunk_of(configuration_id, chunks) for configuration_id in configuration_ids}):
        yield AlertBatchKey(team_id=key.team_id, slot=key.slot, chunk=chunk, chunks=chunks)

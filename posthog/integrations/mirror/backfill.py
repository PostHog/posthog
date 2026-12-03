"""Backfill of `posthog_integration` rows into the credentials service.

It runs where management commands run, which has no signing key. So it only selects the rows of the
enrolled teams, pages and throttles, and enqueues `mirror_integration_rows_batch` tasks. Workers send the rows.
"""

import csv
import math
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import field
from typing import TextIO

from posthog.dataclasses import frozen
from posthog.integrations.mirror.client import MAX_ROWS_PER_REQUEST
from posthog.integrations.mirror.snapshot import split_unreadable
from posthog.integrations.mirror.tasks import mirror_integration_rows_batch
from posthog.integrations.rollout import ALL_KINDS, dual_write_kinds_or_unknown_for_teams
from posthog.models.integration.model import Integration

PAGE_SIZE = 1000
ROWS_PER_TASK = MAX_ROWS_PER_REQUEST
DEFAULT_ROWS_PER_SECOND = 50.0
UNREADABLE_CSV_HEADER = ("team_id", "legacy_id", "kind", "keys")
# Joins the key names in the `keys` column.
KEY_SEPARATOR = ";"


# Most unused send quota, in seconds of rows, that the throttle carries over to a later burst.
THROTTLE_BURST_SECONDS = 1.0


@frozen(frozen=False)
class KindCounts:
    scanned: int = 0
    enqueued: int = 0
    skipped: int = 0
    tasks: int = 0
    unreadable: int = 0
    # Rows of teams whose flag evaluation failed. They are neither enqueued nor skipped, so a rerun picks them up.
    unchecked: int = 0
    # The last id scanned. Every row up to it is enqueued, so a run that stops can resume after it.
    last_id: int | None = None


@frozen
class BackfillSummary:
    dry_run: bool
    kinds: dict[str, KindCounts] = field(default_factory=dict)

    @property
    def enqueued(self) -> int:
        return sum(counts.enqueued for counts in self.kinds.values())

    @property
    def skipped(self) -> int:
        return sum(counts.skipped for counts in self.kinds.values())

    @property
    def unchecked(self) -> int:
        return sum(counts.unchecked for counts in self.kinds.values())


class Throttle:
    """Holds the send rate at or below `rows_per_second`.

    Time without sends saves up at most `THROTTLE_BURST_SECONDS` of quota, so a long scan does not let a
    large burst go out at once.
    """

    def __init__(
        self,
        rows_per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not math.isfinite(rows_per_second) or rows_per_second <= 0:
            raise ValueError("rows_per_second must be a finite number greater than 0")
        self._rows_per_second = rows_per_second
        self._clock = clock
        self._sleep = sleep
        # When the rows sent so far have used up their quota.
        self._quota_used_until: float | None = None

    def sent(self, rows: int) -> None:
        now = self._clock()
        floor = now - THROTTLE_BURST_SECONDS
        start = floor if self._quota_used_until is None else max(self._quota_used_until, floor)
        self._quota_used_until = start + rows / self._rows_per_second
        ahead = self._quota_used_until - now
        if ahead > 0:
            self._sleep(ahead)


@frozen
class _PagedRow:
    legacy_id: int
    team_id: int


def _pages(kind: str, team_ids: Sequence[int] | None, after_id: int) -> Iterator[list[_PagedRow]]:
    """The rows of `kind` with an id above `after_id`, in id order, `PAGE_SIZE` rows at a time."""
    after = after_id
    while True:
        rows = Integration._base_manager.filter(kind=kind, id__gt=after)
        if team_ids is not None:
            rows = rows.filter(team_id__in=team_ids)
        page = [
            _PagedRow(legacy_id=legacy_id, team_id=team_id)
            for legacy_id, team_id in rows.order_by("id").values_list("id", "team_id")[:PAGE_SIZE]
        ]
        if not page:
            return
        yield page
        after = page[-1].legacy_id


def _unreadable_keys(legacy_ids: Iterable[int]) -> dict[int, tuple[str, ...]]:
    """The names of the `sensitive_config` keys that hold ciphertext the current keys cannot open. Never the values."""
    rows = Integration._base_manager.filter(id__in=list(legacy_ids)).values_list("id", "sensitive_config")
    found: dict[int, tuple[str, ...]] = {}
    for legacy_id, sensitive_config in rows.iterator():
        _, keys = split_unreadable(sensitive_config)
        if keys:
            found[legacy_id] = keys
    return found


class _Enqueuer:
    """Collects the ids of each team and enqueues a task for every `ROWS_PER_TASK` ids of one team.

    The caller flushes at the end of each page, so a run that stops loses no more than the page it was on.
    """

    def __init__(self, kind: str, counts: KindCounts, throttle: Throttle, dry_run: bool) -> None:
        self._kind = kind
        self._counts = counts
        self._throttle = throttle
        self._dry_run = dry_run
        self._pending: dict[int, list[int]] = defaultdict(list)

    def add(self, team_id: int, legacy_id: int) -> None:
        ids = self._pending[team_id]
        ids.append(legacy_id)
        if len(ids) >= ROWS_PER_TASK:
            self._send(team_id, self._pending.pop(team_id))

    def flush(self) -> None:
        for team_id in list(self._pending):
            self._send(team_id, self._pending.pop(team_id))

    def _send(self, team_id: int, legacy_ids: list[int]) -> None:
        self._counts.enqueued += len(legacy_ids)
        self._counts.tasks += 1
        if self._dry_run:
            return
        mirror_integration_rows_batch.delay(team_id, self._kind, legacy_ids)
        self._throttle.sent(len(legacy_ids))


def backfill(
    *,
    kinds: Sequence[str],
    team_ids: Sequence[int] | None = None,
    rows_per_second: float = DEFAULT_ROWS_PER_SECOND,
    dry_run: bool = False,
    unreadable_csv: TextIO | None = None,
    throttle: Throttle | None = None,
    after_id: int = 0,
    progress: Callable[[str, KindCounts, BackfillSummary], None] | None = None,
) -> BackfillSummary:
    """Enqueues the mirror of every row of `kinds` whose team is enrolled for the kind. A dry run only counts.

    Only rows with an id above `after_id` are read. `progress` is called after each page, once its rows
    are enqueued, with the kind, its counts and the summary so far.
    """
    throttle = throttle or Throttle(rows_per_second)
    writer = csv.writer(unreadable_csv) if unreadable_csv is not None else None
    if writer is not None:
        writer.writerow(UNREADABLE_CSV_HEADER)
    summary = BackfillSummary(dry_run=dry_run)
    for kind in dict.fromkeys(kinds):
        counts = summary.kinds[kind] = KindCounts()
        enqueuer = _Enqueuer(kind, counts, throttle, dry_run)
        for page in _pages(kind, team_ids, after_id):
            counts.scanned += len(page)
            team_kinds = dual_write_kinds_or_unknown_for_teams(row.team_id for row in page)
            enrolled: list[_PagedRow] = []
            for row in page:
                kinds_of_team = team_kinds[row.team_id]
                if kinds_of_team is None:
                    counts.unchecked += 1
                elif ALL_KINDS in kinds_of_team or kind in kinds_of_team:
                    enrolled.append(row)
                else:
                    counts.skipped += 1
            if writer is not None and enrolled:
                unreadable = _unreadable_keys(row.legacy_id for row in enrolled)
                for row in enrolled:
                    if row.legacy_id in unreadable:
                        counts.unreadable += 1
                        writer.writerow(
                            (row.team_id, row.legacy_id, kind, KEY_SEPARATOR.join(unreadable[row.legacy_id]))
                        )
            for row in enrolled:
                enqueuer.add(team_id=row.team_id, legacy_id=row.legacy_id)
            enqueuer.flush()
            counts.last_id = page[-1].legacy_id
            if progress is not None:
                progress(kind, counts, summary)
    return summary

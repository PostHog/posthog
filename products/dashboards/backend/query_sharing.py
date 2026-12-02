from collections.abc import Collection, Iterable, Iterator
from concurrent.futures import CancelledError, Future
from contextlib import contextmanager
from dataclasses import field
from threading import Event, Lock
from uuid import uuid4

from prometheus_client import Counter, Histogram

from posthog.schema import HogQLQueryResponse

from posthog.hogql import query_stats
from posthog.hogql.multi_query import ExecutionGroup, SharingQuery
from posthog.hogql.multi_query_execution import MultiQueryExecutor, SeparateOutcome, SharedOutcome
from posthog.hogql.query import HogQLQueryExecutor

from posthog.dataclasses import frozen

from products.dashboards.backend.facade.enums import DashboardSharingOutcome
from products.dashboards.backend.query_sharing_debug import sharing_debug

SHARING_EXECUTIONS = Counter(
    "posthog_dashboard_sharing_executions_total",
    "Dashboard query executions by sharing outcome",
    ["outcome"],
)
SHARED_GROUP_SIZE = Histogram(
    "posthog_dashboard_sharing_group_size",
    "Queries served by each successful shared execution",
    buckets=(2, 3, 4, 6, 8, 16, 32),
)
MATCH_WINDOW_SECONDS = 0.05


@frozen
class _WaitingQuery:
    query: SharingQuery
    result: Future[HogQLQueryResponse | None]
    # Resolves to a `_Lead` for the member that runs its group, or to None for every other held query.
    decision: Future["_Lead | None"]
    tile_id: int | None = None
    shared_failed: Event = field(default_factory=Event)
    stats: query_stats.QueryStats | None = field(default_factory=query_stats.get_active)


@contextmanager
def _forward_query_starts(members: Iterable[_WaitingQuery]) -> Iterator[None]:
    running = query_stats.get_active()
    member_scopes = [member.stats for member in members if member.stats is not None and member.stats is not running]
    if running is None or not member_scopes:
        yield
        return

    def forward() -> None:
        for scope in member_scopes:
            scope.notify_query_started()

    running.query_start_listeners.append(forward)
    try:
        yield
    finally:
        running.query_start_listeners.remove(forward)


@frozen
class _Lead:
    group: ExecutionGroup
    members: dict[str, _WaitingQuery] = field(hash=False)


class DashboardQuerySharing:
    """Holds each eligible query until no compatible partner can arrive, then plans over every held query at once.

    A held query keeps its worker busy, so a tile that has not started cannot start while every worker holds a query.
    Planning therefore runs when every worker that could still deliver a query holds one, when a held query's
    matching window closes, or on cancel. Nothing waits for tiles that are queued, cached or ineligible.
    """

    def __init__(self, *, jobs: int, workers: int, match_window_seconds: float | None = None) -> None:
        self.cancelled = Event()
        self._lock = Lock()
        self._pending: dict[str, _WaitingQuery] = {}
        self._unfinished_jobs = jobs
        self._workers = workers
        self._scope = str(uuid4())
        self._match_window_seconds = MATCH_WINDOW_SECONDS if match_window_seconds is None else match_window_seconds
        self._multi_query = MultiQueryExecutor(cancelled=self.cancelled)

    def cancel(self) -> None:
        self.cancelled.set()
        with self._lock:
            for waiting in self._pending.values():
                waiting.decision.set_result(None)
                waiting.result.set_result(None)
            self._pending.clear()

    def job_finished(self) -> None:
        """Call once per job when it ends, whether or not it ran a query, so held queries stop waiting for it."""
        with self._lock:
            self._unfinished_jobs -= 1
            if self._arrivals_closed():
                self._assign(release=self._pending.keys())

    def _arrivals_closed(self) -> bool:
        # A tile that has not started needs a free worker, and a held query keeps its worker. Once every worker
        # with a tile left to finish holds a query, no other query can arrive.
        return bool(self._pending) and len(self._pending) >= min(self._workers, self._unfinished_jobs)

    def _assign(self, *, release: Collection[str]) -> None:
        """Plan every held query. Each group goes to its first member to run, and held queries in `release` that no
        group takes run separately. Call with the lock held."""
        released = set(release)
        try:
            groups = self._multi_query.plan([entry.query for entry in self._pending.values()]).groups
        except Exception:
            groups = ()
        for group in groups:
            if len(group.query_ids) < 2:
                continue
            members = {member: self._pending.pop(member) for member in group.query_ids}
            leader, *followers = members.values()
            leader.decision.set_result(_Lead(group=group, members=members))
            for follower in followers:
                follower.decision.set_result(None)
        for query_id in released & self._pending.keys():
            entry = self._pending.pop(query_id)
            entry.decision.set_result(None)
            entry.result.set_result(None)

    def _execute_separately(self, executor: HogQLQueryExecutor, reason: str) -> HogQLQueryResponse:
        if self.cancelled.is_set():
            raise CancelledError()
        SHARING_EXECUTIONS.labels(outcome="separate").inc()
        if debug := sharing_debug.get():
            debug.record(outcome=DashboardSharingOutcome.SEPARATE, tile_ids=[debug.tile_id], reason=reason)
        return executor.execute()

    def _execute_group(self, executor: HogQLQueryExecutor, lead: _Lead) -> None:
        group = lead.group
        members = lead.members
        try:
            with _forward_query_starts(members.values()):
                outcomes = self._multi_query.execute_group(executor, group)
        except Exception:
            # Cancellation also lands here, and each member's separate retry then raises CancelledError.
            outcomes = {}
        responses = {
            member: outcome.response for member, outcome in outcomes.items() if isinstance(outcome, SharedOutcome)
        }
        tile_ids = [entry.tile_id for entry in members.values() if entry.tile_id is not None]
        debug = sharing_debug.get()
        if responses.keys() == members.keys():
            SHARING_EXECUTIONS.labels(outcome="shared").inc()
            SHARED_GROUP_SIZE.observe(len(members))
            if debug:
                debug.record(outcome=DashboardSharingOutcome.SHARED, tile_ids=tile_ids, rule=group.rule)
            for member, entry in members.items():
                entry.result.set_result(responses[member])
        else:
            SHARING_EXECUTIONS.labels(outcome="fallback").inc()
            if debug:
                debug.record(
                    outcome=DashboardSharingOutcome.FALLBACK,
                    tile_ids=tile_ids,
                    rule=group.rule,
                    reason="Shared execution failed; each tile retries independently.",
                )
            for entry in members.values():
                entry.shared_failed.set()
                entry.result.set_result(None)

    def execute(self, executor: HogQLQueryExecutor) -> HogQLQueryResponse:
        if self.cancelled.is_set():
            raise CancelledError()
        query_id = str(uuid4())
        query = self._multi_query.prepare(executor, query_id=query_id, scope_key=self._scope)
        if isinstance(query, SeparateOutcome):
            return self._execute_separately(executor, query.reason)

        debug = sharing_debug.get()
        waiting = _WaitingQuery(
            query=query, result=Future(), decision=Future(), tile_id=debug.tile_id if debug else None
        )
        with self._lock:
            if self.cancelled.is_set():
                raise CancelledError()
            self._pending[query_id] = waiting
            if self._arrivals_closed():
                self._assign(release=self._pending.keys())

        try:
            decision = waiting.decision.result(timeout=self._match_window_seconds)
        except TimeoutError:
            with self._lock:
                if query_id in self._pending:
                    self._assign(release=(query_id,))
            decision = waiting.decision.result()
        if decision is not None:
            self._execute_group(executor, decision)

        result = waiting.result.result()
        if result is None:
            return self._execute_separately(
                executor,
                "Retry after a failed shared execution."
                if waiting.shared_failed.is_set()
                else "No compatible query arrived to share with.",
            )
        return result.model_copy(
            update={
                "query": executor.query if isinstance(executor.query, str) else None,
                "hogql": executor.hogql,
                "modifiers": executor.query_modifiers,
                "limit": executor.limit,
                "offset": executor.offset,
            }
        )

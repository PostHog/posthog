import time
import threading
from concurrent.futures import Future

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from redis.exceptions import TimeoutError as RedisTimeoutError

from posthog import redis
from posthog.test.waiting import wait_until

from products.alerts_platform.backend.facade import fair_share_pool
from products.alerts_platform.backend.facade.fair_share_pool import (
    FairSharePool,
    PoolToken,
    release_token,
    take_token,
    wait_for_token,
)
from products.alerts_platform.backend.facade.parallel_queries import StartedQuery, run_queries

_KEY = "test:alerts:platform:fair-share"
TEAM_A = 1
TEAM_B = 2
TEAM_C = 3


def _pool(limit: int, lease_seconds: float = 60) -> FairSharePool:
    return FairSharePool(key=_KEY, limit=limit, lease_seconds=lease_seconds)


def _clear_pool() -> None:
    pool = _pool(limit=1)
    redis.get_client().delete(
        pool.inflight_key,
        pool.teams_key,
        pool.wanting_key,
        pool.dropped_key,
        *(pool.wake_key(team) for team in (TEAM_A, TEAM_B, TEAM_C)),
    )


def _wait_in_background(pool: FairSharePool, team_id: int, seconds: float) -> Future[PoolToken | None]:
    waited: Future[PoolToken | None] = Future()
    until = time.monotonic() + seconds
    threading.Thread(target=lambda: waited.set_result(wait_for_token(pool, team_id, until=until)), daemon=True).start()
    wait_until(lambda: redis.get_client().zscore(pool.wanting_key, team_id) is not None)
    return waited


class TestFairSharePool(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        _clear_pool()

    def test_a_team_alone_takes_every_token_and_a_waiting_team_gets_the_next_free_one(self) -> None:
        pool = _pool(limit=4)
        held = [take_token(pool, TEAM_A) for _ in range(4)]

        assert all(token is not None for token in held)
        assert take_token(pool, TEAM_A) is None
        assert take_token(pool, TEAM_B) is None

        first = held[0]
        assert first is not None
        release_token(pool, first)

        assert take_token(pool, TEAM_A) is None
        assert take_token(pool, TEAM_B) is not None

    def test_a_team_that_frees_a_token_cannot_take_it_back_ahead_of_a_team_with_fewer(self) -> None:
        pool = _pool(limit=4)
        team_a = [take_token(pool, TEAM_A) for _ in range(2)]
        assert all(token is not None for token in team_a)
        assert all(take_token(pool, TEAM_B) is not None for _ in range(2))
        assert take_token(pool, TEAM_C) is None

        freed = team_a[0]
        assert freed is not None
        release_token(pool, freed)

        assert take_token(pool, TEAM_A) is None
        assert take_token(pool, TEAM_C) is not None

    def test_a_team_at_its_share_takes_free_tokens_no_other_team_wants(self) -> None:
        pool = _pool(limit=4)
        assert take_token(pool, TEAM_B) is not None

        assert [take_token(pool, TEAM_A) is not None for _ in range(4)] == [True, True, True, False]

    def test_a_lapsed_token_frees_its_place(self) -> None:
        assert take_token(_pool(limit=1, lease_seconds=-1), TEAM_A) is not None

        assert take_token(_pool(limit=1), TEAM_B) is not None

    @parameterized.expand([("reply_after_the_timeout", True), ("take_after_the_drop", False)])
    def test_a_take_that_times_out_never_holds_a_token(self, _name: str, take_runs_before_the_drop: bool) -> None:
        pool = _pool(limit=1)
        real = redis.get_client()
        abandoned: list[tuple[object, ...]] = []

        class TimesOut:
            def eval(self, script: str, *args: object) -> object:
                if script != fair_share_pool._TAKE_SCRIPT:
                    return real.eval(script, *args)
                if take_runs_before_the_drop:
                    real.eval(script, *args)
                else:
                    abandoned.append(args)
                raise RedisTimeoutError("the client gave up on the take")

        with patch.object(fair_share_pool, "_client", TimesOut):
            with self.assertRaises(RedisTimeoutError):
                take_token(pool, TEAM_A)
            # The drop runs on its own thread, and it leaves Redis with no token and no record of one.
            wait_until(
                lambda: (
                    real.zcard(pool.inflight_key) + real.zcard(pool.dropped_key)
                    == (0 if take_runs_before_the_drop else 1)
                )
            )
        for args in abandoned:
            assert real.eval(fair_share_pool._TAKE_SCRIPT, *args) == 0

        assert take_token(pool, TEAM_B) is not None

    def test_releasing_a_lapsed_token_leaves_its_team_count_alone(self) -> None:
        pool = _pool(limit=2)
        lapsed = take_token(_pool(limit=2, lease_seconds=-1), TEAM_A)
        assert lapsed is not None
        assert take_token(pool, TEAM_A) is not None
        team_b = take_token(pool, TEAM_B)
        assert team_b is not None
        release_token(pool, lapsed)
        assert take_token(pool, TEAM_B) is None
        release_token(pool, team_b)

        # Team A still holds one token, its whole share, while team B waits with none.
        assert take_token(pool, TEAM_A) is None

    def test_a_release_wakes_the_waiting_team_with_the_fewest_tokens_before_its_retry(self) -> None:
        # A wanting lease that outlasts the patched retry, as production keeps it, so a slow runner cannot drop a waiter.
        pool = FairSharePool(key=_KEY, limit=2, lease_seconds=60, wanting_seconds=120)
        team_a = take_token(pool, TEAM_A)
        team_c = take_token(pool, TEAM_C)
        assert team_a is not None and team_c is not None

        with patch.object(fair_share_pool, "_RETRY_SECONDS", (30, 30)):
            waiting_a = _wait_in_background(pool, TEAM_A, seconds=60)
            waiting_b = _wait_in_background(pool, TEAM_B, seconds=60)

            release_token(pool, team_c)
            assert waiting_b.result(timeout=5) is not None
            assert not waiting_a.done()

            release_token(pool, team_a)
            assert waiting_a.result(timeout=5) is not None

    def test_a_token_freed_without_a_release_goes_to_the_waiter_on_its_timed_retry(self) -> None:
        assert take_token(_pool(limit=1, lease_seconds=0.5), TEAM_B) is not None

        waiting = _wait_in_background(_pool(limit=1), TEAM_A, seconds=10)

        assert waiting.result(timeout=10) is not None


class TestRunQueries(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        _clear_pool()

    def test_two_teams_sharing_a_full_pool_both_get_tokens_and_finish(self) -> None:
        pool = _pool(limit=2)
        in_flight = 0
        peak = 0
        lock = threading.Lock()
        # Each team's first query holds its token until the other team's first query runs, so the
        # run fails unless the second team gets a token while the first still holds one.
        both_teams_running = threading.Barrier(2, timeout=10)

        def query_for(team_id: int):
            def query(index: int, timeout_seconds: float) -> None:
                nonlocal in_flight, peak
                with lock:
                    in_flight += 1
                    peak = max(peak, in_flight)
                try:
                    if index == 0:
                        both_teams_running.wait()
                finally:
                    with lock:
                        in_flight -= 1

            return query

        now = time.monotonic()
        runs: dict[int, Future] = {}
        for team_id in (TEAM_A, TEAM_B):
            runs[team_id] = Future()
            threading.Thread(
                target=lambda team_id=team_id: runs[team_id].set_result(
                    run_queries(
                        10,
                        query_for(team_id),
                        lambda started: None,
                        pool=pool,
                        team_id=team_id,
                        concurrency=3,
                        deadline=now + 20,
                        first_token_by=now + 20,
                        max_query_seconds=10,
                        min_query_seconds=1,
                    )
                ),
                daemon=True,
            ).start()

        results = [runs[team_id].result(timeout=30) for team_id in (TEAM_A, TEAM_B)]
        assert [(run.unstarted, [started.error for started in run.started if started.error]) for run in results] == [
            (0, []),
            (0, []),
        ]
        assert peak <= 2

    def test_runs_up_to_the_concurrency_at_once_and_reports_each_error(self) -> None:
        pool = _pool(limit=10)
        running = 0
        peak = 0
        results: dict[int, int] = {}
        lock = threading.Lock()
        # Each query waits for two others, so the run fails unless three run at once.
        together = threading.Barrier(3, timeout=5)

        def query(index: int, timeout_seconds: float) -> None:
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            try:
                together.wait()
                if index == 4:
                    raise ValueError("bad query")
                results[index] = index * 10
            finally:
                with lock:
                    running -= 1

        now = time.monotonic()
        ended: list[int] = []
        run = run_queries(
            6,
            query,
            lambda started: ended.append(started.index),
            pool=pool,
            team_id=TEAM_A,
            concurrency=3,
            deadline=now + 20,
            first_token_by=now + 20,
            max_query_seconds=10,
            min_query_seconds=1,
        )

        assert [(started.index, type(started.error)) for started in run.started] == [
            (0, type(None)),
            (1, type(None)),
            (2, type(None)),
            (3, type(None)),
            (4, ValueError),
            (5, type(None)),
        ]
        assert results == {0: 0, 1: 10, 2: 20, 3: 30, 5: 50}
        assert sorted(ended) == [0, 1, 2, 3, 4, 5]
        assert (run.unstarted, peak) == (0, 3)
        assert [take_token(pool, TEAM_B) is not None for _ in range(10)] == [True] * 10

    def test_consumes_each_result_while_later_queries_still_run(self) -> None:
        first_consumed = threading.Event()

        def query(index: int, timeout_seconds: float) -> None:
            if index == 1 and not first_consumed.wait(timeout=5):
                raise TimeoutError("the first result was held until the batch ended")

        def on_done(started: StartedQuery) -> None:
            if started.index == 0:
                first_consumed.set()

        now = time.monotonic()
        run = run_queries(
            2,
            query,
            on_done,
            pool=_pool(limit=10),
            team_id=TEAM_A,
            concurrency=2,
            deadline=now + 20,
            first_token_by=now + 20,
            max_query_seconds=10,
            min_query_seconds=1,
        )

        assert [(started.index, started.error) for started in run.started] == [(0, None), (1, None)]

    def test_after_its_first_token_a_batch_waits_for_more_until_its_deadline(self) -> None:
        pool = _pool(limit=2)
        other_team = take_token(pool, TEAM_B)
        assert other_team is not None
        second_started = threading.Event()

        def query(index: int, timeout_seconds: float) -> None:
            if index == 0:
                # Frees the only other token once the batch has been refused one, which is after
                # its first-token time.
                wait_until(lambda: redis.get_client().zscore(pool.wanting_key, TEAM_A) is not None)
                release_token(pool, other_team)
                if not second_started.wait(timeout=5):
                    raise TimeoutError("the second query never got a token")
            else:
                second_started.set()

        now = time.monotonic()
        run = run_queries(
            2,
            query,
            lambda started: None,
            pool=pool,
            team_id=TEAM_A,
            concurrency=2,
            deadline=now + 20,
            first_token_by=now,
            max_query_seconds=10,
            min_query_seconds=1,
        )

        assert [(started.index, started.error) for started in run.started] == [(0, None), (1, None)]

    @parameterized.expand([("pool_full", 20, True), ("budget_spent", 0.5, False)])
    def test_queries_without_a_token_or_time_stay_unstarted(
        self, _name: str, budget_seconds: float, other_team_holds_the_pool: bool
    ) -> None:
        pool = _pool(limit=1)
        if other_team_holds_the_pool:
            assert take_token(pool, TEAM_B) is not None

        now = time.monotonic()
        run = run_queries(
            2,
            lambda index, timeout_seconds: None,
            lambda started: None,
            pool=pool,
            team_id=TEAM_A,
            concurrency=2,
            deadline=now + budget_seconds,
            first_token_by=now,
            max_query_seconds=10,
            min_query_seconds=1,
        )

        assert (run.started, run.unstarted) == ((), 2)

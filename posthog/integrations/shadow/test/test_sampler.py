from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.integrations.shadow.sampler import RowLimiter, TokenBucket


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestRowLimiter(SimpleTestCase):
    @parameterized.expand(
        [
            ("just_before_interval", 599.999, False),
            ("exactly_at_interval", 600.0, True),
            ("just_after_interval", 600.001, True),
        ]
    )
    def test_admits_a_key_again_only_after_its_interval(self, _name: str, elapsed: float, admitted: bool) -> None:
        clock = _Clock()
        limiter = RowLimiter(interval_seconds=600, clock=clock)

        self.assertTrue(limiter.admit(("get", 1, 7)))
        self.assertFalse(limiter.admit(("get", 1, 7)))
        self.assertTrue(limiter.admit(("get", 1, 8)))

        clock.now += elapsed
        self.assertEqual(limiter.admit(("get", 1, 7)), admitted)

    @parameterized.expand(
        [
            ("lowest_random", 0.0, 480.0),
            ("middle_random", 0.5, 600.0),
            ("highest_random", 0.999999, 719.99988),
        ]
    )
    def test_jitter_spreads_the_interval_by_the_jitter_fraction(
        self, _name: str, random_value: float, interval: float
    ) -> None:
        clock = _Clock()
        limiter = RowLimiter(interval_seconds=600, jitter_fraction=0.2, clock=clock, rand=lambda: random_value)

        self.assertTrue(limiter.admit("key"))
        clock.now += interval - 0.001
        self.assertFalse(limiter.admit("key"))
        clock.now += 0.001
        self.assertTrue(limiter.admit("key"))

    def test_forgets_the_key_with_the_oldest_admission_when_full(self) -> None:
        clock = _Clock()
        limiter = RowLimiter(interval_seconds=600, max_entries=3, clock=clock)

        for key in ("a", "b", "c"):
            self.assertTrue(limiter.admit(key))
            clock.now += 1
        self.assertTrue(limiter.admit("d"))

        self.assertTrue(limiter.admit("a"))
        self.assertEqual([limiter.admit(key) for key in ("c", "d", "a")], [False, False, False])

    def test_readmitting_a_key_makes_it_the_newest(self) -> None:
        clock = _Clock()
        limiter = RowLimiter(interval_seconds=10, max_entries=2, clock=clock)

        limiter.admit("a")
        limiter.admit("b")
        clock.now += 10
        self.assertTrue(limiter.admit("a"))
        self.assertTrue(limiter.admit("c"))

        self.assertFalse(limiter.admit("a"))
        self.assertTrue(limiter.admit("b"))

    def test_a_rejected_gate_neither_admits_nor_evicts_active_entries(self) -> None:
        clock = _Clock()
        limiter = RowLimiter(interval_seconds=600, max_entries=2, clock=clock)
        gate_calls = 0

        def gate(allowed: bool) -> bool:
            nonlocal gate_calls
            gate_calls += 1
            return allowed

        self.assertTrue(limiter.admit("a", gate=lambda: gate(True)))
        self.assertTrue(limiter.admit("b", gate=lambda: gate(True)))
        self.assertFalse(limiter.admit("a", gate=lambda: gate(True)))
        self.assertEqual(gate_calls, 2)

        self.assertFalse(limiter.admit("c", gate=lambda: gate(False)))
        self.assertFalse(limiter.admit("a"))
        self.assertTrue(limiter.admit("c", gate=lambda: gate(True)))

    @parameterized.expand(
        [
            ("zero_interval", {"interval_seconds": 0}),
            ("negative_jitter", {"jitter_fraction": -0.1}),
            ("full_jitter", {"jitter_fraction": 1.0}),
            ("no_entries", {"max_entries": 0}),
        ]
    )
    def test_rejects_invalid_limits(self, _name: str, kwargs: dict) -> None:
        with self.assertRaises(ValueError):
            RowLimiter(**kwargs)


class TestTokenBucket(SimpleTestCase):
    @parameterized.expand(
        [
            ("default_burst", {}, 3),
            ("larger_burst", {"burst": 5}, 5),
            ("burst_of_one", {"burst": 1}, 1),
        ]
    )
    def test_admits_a_burst_then_refuses(self, _name: str, kwargs: dict, burst: int) -> None:
        bucket = TokenBucket(clock=_Clock(), **kwargs)

        self.assertEqual([bucket.take() for _ in range(burst + 1)], [True] * burst + [False])

    @parameterized.expand(
        [
            ("before_one_token", [9.999], [False]),
            ("one_token", [10.0], [True, False]),
            ("two_partial_refills", [5.0, 5.0], [False, True, False]),
            ("refill_stops_at_burst", [1000.0], [True, True, True, False]),
        ]
    )
    def test_refills_six_tokens_a_minute(self, _name: str, steps: list[float], expected: list[bool]) -> None:
        clock = _Clock()
        bucket = TokenBucket(clock=clock)
        for _ in range(3):
            bucket.take()

        taken: list[bool] = []
        for elapsed in steps[:-1]:
            clock.now += elapsed
            taken.append(bucket.take())
        clock.now += steps[-1]
        while len(taken) < len(expected):
            taken.append(bucket.take())

        self.assertEqual(taken, expected)

    def test_a_clock_that_goes_back_adds_no_tokens(self) -> None:
        clock = _Clock()
        bucket = TokenBucket(burst=1, clock=clock)
        self.assertTrue(bucket.take())

        clock.now -= 100
        self.assertFalse(bucket.take())
        clock.now += 109.5
        self.assertFalse(bucket.take())
        clock.now += 0.5
        self.assertTrue(bucket.take())

    @parameterized.expand([("zero_rate", {"rate_per_minute": 0}), ("zero_burst", {"burst": 0})])
    def test_rejects_invalid_limits(self, _name: str, kwargs: dict) -> None:
        with self.assertRaises(ValueError):
            TokenBucket(clock=_Clock(), **kwargs)

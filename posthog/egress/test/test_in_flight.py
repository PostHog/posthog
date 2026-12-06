from contextlib import ExitStack

import time_machine

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.egress.limiter.in_flight import InFlightLimit, in_flight_slot
from posthog.redis import get_client


def _limit(name: str, capacity: int = 10) -> InFlightLimit:
    limit = InFlightLimit(key=f"test:{name}", capacity=capacity, lease_seconds=60)
    get_client().delete(f"egress_in_flight:{limit.key}")
    return limit


def _hold(stack: ExitStack, limit: InFlightLimit, hold_back: float, attempts: int) -> int:
    return sum(stack.enter_context(in_flight_slot(limit, hold_back=hold_back)) for _ in range(attempts))


class TestInFlightSlot(SimpleTestCase):
    @parameterized.expand([("whole_capacity", 0.0, 10), ("batch_leaves_its_reserve", 0.3, 7)])
    def test_slots_held_at_once_stop_at_the_lane_capacity(self, _name: str, hold_back: float, expected: int) -> None:
        limit = _limit(f"lanes-{hold_back}")
        with ExitStack() as stack:
            assert _hold(stack, limit, hold_back, attempts=15) == expected

    def test_a_released_slot_is_free_again(self) -> None:
        limit = _limit("release", capacity=1)
        with in_flight_slot(limit, hold_back=0.0) as granted:
            assert granted
        with in_flight_slot(limit, hold_back=0.0) as granted:
            assert granted

    def test_a_lease_left_by_a_dead_worker_expires(self) -> None:
        limit = _limit("expiry", capacity=1)
        with time_machine.travel("2026-01-01T00:00:00Z", tick=False) as traveller:
            get_client().zadd(f"egress_in_flight:{limit.key}", {"dead-worker": 1767225600 + 60})
            with in_flight_slot(limit, hold_back=0.0) as granted:
                assert not granted
            traveller.shift(61)
            with in_flight_slot(limit, hold_back=0.0) as granted:
                assert granted

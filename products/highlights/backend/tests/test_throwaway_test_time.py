import time

from django.test import SimpleTestCase

from parameterized import parameterized


def busy(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        pass


class TestThrowawayTestTime(SimpleTestCase):
    def test_fast(self) -> None:
        busy(0.2)

    @parameterized.expand([(i,) for i in range(4)])
    def test_slow_parameterized(self, index: int) -> None:
        busy(3.0)

"""Limits that decide which integration reads get a shadow read.

The sampler runs on the caller's thread, so each limit does in-memory work only: no I/O, no flag
evaluation and no logging. A refusal is not an outcome and is not counted.

- `RowLimiter` admits a key (for example operation, team and integration id) once per interval.
- `TokenBucket` caps the shadow reads of the whole process.

Both take an injected clock that returns monotonic seconds, so tests control time without sleeps.
"""

import time
import random
from collections import OrderedDict
from collections.abc import Callable, Hashable

from posthog.integrations.shadow._locks import ForkSafeLock

GET_INTERVAL_SECONDS = 10 * 60
GET_JITTER_FRACTION = 0.2
QUERY_INTERVAL_SECONDS = 30 * 60
CROSS_TEAM_INTERVAL_SECONDS = 60 * 60
MAX_LIMITER_ENTRIES = 10_000

TOKENS_PER_MINUTE = 6
TOKEN_BURST = 3


class RowLimiter:
    """Admits each key at most once per interval, and remembers at most `max_entries` keys.

    The interval of each admission is `interval_seconds` times a random factor between
    `1 - jitter_fraction` and `1 + jitter_fraction`. The jitter spreads the next shadow read of keys
    that a burst of reads admitted together. When the limiter is full, it forgets the key with the
    oldest admission first. A forgotten key is admitted again at its next read.
    """

    def __init__(
        self,
        *,
        interval_seconds: float = GET_INTERVAL_SECONDS,
        jitter_fraction: float = 0.0,
        max_entries: int = MAX_LIMITER_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
        rand: Callable[[], float] = random.random,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        if not 0 <= jitter_fraction < 1:
            raise ValueError("jitter_fraction must be at least 0 and less than 1")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._interval_seconds = interval_seconds
        self._jitter_fraction = jitter_fraction
        self._max_entries = max_entries
        self._clock = clock
        self._rand = rand
        self._next_admission_at: OrderedDict[Hashable, float] = OrderedDict()
        self._lock = ForkSafeLock()

    def admit(self, key: Hashable) -> bool:
        now = self._clock()
        with self._lock:
            next_admission_at = self._next_admission_at.get(key)
            if next_admission_at is not None and now < next_admission_at:
                return False
            jitter = self._jitter_fraction * (2 * self._rand() - 1)
            self._next_admission_at[key] = now + self._interval_seconds * (1 + jitter)
            self._next_admission_at.move_to_end(key)
            while len(self._next_admission_at) > self._max_entries:
                self._next_admission_at.popitem(last=False)
            return True

    def forget(self, key: Hashable) -> None:
        """Drop the admission of `key`, so that its next read is admitted. For a read that a later limit refused."""
        with self._lock:
            self._next_admission_at.pop(key, None)


class TokenBucket:
    """Admits at most `burst` reads at once and `rate_per_minute` reads per minute after that.

    The bucket starts full and refills continuously, so a partial token carries over to the next take.
    """

    def __init__(
        self,
        *,
        rate_per_minute: float = TOKENS_PER_MINUTE,
        burst: int = TOKEN_BURST,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if rate_per_minute <= 0:
            raise ValueError("rate_per_minute must be positive")
        if burst < 1:
            raise ValueError("burst must be at least 1")
        self._rate_per_second = rate_per_minute / 60
        self._burst = float(burst)
        self._clock = clock
        self._tokens = float(burst)
        self._updated_at = clock()
        self._lock = ForkSafeLock()

    def take(self) -> bool:
        now = self._clock()
        with self._lock:
            elapsed = max(0.0, now - self._updated_at)
            self._tokens = min(self._burst, self._tokens + elapsed * self._rate_per_second)
            self._updated_at = max(self._updated_at, now)
            if self._tokens < 1:
                return False
            self._tokens -= 1
            return True

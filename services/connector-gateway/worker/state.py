import threading
from enum import StrEnum


class Admission(StrEnum):
    ADMITTED = "admitted"
    BUSY = "busy"
    DRAINING = "draining"


class WorkerState:
    """Readiness, draining and the call slots, shared by the Flight server and the probe server."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self._condition = threading.Condition()
        self._in_flight = 0
        self._ready = False
        self._draining = False

    @property
    def in_flight(self) -> int:
        with self._condition:
            return self._in_flight

    @property
    def draining(self) -> bool:
        with self._condition:
            return self._draining

    def is_ready(self) -> bool:
        with self._condition:
            return self._ready and not self._draining

    def mark_ready(self) -> None:
        with self._condition:
            self._ready = True

    def begin_drain(self) -> None:
        with self._condition:
            self._draining = True

    def try_acquire(self) -> Admission:
        # Draining is checked under the same lock as the slot count, so once `begin_drain` returns no call can
        # take a slot, and `wait_idle` cannot report an idle worker that later starts a call.
        with self._condition:
            if self._draining:
                return Admission.DRAINING
            if self._in_flight >= self.capacity:
                return Admission.BUSY
            self._in_flight += 1
            return Admission.ADMITTED

    def release(self) -> None:
        with self._condition:
            self._in_flight -= 1
            self._condition.notify_all()

    def wait_idle(self, timeout: float) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: self._in_flight == 0, timeout=timeout)

import threading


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

    def try_acquire(self) -> bool:
        with self._condition:
            if self._in_flight >= self.capacity:
                return False
            self._in_flight += 1
            return True

    def release(self) -> None:
        with self._condition:
            self._in_flight -= 1
            self._condition.notify_all()

    def wait_idle(self, timeout: float) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: self._in_flight == 0, timeout=timeout)

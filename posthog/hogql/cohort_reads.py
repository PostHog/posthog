from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass(frozen=True)
class RecordedCohortReads:
    expanded: set[int] = field(default_factory=set)
    stored: set[int] = field(default_factory=set)


_RECORDER: ContextVar[RecordedCohortReads | None] = ContextVar("cohort_reads_recorder", default=None)


@contextmanager
def recording_cohort_reads() -> Iterator[RecordedCohortReads]:
    reads = RecordedCohortReads()
    token = _RECORDER.set(reads)
    try:
        yield reads
    finally:
        _RECORDER.reset(token)


def record_expanded(cohort_id: int) -> None:
    if (reads := _RECORDER.get()) is not None:
        reads.expanded.add(int(cohort_id))


def record_stored(cohort_id: int) -> None:
    if (reads := _RECORDER.get()) is not None:
        reads.stored.add(int(cohort_id))

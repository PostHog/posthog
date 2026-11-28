"""A run's conversation history with its edit cut applied: the one source for every reader of the history.

An edit never deletes anything from storage. The turns it removes stay in the run logs, and the runs it drops stay
in the database, so a reader that walks the resume chain itself gets them back. Every reader of conversation
content goes through ``conversation_segments`` instead.
"""

from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from posthog.dataclasses import frozen

from products.tasks.backend.logic.log_slice import log_entries
from products.tasks.backend.logic.message_edit import HistorySegment, history_segments

if TYPE_CHECKING:
    from products.tasks.backend.models import TaskRun


LOG_READ_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="task-log-read")


@frozen
class ConversationRun:
    """One run of a conversation history: the run, the log entries the history keeps from it, and the index of the
    first of them in the joined history. ``start`` is the number the logs endpoint sends in ``X-Log-Runs``."""

    run: "TaskRun"
    entries: tuple[str, ...]
    start: int


def conversation_segments(run: "TaskRun") -> list[HistorySegment]:
    """The runs of ``run``'s conversation, oldest first, with each edit cut applied. Reads only the database.

    This walks the resume chain. A Pi run's history is its task session instead, but both edit endpoints refuse Pi,
    so a Pi chain never has a cut and its readers keep their own branch.
    """
    return history_segments(run.get_resume_chain())


def kept_runs(run: "TaskRun") -> list["TaskRun"]:
    """The runs whose state and artifacts belong to ``run``'s conversation, oldest first.

    The run that holds a cut keeps all of its state and artifacts. An artifact has a server timestamp, but a log entry
    carries the timestamp the sandbox gave it, so the two clocks cannot place an artifact before or after the cut.
    """
    return [segment.run for segment in conversation_segments(run)]


def kept_artifacts(run: "TaskRun") -> Iterator[dict[str, Any]]:
    """The artifact entries of the kept runs, newest run first."""
    for kept_run in reversed(kept_runs(run)):
        yield from kept_run.artifacts or []


def read_log_chunks(log_urls: Sequence[str]) -> list[str]:
    """The content of each log URL, in order, with a missing log read as empty."""
    from posthog.storage import object_storage  # noqa: PLC0415 — keep storage deps off the import path

    if len(log_urls) == 1:
        return [object_storage.read(log_urls[0], missing_ok=True) or ""]
    return list(LOG_READ_EXECUTOR.map(lambda log_url: object_storage.read(log_url, missing_ok=True) or "", log_urls))


def read_conversation_history(segments: Sequence[HistorySegment]) -> tuple[ConversationRun, ...]:
    """The kept log entries of each segment, read from storage in parallel."""
    chunks = read_log_chunks([segment.run.log_url for segment in segments])
    history: list[ConversationRun] = []
    start = 0
    for segment, chunk in zip(segments, chunks):
        entries = tuple(log_entries(chunk)[: segment.end])
        history.append(ConversationRun(run=segment.run, entries=entries, start=start))
        start += len(entries)
    return tuple(history)


def conversation_entries(history: Iterable[ConversationRun]) -> Iterator[str]:
    """Every kept log entry, in history order. The position of an entry is its index in the logs endpoint."""
    for conversation_run in history:
        yield from conversation_run.entries


def conversation_text(history: Iterable[ConversationRun]) -> str:
    """The kept log entries as one JSONL document."""
    return "".join(f"{entry}\n" for entry in conversation_entries(history))

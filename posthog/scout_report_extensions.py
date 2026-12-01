import json
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import TypedDict
from uuid import UUID

from django.utils.module_loading import import_string

from pydantic import JsonValue

from posthog.dataclasses import frozen


class ReportPublicationContext(TypedDict):
    kind: str
    data: dict[str, JsonValue]


class InvalidReportPublicationContext(ValueError):
    pass


@frozen
class VisibleReportCard:
    id: UUID
    title: str | None
    scout_name: str
    created_at: datetime


ReportPublicationHandler = Callable[[int, UUID, datetime, dict[str, JsonValue]], None]
_handlers: dict[str, str] = {}
_scout_directories: set[Path] = set()
_report_card_reader: str | None = None
MAX_PUBLICATION_CONTEXT_BYTES = 4096


def register_report_publication_handler(kind: str, handler_path: str) -> None:
    existing = _handlers.setdefault(kind, handler_path)
    if existing != handler_path:
        raise ValueError(f"A report publication handler is already registered for {kind}.")


def validate_report_publication_context(context: ReportPublicationContext) -> str:
    try:
        encoded = json.dumps(context, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as error:
        raise InvalidReportPublicationContext("Report publication context must contain valid JSON.") from error
    if len(encoded) > MAX_PUBLICATION_CONTEXT_BYTES:
        raise InvalidReportPublicationContext("Report publication context must be at most 4096 bytes.")
    handler_path = _handlers.get(context["kind"])
    if handler_path is None:
        raise InvalidReportPublicationContext("Report publication context kind is not registered.")
    return handler_path


def get_report_publication_handler(context: ReportPublicationContext) -> ReportPublicationHandler:
    return import_string(validate_report_publication_context(context))


def register_canonical_scout_directory(directory: Path) -> None:
    _scout_directories.add(directory)


def canonical_scout_directories() -> tuple[Path, ...]:
    return tuple(sorted(_scout_directories))


def register_visible_report_card_reader(reader_path: str) -> None:
    global _report_card_reader
    if _report_card_reader not in (None, reader_path):
        raise ValueError("A visible report card reader is already registered.")
    _report_card_reader = reader_path


def list_visible_report_cards(*, team_id: int, report_ids: Sequence[UUID]) -> list[VisibleReportCard]:
    if _report_card_reader is None:
        raise RuntimeError("No visible report card reader is registered.")
    return import_string(_report_card_reader)(team_id=team_id, report_ids=report_ids)

import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import TypeVar

import structlog
from pydantic import JsonValue

from products.wizard.backend.facade.config import (
    WIZARD_PROJECT_DISCOVERY_MAX_PROJECTS,
    WIZARD_PROJECT_PATH_MAX_LENGTH,
    WIZARD_PROJECT_SELECTION_TEXT_MAX_LENGTH,
    WIZARD_PROJECT_SELECTION_WAIT,
    WIZARD_REASON_MAX_LENGTH,
    WIZARD_REASON_PATTERN,
)
from products.wizard.backend.facade.contracts import WizardRunProjectOption, WizardRunProjectSelectionDTO
from products.wizard.backend.facade.enums import WizardProjectPickedBy
from products.wizard.backend.facade.errors import WizardProjectNotPickableError, WizardProjectSelectionNotPendingError
from products.wizard.backend.facade.validation import validate_program_id
from products.wizard.backend.logic.discovery import project_option_to_mapping

logger = structlog.get_logger(__name__)

T = TypeVar("T")

_REASON = re.compile(rf"^{WIZARD_REASON_PATTERN}$")
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")


def can_pick(option: WizardRunProjectOption) -> bool:
    return option.eligible or option.pickable or option.is_run_project


def selection_from_discovery(result: JsonValue, now: datetime) -> WizardRunProjectSelectionDTO | None:
    """
    Reads the result of the wizard's `--discovery-only` step. None means the program picks no project.

    Raises ValueError for a result it cannot read.
    """
    discovery = _mapping(result)
    selection = discovery.get("selection")
    nothing = discovery.get("nothing_to_set_up")
    if selection is None and nothing is None:
        return None

    projects: tuple[WizardRunProjectOption, ...] = ()
    default_project: str | None = None
    has_choice = False
    if selection is not None:
        options = _list(_mapping(selection), "projects")
        if len(options) > WIZARD_PROJECT_DISCOVERY_MAX_PROJECTS:
            raise ValueError("Wizard project selection lists too many projects")
        projects = tuple(_option(option) for option in options)
        default_project = _path(_mapping(selection), "default_project")
        if default_project not in {option.path for option in projects}:
            raise ValueError("Wizard project selection has a default that is not one of its projects")
        has_choice = _boolean(_mapping(selection), "has_choice")

    reason = message = None
    if nothing is not None:
        reason = _reason(_mapping(nothing), "reason")
        message = _text(_mapping(nothing), "message")

    waits = has_choice and any(can_pick(option) for option in projects)
    settled = not waits and reason is None
    return WizardRunProjectSelectionDTO(
        program_id=validate_program_id(discovery.get("program_id")),
        projects=projects,
        default_project=default_project,
        selected_project=default_project if settled else None,
        picked_by=WizardProjectPickedBy.DEFAULT if settled else None,
        expires_at=now + WIZARD_PROJECT_SELECTION_WAIT if waits else None,
        nothing_to_set_up_reason=reason,
        nothing_to_set_up_message=message,
    )


def answer(selection: WizardRunProjectSelectionDTO, project: str) -> WizardRunProjectSelectionDTO:
    if selection.expires_at is None:
        raise WizardProjectSelectionNotPendingError
    if not any(option.path == project and can_pick(option) for option in selection.projects):
        raise WizardProjectNotPickableError
    return replace(
        selection,
        selected_project=project,
        picked_by=WizardProjectPickedBy.PERSON,
        expires_at=None,
        nothing_to_set_up_reason=None,
        nothing_to_set_up_message=None,
    )


def settle(selection: WizardRunProjectSelectionDTO) -> WizardRunProjectSelectionDTO:
    """Ends the wait: the run takes its default project, or keeps having nothing to set up."""
    if selection.expires_at is None:
        return selection
    if selection.nothing_to_set_up_reason is not None:
        return replace(selection, expires_at=None)
    return replace(
        selection,
        selected_project=selection.default_project,
        picked_by=WizardProjectPickedBy.DEFAULT,
        expires_at=None,
    )


def selection_to_record(selection: WizardRunProjectSelectionDTO) -> dict[str, object]:
    return {
        "program_id": selection.program_id,
        "projects": [
            {
                **project_option_to_mapping(option),
                "pickable": option.pickable,
                "exclusion_label": option.exclusion_label,
                "is_run_project": option.is_run_project,
            }
            for option in selection.projects
        ],
        "default_project": selection.default_project,
        "selected_project": selection.selected_project,
        "picked_by": selection.picked_by.value if selection.picked_by is not None else None,
        "expires_at": selection.expires_at.isoformat() if selection.expires_at is not None else None,
        "nothing_to_set_up_reason": selection.nothing_to_set_up_reason,
        "nothing_to_set_up_message": selection.nothing_to_set_up_message,
    }


def selection_from_record(record: object) -> WizardRunProjectSelectionDTO | None:
    """A record this code cannot read is treated as no selection, so it never breaks the read of a run."""
    try:
        selection = _mapping(record)
        picked_by = _optional(selection, "picked_by", _text)
        expires_at = _optional(selection, "expires_at", _text)
        return WizardRunProjectSelectionDTO(
            program_id=_text(selection, "program_id"),
            projects=tuple(_option(option) for option in _list(selection, "projects")),
            default_project=_optional(selection, "default_project", _path),
            selected_project=_optional(selection, "selected_project", _path),
            picked_by=WizardProjectPickedBy(picked_by) if picked_by is not None else None,
            expires_at=datetime.fromisoformat(expires_at) if expires_at is not None else None,
            nothing_to_set_up_reason=_optional(selection, "nothing_to_set_up_reason", _reason),
            nothing_to_set_up_message=_optional(selection, "nothing_to_set_up_message", _text),
        )
    except ValueError:
        logger.warning("wizard_run_project_selection_unreadable", exc_info=True)
        return None


def _option(value: object) -> WizardRunProjectOption:
    option = _mapping(value)
    return WizardRunProjectOption(
        path=_path(option, "path"),
        framework=_optional(option, "framework", _text),
        framework_name=_optional(option, "framework_name", _text),
        eligible=_boolean(option, "eligible"),
        exclusion_reason=_optional(option, "exclusion_reason", _reason),
        is_main_app=_boolean(option, "is_main_app"),
        pickable=_boolean(option, "pickable"),
        exclusion_label=_optional(option, "exclusion_label", _text),
        is_run_project=_boolean(option, "is_run_project"),
    )


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("Wizard project selection must be an object")
    return value


def _list(mapping: Mapping[str, object], key: str) -> list[object]:
    value = mapping.get(key)
    if not isinstance(value, list):
        raise ValueError(f"Wizard project selection field {key!r} must be a list")
    return value


def _boolean(mapping: Mapping[str, object], key: str) -> bool:
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"Wizard project selection field {key!r} must be a boolean")
    return value


def _text(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"Wizard project selection field {key!r} must be a string")
    return value[:WIZARD_PROJECT_SELECTION_TEXT_MAX_LENGTH]


def _reason(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or len(value) > WIZARD_REASON_MAX_LENGTH or _REASON.fullmatch(value) is None:
        raise ValueError(f"Wizard project selection field {key!r} must be a reason")
    return value


def _path(mapping: Mapping[str, object], key: str) -> str:
    # The path becomes an argument of the wizard's command, so it must read as a relative path and nothing else.
    value = mapping.get(key)
    if (
        not isinstance(value, str)
        or not value
        or len(value) > WIZARD_PROJECT_PATH_MAX_LENGTH
        or value.startswith(("-", "/"))
        or ".." in value.split("/")
        or _CONTROL_CHARACTER.search(value) is not None
    ):
        raise ValueError(f"Wizard project selection field {key!r} must be a path inside the workspace")
    return value


def _optional(mapping: Mapping[str, object], key: str, read: Callable[[Mapping[str, object], str], T]) -> T | None:
    return None if mapping.get(key) is None else read(mapping, key)

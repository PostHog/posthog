import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import TypeVar

import structlog
from pydantic import JsonValue

from products.wizard.backend.facade.config import (
    WIZARD_APP_DISCOVERY_MAX_APPS,
    WIZARD_APP_PATH_MAX_LENGTH,
    WIZARD_APP_SELECTION_TEXT_MAX_LENGTH,
    WIZARD_APP_SELECTION_WAIT,
    WIZARD_REASON_MAX_LENGTH,
    WIZARD_REASON_PATTERN,
)
from products.wizard.backend.facade.contracts import WizardRunAppOption, WizardRunAppSelectionDTO
from products.wizard.backend.facade.enums import WizardAppPickedBy
from products.wizard.backend.facade.errors import WizardAppNotPickableError, WizardAppSelectionNotPendingError
from products.wizard.backend.facade.validation import validate_program_id
from products.wizard.backend.logic.discovery import app_option_to_mapping

logger = structlog.get_logger(__name__)

T = TypeVar("T")

_REASON = re.compile(rf"^{WIZARD_REASON_PATTERN}$")
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")


def can_pick(option: WizardRunAppOption) -> bool:
    return option.eligible or option.pickable or option.is_run_app


def selection_from_discovery(result: JsonValue, now: datetime) -> WizardRunAppSelectionDTO | None:
    """
    Reads the result of the wizard's `--discovery-only` step. None means the program picks no app.

    Raises ValueError for a result it cannot read.
    """
    discovery = _mapping(result)
    selection = discovery.get("selection")
    nothing = discovery.get("nothing_to_set_up")
    if selection is None and nothing is None:
        return None

    apps: tuple[WizardRunAppOption, ...] = ()
    default_app: str | None = None
    has_choice = False
    if selection is not None:
        options = _list(_mapping(selection), "apps")
        if len(options) > WIZARD_APP_DISCOVERY_MAX_APPS:
            raise ValueError("Wizard app selection lists too many apps")
        apps = tuple(_option(option) for option in options)
        default_app = _path(_mapping(selection), "default_app")
        if default_app not in {option.path for option in apps}:
            raise ValueError("Wizard app selection has a default that is not one of its apps")
        has_choice = _boolean(_mapping(selection), "has_choice")

    reason = message = None
    if nothing is not None:
        reason = _reason(_mapping(nothing), "reason")
        message = _text(_mapping(nothing), "message")

    waits = has_choice and any(can_pick(option) for option in apps)
    settled = not waits and reason is None
    return WizardRunAppSelectionDTO(
        program_id=validate_program_id(discovery.get("program_id")),
        apps=apps,
        default_app=default_app,
        selected_app=default_app if settled else None,
        picked_by=WizardAppPickedBy.DEFAULT if settled else None,
        expires_at=now + WIZARD_APP_SELECTION_WAIT if waits else None,
        nothing_to_set_up_reason=reason,
        nothing_to_set_up_message=message,
    )


def answer(selection: WizardRunAppSelectionDTO, app: str) -> WizardRunAppSelectionDTO:
    if selection.expires_at is None:
        raise WizardAppSelectionNotPendingError
    if not any(option.path == app and can_pick(option) for option in selection.apps):
        raise WizardAppNotPickableError
    return replace(
        selection,
        selected_app=app,
        picked_by=WizardAppPickedBy.PERSON,
        expires_at=None,
        nothing_to_set_up_reason=None,
        nothing_to_set_up_message=None,
    )


def settle(selection: WizardRunAppSelectionDTO) -> WizardRunAppSelectionDTO:
    """Ends the wait: the run takes its default app, or keeps having nothing to set up."""
    if selection.expires_at is None:
        return selection
    if selection.nothing_to_set_up_reason is not None:
        return replace(selection, expires_at=None)
    return replace(
        selection,
        selected_app=selection.default_app,
        picked_by=WizardAppPickedBy.DEFAULT,
        expires_at=None,
    )


def selection_to_record(selection: WizardRunAppSelectionDTO) -> dict[str, object]:
    return {
        "program_id": selection.program_id,
        "apps": [
            {
                **app_option_to_mapping(option),
                "pickable": option.pickable,
                "exclusion_label": option.exclusion_label,
                "is_run_app": option.is_run_app,
            }
            for option in selection.apps
        ],
        "default_app": selection.default_app,
        "selected_app": selection.selected_app,
        "picked_by": selection.picked_by.value if selection.picked_by is not None else None,
        "expires_at": selection.expires_at.isoformat() if selection.expires_at is not None else None,
        "nothing_to_set_up_reason": selection.nothing_to_set_up_reason,
        "nothing_to_set_up_message": selection.nothing_to_set_up_message,
    }


def selection_from_record(record: object) -> WizardRunAppSelectionDTO | None:
    """A record this code cannot read is treated as no selection, so it never breaks the read of a run."""
    try:
        selection = _mapping(record)
        picked_by = _optional(selection, "picked_by", _text)
        expires_at = _optional(selection, "expires_at", _text)
        return WizardRunAppSelectionDTO(
            program_id=_text(selection, "program_id"),
            apps=tuple(_option(option) for option in _list(selection, "apps")),
            default_app=_optional(selection, "default_app", _path),
            selected_app=_optional(selection, "selected_app", _path),
            picked_by=WizardAppPickedBy(picked_by) if picked_by is not None else None,
            expires_at=datetime.fromisoformat(expires_at) if expires_at is not None else None,
            nothing_to_set_up_reason=_optional(selection, "nothing_to_set_up_reason", _reason),
            nothing_to_set_up_message=_optional(selection, "nothing_to_set_up_message", _text),
        )
    except ValueError:
        logger.warning("wizard_run_app_selection_unreadable", exc_info=True)
        return None


def _option(value: object) -> WizardRunAppOption:
    option = _mapping(value)
    return WizardRunAppOption(
        path=_path(option, "path"),
        framework=_optional(option, "framework", _text),
        framework_name=_optional(option, "framework_name", _text),
        eligible=_boolean(option, "eligible"),
        exclusion_reason=_optional(option, "exclusion_reason", _reason),
        is_main_app=_boolean(option, "is_main_app"),
        pickable=_boolean(option, "pickable"),
        exclusion_label=_optional(option, "exclusion_label", _text),
        is_run_app=_boolean(option, "is_run_app"),
    )


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("Wizard app selection must be an object")
    return value


def _list(mapping: Mapping[str, object], key: str) -> list[object]:
    value = mapping.get(key)
    if not isinstance(value, list):
        raise ValueError(f"Wizard app selection field {key!r} must be a list")
    return value


def _boolean(mapping: Mapping[str, object], key: str) -> bool:
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"Wizard app selection field {key!r} must be a boolean")
    return value


def _text(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"Wizard app selection field {key!r} must be a string")
    return value[:WIZARD_APP_SELECTION_TEXT_MAX_LENGTH]


def _reason(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or len(value) > WIZARD_REASON_MAX_LENGTH or _REASON.fullmatch(value) is None:
        raise ValueError(f"Wizard app selection field {key!r} must be a reason")
    return value


def _path(mapping: Mapping[str, object], key: str) -> str:
    # The path becomes an argument of the wizard's command, so it must read as a relative path and nothing else.
    value = mapping.get(key)
    if (
        not isinstance(value, str)
        or not value
        or len(value) > WIZARD_APP_PATH_MAX_LENGTH
        or value.startswith(("-", "/"))
        or ".." in value.split("/")
        or _CONTROL_CHARACTER.search(value) is not None
    ):
        raise ValueError(f"Wizard app selection field {key!r} must be a path inside the workspace")
    return value


def _optional(mapping: Mapping[str, object], key: str, read: Callable[[Mapping[str, object], str], T]) -> T | None:
    return None if mapping.get(key) is None else read(mapping, key)

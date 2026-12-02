from datetime import UTC, datetime, timedelta

import pytest

from pydantic import JsonValue

from products.wizard.backend.facade.enums import WizardProjectPickedBy
from products.wizard.backend.facade.errors import WizardProjectNotPickableError, WizardProjectSelectionNotPendingError
from products.wizard.backend.logic.runs.project_selection import (
    answer,
    selection_from_discovery,
    selection_from_record,
    selection_to_record,
    settle,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _project(path: str, **over: object) -> dict[str, object]:
    return {
        "path": path,
        "framework": "nextjs",
        "framework_name": "Next.js",
        "eligible": True,
        "exclusion_reason": None,
        "exclusion_label": None,
        "is_main_app": False,
        "pickable": False,
        "is_run_project": False,
        **over,
    }


ROOT = _project(".", eligible=False, exclusion_reason="workspace-root", exclusion_label="Root", is_run_project=True)
LIBRARY = _project("packages/ui", eligible=False, exclusion_reason="library", exclusion_label="A library")
NOTHING = {"reason": "library", "message": "This repository holds a library, so there is nothing to set up."}


def _result(projects: list[dict[str, object]], *, default: str, has_choice: bool, nothing: object = None) -> dict:
    return {
        "program_id": "posthog-integration",
        "selection": {"projects": projects, "default_project": default, "has_choice": has_choice},
        "nothing_to_set_up": nothing,
    }


@pytest.mark.parametrize(
    ("result", "waits", "selected", "picked_by", "reason"),
    [
        pytest.param(
            _result([_project(".", is_run_project=True)], default=".", has_choice=False),
            False,
            ".",
            WizardProjectPickedBy.DEFAULT,
            None,
            id="one project: the run takes it",
        ),
        pytest.param(
            _result([ROOT, _project("apps/web"), _project("apps/api")], default="apps/web", has_choice=True),
            True,
            None,
            None,
            None,
            id="a choice: the run waits",
        ),
        pytest.param(
            _result([LIBRARY], default="packages/ui", has_choice=False, nothing=NOTHING),
            False,
            None,
            None,
            "library",
            id="nothing to set up and nothing to pick",
        ),
        pytest.param(
            _result([ROOT, LIBRARY], default=".", has_choice=True, nothing=NOTHING),
            True,
            None,
            None,
            "library",
            id="nothing to set up, yet the start folder can be picked",
        ),
    ],
)
def test_the_discovery_result_decides_whether_the_run_waits(
    result: dict, waits: bool, selected: str | None, picked_by: WizardProjectPickedBy | None, reason: str | None
) -> None:
    selection = selection_from_discovery(result, NOW)

    assert selection is not None
    assert selection.expires_at == (NOW + timedelta(seconds=300) if waits else None)
    assert selection.selected_project == selected
    assert selection.picked_by == picked_by
    assert selection.nothing_to_set_up_reason == reason
    assert selection_from_record(selection_to_record(selection)) == selection


def test_a_program_that_picks_no_project_has_no_selection() -> None:
    assert (
        selection_from_discovery({"program_id": "warehouse", "selection": None, "nothing_to_set_up": None}, NOW) is None
    )


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(_result([_project("../outside")], default="../outside", has_choice=False), id="path leaves"),
        pytest.param(_result([_project("--base-url")], default="--base-url", has_choice=False), id="path is a flag"),
        pytest.param(_result([_project("/etc")], default="/etc", has_choice=False), id="absolute path"),
        pytest.param(_result([_project("apps/web")], default="apps/api", has_choice=False), id="unlisted default"),
        pytest.param(
            _result([_project(f"apps/{index}") for index in range(26)], default="apps/0", has_choice=True),
            id="too many projects",
        ),
        pytest.param(
            _result([LIBRARY], default="packages/ui", has_choice=False, nothing={"reason": "No", "message": "x"}),
            id="reason is not a code",
        ),
        pytest.param([], id="not an object"),
    ],
)
def test_a_discovery_result_that_cannot_be_trusted_is_refused(result: JsonValue) -> None:
    with pytest.raises(ValueError):
        selection_from_discovery(result, NOW)


def test_a_pick_settles_the_selection_and_clears_nothing_to_set_up() -> None:
    waiting = selection_from_discovery(_result([ROOT, LIBRARY], default=".", has_choice=True, nothing=NOTHING), NOW)
    assert waiting is not None

    picked = answer(waiting, ".")

    assert (picked.selected_project, picked.picked_by, picked.expires_at) == (".", WizardProjectPickedBy.PERSON, None)
    assert picked.nothing_to_set_up_reason is None
    with pytest.raises(WizardProjectNotPickableError):
        answer(waiting, "packages/ui")
    with pytest.raises(WizardProjectNotPickableError):
        answer(waiting, "apps/unlisted")
    with pytest.raises(WizardProjectSelectionNotPendingError):
        answer(picked, ".")


@pytest.mark.parametrize(
    ("nothing", "selected", "picked_by"),
    [(None, "apps/web", WizardProjectPickedBy.DEFAULT), (NOTHING, None, None)],
)
def test_a_wait_nobody_answers_ends_on_the_default_or_on_nothing_to_set_up(
    nothing: object, selected: str | None, picked_by: WizardProjectPickedBy | None
) -> None:
    waiting = selection_from_discovery(
        _result([ROOT, _project("apps/web")], default="apps/web", has_choice=True, nothing=nothing), NOW
    )
    assert waiting is not None

    settled = settle(waiting)

    assert (settled.selected_project, settled.picked_by, settled.expires_at) == (selected, picked_by, None)
    assert settle(settled) == settled


def test_a_stored_record_that_cannot_be_read_is_no_selection() -> None:
    assert selection_from_record({"program_id": "posthog-integration", "projects": "none"}) is None

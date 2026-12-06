"""Facade for today. The only module other products and the presentation layer import."""

from django.utils import timezone

from posthog.models import Team, User

from products.signals.backend.facade import api as signals

from ..feature_flags import (
    is_enabled_for as is_enabled_for,
    is_places_enabled_for as is_places_enabled_for,
    is_seasonal_checklist_enabled_for,
    is_wrapped_enabled_for,
    may_ask_jev as may_ask_jev,
)
from ..logic import (
    code_excerpts,
    figure_sources,
    highlights,
    places,
    pulse_pins,
    report_page as report_pages,
)
from ..logic.jev import GatewayJev
from ..logic.seasonal_checklist import clear_progress, save_progress, seasonal_checklist
from ..logic.wrapped import lifecycle as wrapped
from . import contracts


def delete_highlights_for_teams(team_ids: list[int]) -> None:
    """Remove every highlights row of the given teams. Called from team deletion, which no foreign key covers."""
    highlights.delete_for_teams(team_ids)
    places.delete_for_teams(team_ids)
    wrapped.delete_for_teams(team_ids)


def _jev(team: Team, user: User, model: str | None = None) -> GatewayJev:
    return GatewayJev(team_id=team.id, distinct_id=str(user.distinct_id), model=model)


def report_key_clauses(
    *, team: Team, user: User, report_id: str, include_impact: bool
) -> contracts.ReportKeyClauses | None:
    page = signals.report_page_source(team=team, report_id=report_id, with_signals=False)
    return report_pages.key_clauses(page, include_impact, _jev(team, user)) if page is not None else None


def pick_code_excerpt(*, team: Team, user: User, finding: str, excerpts: list[str]) -> int | None:
    return code_excerpts.which_excerpt(finding, excerpts, _jev(team, user))


def report_page(*, team: Team, report_id: str) -> contracts.ReportPage | None:
    source = report_pages.page_source(team=team, report_id=report_id)
    return report_pages.report_page(source) if source is not None else None


def report_figure_marks(*, team: Team, user: User, report_id: str) -> list[contracts.FigureMark] | None:
    page = signals.report_page_source(team=team, report_id=report_id)
    if page is None:
        return None
    artefacts = signals.report_agent_texts(team=team, report_id=report_id, types=figure_sources.RESEARCH_TYPES)
    return report_pages.figure_marks(page, artefacts, _jev(team, user, figure_sources.FIGURE_MODEL))


def get_highlights(
    *, team: Team, user: User, scopes: frozenset[str] | None, refresh: bool = False
) -> contracts.Highlights:
    return highlights.get_highlights(team=team, user=user, scopes=scopes, refresh=refresh)


def get_pulse_pins(*, team: Team, user: User, scopes: frozenset[str] | None) -> contracts.PulsePins:
    choices = pulse_pins.get_choices(team=team, user_id=user.id, scopes=scopes)
    return contracts.PulsePins(
        pins=choices.pins,
        hidden=pulse_pins.named_hidden(team=team, user=user, keys=choices.hidden, scopes=scopes),
    )


def set_pulse_pins(
    *, team: Team, user: User, pins: list[contracts.PulsePin], scopes: frozenset[str] | None
) -> contracts.PulsePins:
    pulse_pins.set_pins(team=team, user_id=user.id, pins=pins)
    return get_pulse_pins(team=team, user=user, scopes=scopes)


def set_hidden_pulse_numbers(
    *, team: Team, user: User, keys: list[str], scopes: frozenset[str] | None
) -> contracts.HiddenPulseNumbers:
    kept = pulse_pins.set_hidden(team=team, user_id=user.id, keys=keys)
    return contracts.HiddenPulseNumbers(hidden=pulse_pins.named_hidden(team=team, user=user, keys=kept, scopes=scopes))


def get_seasonal_checklist(
    *, team: Team, user: User, scopes: frozenset[str] | None, project_owner_access: bool
) -> contracts.SeasonalChecklist | None:
    if not is_seasonal_checklist_enabled_for(user, team):
        return None
    return seasonal_checklist(team, user, timezone.now(), scopes=scopes, project_owner_access=project_owner_access)


def set_seasonal_progress(
    *, team: Team, user: User, campaign: str, completed_keys: list[str], dismissed: bool
) -> contracts.SeasonalProgress | None:
    """Save the items the person ticked and whether they hid the checklist. None when the checklist is off or the
    campaign is not the active one. Unknown item keys are dropped."""
    if not is_seasonal_checklist_enabled_for(user, team):
        return None
    return save_progress(
        team, user, timezone.now(), campaign=campaign, completed_keys=completed_keys, dismissed=dismissed
    )


def reset_seasonal_progress(*, team: Team, user: User) -> bool:
    """Forget the person's ticks and the hidden state for the active campaign. False when the checklist is off."""
    if not is_seasonal_checklist_enabled_for(user, team):
        return False
    return clear_progress(team, user, timezone.now())


def get_wrapped(*, team: Team, user: User) -> contracts.Wrapped | None:
    """The project's Wrapped for the year and how far it is. None when the person is not offered a Wrapped."""
    if not is_wrapped_enabled_for(user, team):
        return None
    return wrapped.get_wrapped(team)


def generate_wrapped(*, team: Team, user: User) -> contracts.Wrapped | None:
    """Start the project's Wrapped unless one is computing or ready. None when the person is not offered a Wrapped."""
    if not is_wrapped_enabled_for(user, team):
        return None
    return wrapped.generate_wrapped(team, user)


def wrapped_audio(*, team: Team, user: User, line: str) -> bytes | None:
    """The MP3 of one narration line of the ready Wrapped. None when the person is not offered a Wrapped or the
    script has no recording for that line."""
    if not is_wrapped_enabled_for(user, team):
        return None
    return wrapped.read_audio(team, line)


get_places = places.get_places
replace_places = places.replace_places
set_rail_display = places.set_rail_display
reset_places = places.reset_places
create_place = places.create_place
update_place = places.update_place
delete_place = places.delete_place
add_place_items = places.add_items
update_place_item = places.update_item
remove_place_item = places.remove_item
move_place_item = places.move_item
set_place_icon = places.set_icon

import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from django.db import IntegrityError, transaction

from pydantic import TypeAdapter, ValidationError

from posthog.models import Team

from ..facade import contracts
from ..facade.enums import PlaceItemKind, RailDisplay
from ..models import TodayPlaces

MAX_PLACES = 40
MAX_ITEMS_PER_PLACE = 150
MAX_LABEL_LENGTH = 120
MAX_HREF_LENGTH = 2000

_PLACES = TypeAdapter(list[contracts.Place])


def get_places(*, team: Team, user_id: int) -> contracts.Places:
    row = _row(team, user_id)
    if row is None:
        return contracts.Places(places=None, rail_display=RailDisplay.ICONS_AND_LABELS, version=0)
    return _from_row(row)


def replace_places(
    *,
    team: Team,
    user_id: int,
    places: list[contracts.Place] | None,
    rail_display: RailDisplay,
    base_version: int,
) -> contracts.Places:
    if places is not None:
        _check(places)
    with transaction.atomic():
        row = _locked_row(team, user_id)
        current = row.version if row is not None else 0
        if current != base_version:
            raise contracts.PlacesConflict(
                _from_row(row) if row is not None else get_places(team=team, user_id=user_id)
            )
        return _save(team, user_id, row, places, rail_display)


def set_rail_display(*, team: Team, user_id: int, rail_display: RailDisplay) -> contracts.Places:
    with transaction.atomic():
        row = _locked_row(team, user_id)
        places = _from_row(row).places if row is not None else None
        return _save(team, user_id, row, places, rail_display)


def reset_places(*, team: Team, user_id: int) -> contracts.Places:
    with transaction.atomic():
        row = _locked_row(team, user_id)
        display = RailDisplay(row.rail_display) if row is not None else RailDisplay.ICONS_AND_LABELS
        return _save(team, user_id, row, None, display)


def create_place(
    *,
    team: Team,
    user_id: int,
    name: str,
    icon: str,
    items: list[contracts.PlaceItemDraft],
    link: contracts.PlaceLinkTarget | None,
    position: int | None,
    show_pinned: bool,
    show_recents: bool,
    all_products: bool,
) -> contracts.Place:
    if link is not None:
        _check_href(link.href)
    place = contracts.Place(
        id=_new_id(),
        name=_label(name),
        icon=icon,
        items=[] if link is not None else [_item(draft) for draft in items],
        show_pinned=False if link is not None else show_pinned,
        show_recents=False if link is not None else show_recents,
        all_products=False if link is not None else all_products,
        link=link,
    )

    def change(places: list[contracts.Place]) -> list[contracts.Place]:
        if link is not None and any(other.link is not None and other.link.href == link.href for other in places):
            raise contracts.PlacesInvalid(f"A link tile for {link.href} is already on the rail.")
        return _insert(places, place, position)

    _edit(team, user_id, change)
    return place


def update_place(
    *, team: Team, user_id: int, place_id: str, changes: dict[str, Any], position: int | None
) -> contracts.Place:
    if "name" in changes:
        changes = {**changes, "name": _label(changes["name"])}
    updated: list[contracts.Place] = []

    def change(places: list[contracts.Place]) -> list[contracts.Place]:
        place = replace(_find(places, place_id), **changes)
        updated.append(place)
        rest = [candidate if candidate.id != place_id else place for candidate in places]
        if position is None:
            return rest
        return _insert([candidate for candidate in rest if candidate.id != place_id], place, position)

    _edit(team, user_id, change)
    return updated[0]


def delete_place(*, team: Team, user_id: int, place_id: str) -> None:
    def change(places: list[contracts.Place]) -> list[contracts.Place]:
        _find(places, place_id)
        return [place for place in places if place.id != place_id]

    _edit(team, user_id, change)


def add_items(
    *, team: Team, user_id: int, place_id: str, items: list[contracts.PlaceItemDraft], position: int | None
) -> contracts.Place:
    new_items = [_item(draft) for draft in items]
    return _change_place(
        team,
        user_id,
        place_id,
        lambda place: replace(place, items=_insert_many(_link_place_check(place).items, new_items, position)),
    )


def update_item(*, team: Team, user_id: int, place_id: str, item_id: str, changes: dict[str, Any]) -> contracts.Place:
    def apply(item: contracts.PlaceItem) -> contracts.PlaceItem:
        if "label" in changes and item.kind == PlaceItemKind.LINK:
            return replace(item, name=_label(changes["label"]), **{k: v for k, v in changes.items() if k != "label"})
        if "label" in changes:
            return replace(item, **{**changes, "label": _label(changes["label"])})
        return replace(item, **changes)

    return _change_place(
        team,
        user_id,
        place_id,
        lambda place: replace(
            place,
            items=[apply(item) if item.id == item_id else item for item in place.items]
            if any(item.id == item_id for item in place.items)
            else _missing_item(item_id),
        ),
    )


def remove_item(*, team: Team, user_id: int, place_id: str, item_id: str) -> contracts.Place:
    def apply(place: contracts.Place) -> contracts.Place:
        if not any(item.id == item_id for item in place.items):
            _missing_item(item_id)
        return replace(place, items=[item for item in place.items if item.id != item_id])

    return _change_place(team, user_id, place_id, apply)


def move_item(
    *,
    team: Team,
    user_id: int,
    place_id: str,
    item_id: str,
    to_place_id: str | None,
    position: int | None,
    copy: bool,
) -> contracts.Place:
    target_id = to_place_id or place_id
    moved: list[contracts.Place] = []

    def change(places: list[contracts.Place]) -> list[contracts.Place]:
        source = _find(places, place_id)
        item = next((candidate for candidate in source.items if candidate.id == item_id), None)
        if item is None:
            _missing_item(item_id)
        assert item is not None
        target = _link_place_check(_find(places, target_id))
        placed = replace(item, id=_new_id()) if copy else item
        result: list[contracts.Place] = []
        for place in places:
            items = place.items
            if place.id == place_id and not copy:
                items = [candidate for candidate in items if candidate.id != item_id]
            if place.id == target.id:
                items = _insert(items, placed, position)
            updated = replace(place, items=items)
            if place.id == target.id:
                moved.append(updated)
            result.append(updated)
        return result

    _edit(team, user_id, change)
    return moved[0]


def delete_for_teams(team_ids: list[int]) -> None:
    TodayPlaces.objects.unscoped().filter(team_id__in=team_ids).delete()


def _change_place(
    team: Team, user_id: int, place_id: str, apply: Callable[[contracts.Place], contracts.Place]
) -> contracts.Place:
    changed: list[contracts.Place] = []

    def change(places: list[contracts.Place]) -> list[contracts.Place]:
        place = apply(_find(places, place_id))
        changed.append(place)
        return [place if candidate.id == place_id else candidate for candidate in places]

    _edit(team, user_id, change)
    return changed[0]


def _edit(team: Team, user_id: int, change: Callable[[list[contracts.Place]], list[contracts.Place]]) -> None:
    with transaction.atomic():
        row = _locked_row(team, user_id)
        current = _from_row(row) if row is not None else None
        if current is None or current.places is None:
            raise contracts.PlacesNotStarted()
        places = change(list(current.places))
        _check(places)
        _save(team, user_id, row, places, current.rail_display)


def _check(places: list[contracts.Place]) -> None:
    if len(places) > MAX_PLACES:
        raise contracts.PlacesInvalid(f"A rail holds at most {MAX_PLACES} places.")
    if len({place.id for place in places}) != len(places):
        raise contracts.PlacesInvalid("Two places share an id.")
    for place in places:
        if len(place.items) > MAX_ITEMS_PER_PLACE:
            raise contracts.PlacesInvalid(f"A place holds at most {MAX_ITEMS_PER_PLACE} items.")
        if place.link is not None:
            _check_href(place.link.href)
        for item in place.items:
            if item.kind == PlaceItemKind.LINK:
                _check_href(item.href)


def _check_href(href: str | None) -> None:
    if not href or not href.startswith("/") or href.startswith("//") or "\\" in href:
        raise contracts.PlacesInvalid("A link must be a path inside PostHog that starts with /, such as /insights.")
    if len(href) > MAX_HREF_LENGTH:
        raise contracts.PlacesInvalid(f"A link is at most {MAX_HREF_LENGTH} characters.")


def _item(draft: contracts.PlaceItemDraft) -> contracts.PlaceItem:
    if draft.kind == PlaceItemKind.SECTION:
        return contracts.PlaceItem(id=_new_id(), kind=PlaceItemKind.SECTION, label=_label(draft.label))
    _check_href(draft.href)
    return contracts.PlaceItem(
        id=_new_id(),
        kind=PlaceItemKind.LINK,
        label=_label(draft.label),
        href=draft.href,
        type=draft.type,
        icon=draft.icon,
    )


def _link_place_check(place: contracts.Place) -> contracts.Place:
    if place.link is not None:
        raise contracts.PlacesInvalid(
            f"{place.name} is a link on the rail and holds no items. Pick a place with a sidebar."
        )
    return place


def _find(places: list[contracts.Place], place_id: str) -> contracts.Place:
    for place in places:
        if place.id == place_id:
            return place
    raise contracts.PlaceNotFound(f"No place with id {place_id}.")


def _missing_item(item_id: str) -> Any:
    raise contracts.PlaceNotFound(f"No item with id {item_id} in this place.")


def _insert(values: list[Any], value: Any, position: int | None) -> list[Any]:
    return _insert_many(values, [value], position)


def _insert_many(values: list[Any], new: list[Any], position: int | None) -> list[Any]:
    at = len(values) if position is None else max(0, min(position, len(values)))
    return [*values[:at], *new, *values[at:]]


def _label(value: str) -> str:
    label = value.strip()[:MAX_LABEL_LENGTH]
    if not label:
        raise contracts.PlacesInvalid("A name cannot be empty.")
    return label


def _new_id() -> str:
    return f"p{uuid.uuid4().hex[:12]}"


def _row(team: Team, user_id: int) -> TodayPlaces | None:
    return TodayPlaces.objects.for_team(_canonical(team), canonical=True).filter(user_id=user_id).first()


def _locked_row(team: Team, user_id: int) -> TodayPlaces | None:
    return (
        TodayPlaces.objects.for_team(_canonical(team), canonical=True)
        .select_for_update()
        .filter(user_id=user_id)
        .first()
    )


def _from_row(row: TodayPlaces) -> contracts.Places:
    try:
        places = None if row.places is None else _PLACES.validate_python(row.places)
    except ValidationError:
        places = None
    try:
        display = RailDisplay(row.rail_display)
    except ValueError:
        display = RailDisplay.ICONS_AND_LABELS
    return contracts.Places(places=places, rail_display=display, version=row.version)


def _save(
    team: Team,
    user_id: int,
    row: TodayPlaces | None,
    places: list[contracts.Place] | None,
    rail_display: RailDisplay,
) -> contracts.Places:
    stored = None if places is None else _PLACES.dump_python(places, mode="json")
    if row is None:
        try:
            with transaction.atomic():
                row = TodayPlaces.objects.for_team(_canonical(team), canonical=True).create(
                    team_id=_canonical(team), user_id=user_id, places=stored, rail_display=rail_display.value, version=1
                )
        except IntegrityError:
            raise contracts.PlacesConflict(get_places(team=team, user_id=user_id))
        return _from_row(row)
    row.places = stored
    row.rail_display = rail_display.value
    row.version += 1
    row.save(update_fields=["places", "rail_display", "version", "updated_at"])
    return _from_row(row)


def _canonical(team: Team) -> int:
    return team.parent_team_id or team.id

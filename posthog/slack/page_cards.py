from collections.abc import Callable, Mapping
from typing import Protocol
from uuid import UUID

from posthog.dataclasses import frozen


class PagePreview(Protocol):
    @property
    def title(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def url(self) -> str: ...
    @property
    def image_url(self) -> str: ...
    @property
    def image_alt(self) -> str: ...


class PageGate(Protocol):
    def __call__(self, *, team_id: int, organization_id: UUID, distinct_id: str) -> bool: ...


@frozen
class PageCard:
    label: str
    enabled: PageGate
    preview: Callable[[], PagePreview]


_page_cards: dict[str, PageCard] = {}


def register_page_card(path: str, card: PageCard) -> None:
    _page_cards[path] = card


def page_cards() -> Mapping[str, PageCard]:
    return _page_cards

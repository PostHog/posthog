from uuid import UUID

from posthog.slack.page_cards import PageCard, PagePreview, register_page_card


def _advent_calendar_enabled(*, team_id: int, organization_id: UUID, distinct_id: str) -> bool:
    from products.workflows.backend.facade.advent_calendar import advent_calendar_enabled  # noqa: PLC0415

    return advent_calendar_enabled(team_id=team_id, organization_id=organization_id, distinct_id=distinct_id)


def _advent_link_preview() -> PagePreview:
    from products.workflows.backend.facade.advent_calendar import advent_link_preview  # noqa: PLC0415

    return advent_link_preview()


def connect() -> None:
    register_page_card(
        "/workflows/advent",
        PageCard(label="Workflows", enabled=_advent_calendar_enabled, preview=_advent_link_preview),
    )

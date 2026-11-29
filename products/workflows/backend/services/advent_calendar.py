from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q

from posthog.models.user import User
from posthog.permissions import posthog_feature_flag_enabled

from products.workflows.backend.facade.contracts import (
    AdventCalendarDoorOpenResult,
    AdventCalendarQuestionResult,
    AdventCalendarShare,
    AdventLinkPreview,
)
from products.workflows.backend.facade.enums import AdventCalendarDay, AdventCalendarOption
from products.workflows.backend.models.advent_calendar_answer import AdventCalendarAnswer
from products.workflows.backend.models.advent_calendar_door_open import AdventCalendarDoorOpen

ADVENT_CALENDAR_YEAR = 2026
ADVENT_CALENDAR_FLAG = "workflows-advent-calendar"

ADVENT_CALENDAR_QUESTIONS: Mapping[AdventCalendarDay, tuple[AdventCalendarOption, ...]] = {
    AdventCalendarDay.FAVORITE_FOUNDER: (AdventCalendarOption.JAMES, AdventCalendarOption.TIM),
    AdventCalendarDay.PINEAPPLE_ON_PIZZA: (AdventCalendarOption.YES, AdventCalendarOption.NO),
    AdventCalendarDay.TABS_OR_SPACES: (AdventCalendarOption.TABS, AdventCalendarOption.SPACES),
    AdventCalendarDay.DARK_OR_LIGHT_MODE: (AdventCalendarOption.DARK, AdventCalendarOption.LIGHT),
    AdventCalendarDay.SHIP_ON_A_FRIDAY: (AdventCalendarOption.YES, AdventCalendarOption.NO),
    AdventCalendarDay.COFFEE_OR_TEA: (AdventCalendarOption.COFFEE, AdventCalendarOption.TEA),
}


def advent_calendar_enabled(*, team_id: int, organization_id: UUID, distinct_id: str) -> bool:
    return posthog_feature_flag_enabled(
        ADVENT_CALENDAR_FLAG,
        distinct_id,
        organization_id=organization_id,
        team_id=team_id,
        only_evaluate_locally=True,
    )


def advent_link_preview() -> AdventLinkPreview:
    return AdventLinkPreview(
        title="A very merry PostHog",
        description=(
            "The Workflows advent calendar. Open each door on its day until December 24 "
            "to collect a raffle ticket. Some doors ask a question."
        ),
        url="https://app.posthog.com/workflows/advent",
        image_url=f"{settings.SITE_URL}/static/workflows/advent-link-preview.png",
        image_alt="The closed doors of the Workflows advent calendar under the title A very merry PostHog",
        image_width=1200,
        image_height=630,
    )


def answer_advent_calendar(
    user_id: int, day: AdventCalendarDay, option: AdventCalendarOption
) -> list[AdventCalendarQuestionResult]:
    with transaction.atomic():
        if User.objects.select_for_update(no_key=True).filter(pk=user_id).exists():
            AdventCalendarAnswer.objects.get_or_create(user_id=user_id, day=day, defaults={"option": option})
    return advent_calendar_results(user_id)


def open_advent_calendar_door(
    user_id: int, day: int, hoggy: str, utc_offset_minutes: int
) -> AdventCalendarDoorOpenResult | None:
    with transaction.atomic():
        if not User.objects.select_for_update(no_key=True).filter(pk=user_id).exists():
            return None
        door_open, created = AdventCalendarDoorOpen.objects.get_or_create(
            user_id=user_id, day=day, defaults={"hoggy": hoggy, "utc_offset_minutes": utc_offset_minutes}
        )
    ticket_days = advent_calendar_ticket_days(user_id)
    return AdventCalendarDoorOpenResult(
        day=door_open.day,
        opened_at=door_open.opened_at,
        ticket_days=ticket_days,
        ticket_earned=created and door_open.day in ticket_days,
    )


def advent_calendar_ticket_days(user_id: int) -> tuple[int, ...]:
    opens = AdventCalendarDoorOpen.objects.filter(user_id=user_id).values_list("day", "opened_at", "utc_offset_minutes")
    return tuple(sorted(day for day, opened_at, offset in opens if _opened_on_its_day(day, opened_at, offset)))


def _opened_on_its_day(day: int, opened_at: datetime, utc_offset_minutes: int) -> bool:
    local = opened_at.astimezone(UTC) + timedelta(minutes=utc_offset_minutes)
    return (local.year, local.month, local.day) == (ADVENT_CALENDAR_YEAR, 12, day)


def advent_calendar_results(user_id: int) -> list[AdventCalendarQuestionResult]:
    rows = AdventCalendarAnswer.objects.values("day", "option").annotate(
        count=Count("id"), own=Count("id", filter=Q(user_id=user_id))
    )
    counts = {(row["day"], row["option"]): row["count"] for row in rows}
    own_answers = {row["day"]: AdventCalendarOption(row["option"]) for row in rows if row["own"]}
    return [
        AdventCalendarQuestionResult(
            day=day,
            answer=own_answers.get(day),
            shares=_shares({option: counts.get((day, option), 0) for option in options}),
        )
        for day, options in ADVENT_CALENDAR_QUESTIONS.items()
    ]


def _shares(counts: Mapping[AdventCalendarOption, int]) -> tuple[AdventCalendarShare, ...]:
    total = sum(counts.values())
    return tuple(
        AdventCalendarShare(option=option, share=round(count * 100 / total) if total else 0)
        for option, count in counts.items()
    )

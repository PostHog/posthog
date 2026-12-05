from datetime import UTC, timedelta
from uuid import UUID

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from rest_framework.exceptions import ValidationError

from products.hogs.backend.facade.contracts import TopicBudget
from products.hogs.backend.models import Topic
from products.tasks.backend.facade.billing import get_task_runs_spend

BUDGET_USED = "The weekly budget is used."


class BudgetUsed(ValidationError):
    pass


def weekly_limit(topic: Topic) -> float | None:
    return topic.state.get("topic", {}).get("budget", {}).get("weekly_usd")


def week_spend(topic: Topic) -> TopicBudget:
    now = timezone.now().astimezone(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    end = start + timedelta(days=7)
    key = f"hogs:week-spend:{topic.team_id}:{topic.pk}:{start.date()}"

    def totals() -> tuple[int, bool]:
        run_ids = set(topic.turns.values_list("run_id", flat=True)) | set(
            topic.board_runs.values_list("run_id", flat=True)
        )
        runs = (
            [
                run
                for run in get_task_runs_spend(team_id=topic.team_id, run_ids=run_ids)
                if start <= run.created_at < end
            ]
            if run_ids
            else []
        )
        return (
            sum((run.cost_microusd or 0) + run.compute_cost_microusd for run in runs),
            all(run.complete and run.cost_microusd is not None for run in runs),
        )

    amount, complete = cache.get_or_set(key, totals, timeout=60)
    return TopicBudget(
        spent_usd=amount / 1_000_000,
        limit_usd=weekly_limit(topic),
        complete=complete,
        week_start=start,
        resets_at=end,
    )


def budget_blocked(topic: Topic) -> bool:
    limit = weekly_limit(topic)
    return limit is not None and (limit == 0 or week_spend(topic).spent_usd >= limit)


def check_budget(topic: Topic) -> None:
    if budget_blocked(topic):
        raise BudgetUsed(BUDGET_USED)


def chat_budget_reply(topic: Topic) -> str:
    resets_at = week_spend(topic).resets_at
    return f"{BUDGET_USED} It resets on Monday, {resets_at.strftime('%B')} {resets_at.day}, at 00:00 UTC."


def task_budget_refusal(task_id: str, team_id: int, user_id: int | None) -> str | None:
    key = UUID(task_id)
    topics = Topic.objects.for_team(team_id).filter(deleted=False)
    if user_id is not None:
        topics = topics.filter(owner_id=user_id)
    topic = topics.filter(Q(conversation_id=key) | Q(board_runs__task_id=key)).first()
    return BUDGET_USED if topic is not None and budget_blocked(topic) else None

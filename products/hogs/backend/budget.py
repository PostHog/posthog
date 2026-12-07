from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from rest_framework.exceptions import ValidationError

from products.hogs.backend.facade.contracts import TopicBudget
from products.hogs.backend.models import Topic
from products.hogs.backend.scout_registry import owned_scouts, scout_team_id
from products.signals.backend.facade import api as signals
from products.tasks.backend.facade.billing import get_task_runs_spend

BUDGET_USED = "The weekly budget is used."
SCOUT_COST_UNKNOWN = "Scout cost is not known yet."


class BudgetUsed(ValidationError):
    pass


def weekly_limit(topic: Topic) -> float | None:
    return topic.state.get("topic", {}).get("budget", {}).get("weekly_usd")


def _week_start() -> datetime:
    now = timezone.now().astimezone(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())


def _spend_key(topic: Topic, start: datetime) -> str:
    return f"hogs:week-spend:v2:{topic.team_id}:{topic.pk}:{start.date()}"


def invalidate_spend(topic: Topic) -> None:
    cache.delete(_spend_key(topic, _week_start()))


def week_spend(topic: Topic) -> TopicBudget:
    start = _week_start()
    end = start + timedelta(days=7)

    def totals() -> tuple[int, bool, bool]:
        chat = set(topic.turns.filter(created_at__gte=start, created_at__lt=end).values_list("run_id", flat=True))
        local_ids = chat | set(topic.board_runs.values_list("run_id", flat=True))
        skills = topic.state.get("scout_registry", {}).keys() | {scout.skill_name for scout in owned_scouts(topic)}
        canonical_id = scout_team_id(topic)
        scouts = signals.scout_runs_for_skills(canonical_id, skills, start=start, end=end) if skills else []
        scout_ids = {run.task_run_id for run in scouts}
        run_ids = local_ids | scout_ids if canonical_id == topic.team_id else local_ids
        billed = get_task_runs_spend(team_id=topic.team_id, run_ids=run_ids) if run_ids else []
        if canonical_id != topic.team_id and scout_ids:
            billed.extend(get_task_runs_spend(team_id=canonical_id, run_ids=scout_ids))
        in_week = {run.run_id: run for run in billed if start <= run.created_at < end or run.run_id in scout_ids}
        amount = sum((run.cost_microusd or 0) + run.compute_cost_microusd for run in in_week.values())
        complete_run_ids = {run_id for run_id, run in in_week.items() if run.complete}
        scout_complete = scout_ids <= complete_run_ids
        return (
            amount,
            scout_complete and chat <= complete_run_ids and in_week.keys() <= complete_run_ids,
            scout_complete,
        )

    amount, complete, scout_complete = cache.get_or_set(_spend_key(topic, start), totals, timeout=60)
    return TopicBudget(
        spent_usd=amount / 1_000_000,
        limit_usd=weekly_limit(topic),
        complete=complete,
        scout_cost_known=scout_complete,
        week_start=start,
        resets_at=end,
    )


def research_budget_reason(topic: Topic) -> str | None:
    limit = weekly_limit(topic)
    if limit is None:
        return None
    spend = week_spend(topic)
    if spend.spent_usd >= limit:
        return BUDGET_USED
    return None if spend.scout_cost_known else SCOUT_COST_UNKNOWN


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

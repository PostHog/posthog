from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from functools import cache, cached_property
from typing import TypeVar

from django.utils import timezone

from posthog.models import Team, User
from posthog.models.oauth import has_live_claude_app_oauth_access
from posthog.products import load_product_modules

from products.alerts.backend.facade.api import enabled_alerts_created_by
from products.product_analytics.backend.facade.api import recently_viewed_insights
from products.signals.backend.facade.inbox_status import InboxSetupState, InboxStatus, get_inbox_status

from ..facade.enums import SeasonalItemRule

MAX_ITEMS = 4
MIN_OPEN_ITEMS = 2
INSIGHT_VIEW_DAYS = 30
RECENT_INSIGHTS_SCANNED = 20
SOURCES_MODULE = "facade.today_seasonal"


FACTS_ATTRIBUTE = "SEASONAL_FACTS"


@cache
def declared_facts() -> dict[str, Callable[[Team, User], bool]]:
    readers: dict[str, Callable[[Team, User], bool]] = {}
    for module in load_product_modules(SOURCES_MODULE):
        for name, read in getattr(module, FACTS_ATTRIBUTE, {}).items():
            if isinstance(name, str) and callable(read):
                readers[name] = read
    return readers


class Facts:
    def __init__(self, team: Team, user: User) -> None:
        self.team = team
        self.user = user
        self._declared: dict[str, bool] = {}

    def declared(self, name: str) -> bool:
        if name not in self._declared:
            reader = declared_facts().get(name)
            self._declared[name] = bool(reader and reader(self.team, self.user))
        return self._declared[name]

    @property
    def uses_error_tracking(self) -> bool:
        return self.declared("error_tracking.has_issues")

    @property
    def has_new_issue_alert(self) -> bool:
        return self.declared("error_tracking.has_new_issue_alert")

    @cached_property
    def viewed_trends_insight(self) -> bool:
        since = timezone.now() - timedelta(days=INSIGHT_VIEW_DAYS)
        for insight in recently_viewed_insights(
            team_id=self.team.id, user_id=self.user.id, limit=RECENT_INSIGHTS_SCANNED
        ):
            viewed_at = getattr(insight, "last_viewed_at", None)
            query = insight.query or {}
            kind = (query.get("source") or {}).get("kind") or query.get("kind")
            if kind == "TrendsQuery" and viewed_at is not None and viewed_at >= since:
                return True
        return False

    @cached_property
    def has_insight_alert(self) -> bool:
        return bool(enabled_alerts_created_by(team_ids=[self.team.id], user_id=self.user.id))

    @cached_property
    def inbox(self) -> InboxStatus:
        return get_inbox_status(team_id=self.team.id, user_id=self.user.id)

    @property
    def has_partial_rollout(self) -> bool:
        return self.declared("feature_flags.has_partial_rollout")

    @property
    def partial_rollouts_scheduled(self) -> bool:
        return self.declared("feature_flags.partial_rollouts_scheduled")

    @property
    def has_running_experiment(self) -> bool:
        return self.declared("experiments.has_own_running_experiment")

    @cached_property
    def has_chat_connector(self) -> bool:
        return has_live_claude_app_oauth_access(self.user)


@dataclass(frozen=True)
class RuleResult:
    shown: bool
    done: bool | None = None


HIDDEN = RuleResult(shown=False)


class Rule(ABC):
    scopes: tuple[str, ...] = ()
    reads_project_owner: bool = False

    @abstractmethod
    def evaluate(self, facts: Facts) -> RuleResult: ...


class _Always(Rule):
    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True)


class _ErrorAlerts(Rule):
    scopes = ("error_tracking:read",)

    def evaluate(self, facts: Facts) -> RuleResult:
        if not facts.uses_error_tracking:
            return HIDDEN
        return RuleResult(shown=True, done=facts.has_new_issue_alert)


class _MetricAlert(Rule):
    scopes = ("insight:read", "alert:read")

    def evaluate(self, facts: Facts) -> RuleResult:
        if not facts.viewed_trends_insight:
            return HIDDEN
        return RuleResult(shown=True, done=facts.has_insight_alert)


class _Scout(Rule):
    scopes = ("inbox:read",)
    reads_project_owner = True

    def evaluate(self, facts: Facts) -> RuleResult:
        if facts.inbox.setup_state == InboxSetupState.ACTIVE:
            return RuleResult(shown=True, done=True)
        if facts.inbox.setup_state == InboxSetupState.AI_DISABLED or not facts.inbox.can_configure:
            return HIDDEN
        return RuleResult(shown=True, done=False)


class _FlagsRollout(Rule):
    scopes = ("feature_flag:read",)

    def evaluate(self, facts: Facts) -> RuleResult:
        if not facts.has_partial_rollout:
            return HIDDEN
        return RuleResult(shown=True, done=facts.partial_rollouts_scheduled)


class _RunningExperiments(Rule):
    scopes = ("experiment:read",)

    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True) if facts.has_running_experiment else HIDDEN


class _ChatConnector(Rule):
    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True, done=facts.has_chat_connector)


RULES: dict[SeasonalItemRule, Rule] = {
    SeasonalItemRule.ALWAYS: _Always(),
    SeasonalItemRule.ERROR_ALERTS: _ErrorAlerts(),
    SeasonalItemRule.METRIC_ALERT: _MetricAlert(),
    SeasonalItemRule.SCOUT: _Scout(),
    SeasonalItemRule.FLAGS_ROLLOUT: _FlagsRollout(),
    SeasonalItemRule.RUNNING_EXPERIMENTS: _RunningExperiments(),
    SeasonalItemRule.CHAT_CONNECTOR: _ChatConnector(),
}


def evaluate(rule: str, facts: Facts, allowed: Callable[[Rule], bool] = lambda rule: True) -> RuleResult:
    if rule not in SeasonalItemRule.values:
        return HIDDEN
    found = RULES[SeasonalItemRule(rule)]
    return found.evaluate(facts) if allowed(found) else HIDDEN


T = TypeVar("T")


def select(candidates: Sequence[tuple[T, bool | None]]) -> list[tuple[T, bool | None]] | None:
    open_items = [candidate for candidate in candidates if candidate[1] is not True]
    done_items = [candidate for candidate in candidates if candidate[1] is True]
    picked = (open_items + done_items)[:MAX_ITEMS]
    if sum(1 for _, done in picked if done is not True) < MIN_OPEN_ITEMS:
        return None
    return picked

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from functools import cache, cached_property
from typing import TypeVar

from django.utils import timezone

from posthog.models import Team, User
from posthog.models.oauth import has_live_claude_chat_connector_oauth_access
from posthog.products import load_product_modules

from products.alerts.backend.facade.api import insight_ids_with_enabled_alerts
from products.product_analytics.backend.facade.api import recently_viewed_insights, viewable_insights_are_trends
from products.signals.backend.facade.inbox_status import InboxSetupState, get_inbox_status

from ..facade.enums import SeasonalItemRule
from .highlight_registry import SOURCES_MODULE

MAX_ITEMS = 4
MIN_ITEMS = 2
INSIGHT_VIEW_DAYS = 30
RECENT_INSIGHTS_SCANNED = 20
FACTS_ATTRIBUTE = "SEASONAL_FACTS"


class SeasonalFactsError(Exception):
    pass


@cache
def declared_facts() -> dict[str, Callable[[Team, User], bool]]:
    readers: dict[str, Callable[[Team, User], bool]] = {}
    for module in load_product_modules(SOURCES_MODULE):
        declared = getattr(module, FACTS_ATTRIBUTE, {})
        if not isinstance(declared, dict):
            raise SeasonalFactsError(f"{module.__name__}.{FACTS_ATTRIBUTE} must be a dict of fact readers")
        for name, read in declared.items():
            if not isinstance(name, str) or not callable(read):
                raise SeasonalFactsError(f"{module.__name__} declares {name!r}, which is not a usable fact reader")
            if name in readers:
                raise SeasonalFactsError(f"{module.__name__} declares the fact {name!r} that another product declares")
            readers[name] = read
    return readers


@dataclass(frozen=True)
class InboxState:
    setup_state: InboxSetupState
    can_configure: bool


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
        return self.declared("uses_error_tracking")

    @property
    def has_new_issue_alert(self) -> bool:
        return self.declared("has_new_issue_alert")

    @cached_property
    def recent_trends_insight_ids(self) -> list[int]:
        since = timezone.now() - timedelta(days=INSIGHT_VIEW_DAYS)
        recent = [
            insight
            for insight in recently_viewed_insights(
                team_id=self.team.id, user_id=self.user.id, limit=RECENT_INSIGHTS_SCANNED
            )
            if (viewed_at := getattr(insight, "last_viewed_at", None)) is not None and viewed_at >= since
        ]
        trends = viewable_insights_are_trends(
            team=self.team, user=self.user, short_ids=[insight.short_id for insight in recent]
        )
        return [insight.id for insight in recent if trends.get(insight.short_id)]

    @property
    def viewed_trends_insight(self) -> bool:
        return bool(self.recent_trends_insight_ids)

    @cached_property
    def has_insight_alert(self) -> bool:
        return bool(insight_ids_with_enabled_alerts(team_id=self.team.id, insight_ids=self.recent_trends_insight_ids))

    @cached_property
    def inbox(self) -> InboxState:
        status = get_inbox_status(team_id=self.team.id, user_id=self.user.id)
        return InboxState(setup_state=status.setup_state, can_configure=status.can_configure)

    @property
    def has_active_flags(self) -> bool:
        return self.declared("has_active_flags")

    @property
    def has_running_experiment(self) -> bool:
        return self.declared("has_running_experiment")

    @cached_property
    def has_chat_connector(self) -> bool:
        return has_live_claude_chat_connector_oauth_access(self.user)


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
    reads_project_owner = True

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


class _ActiveFlags(Rule):
    scopes = ("feature_flag:read",)
    reads_project_owner = True

    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True) if facts.has_active_flags else HIDDEN


class _RunningExperiments(Rule):
    scopes = ("experiment:read",)
    reads_project_owner = True

    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True) if facts.has_running_experiment else HIDDEN


class _ChatConnector(Rule):
    scopes = ("user:read",)

    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True, done=facts.has_chat_connector)


RULES: dict[SeasonalItemRule, Rule] = {
    SeasonalItemRule.ALWAYS: _Always(),
    SeasonalItemRule.ERROR_ALERTS: _ErrorAlerts(),
    SeasonalItemRule.METRIC_ALERT: _MetricAlert(),
    SeasonalItemRule.SCOUT: _Scout(),
    SeasonalItemRule.ACTIVE_FLAGS: _ActiveFlags(),
    SeasonalItemRule.RUNNING_EXPERIMENTS: _RunningExperiments(),
    SeasonalItemRule.CHAT_CONNECTOR: _ChatConnector(),
}


def evaluate(rule: str, facts: Facts) -> RuleResult:
    if rule not in SeasonalItemRule.values:
        return HIDDEN
    return RULES[SeasonalItemRule(rule)].evaluate(facts)


T = TypeVar("T")


def select(candidates: Sequence[tuple[T, bool | None]]) -> list[tuple[T, bool | None]] | None:
    open_items = [candidate for candidate in candidates if candidate[1] is not True]
    done_items = [candidate for candidate in candidates if candidate[1] is True]
    picked = (open_items + done_items)[:MAX_ITEMS]
    return picked if len(picked) >= MIN_ITEMS else None

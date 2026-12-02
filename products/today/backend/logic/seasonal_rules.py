from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from typing import Literal, TypeVar

from django.utils import timezone

from posthog.models import Team, User
from posthog.models.oauth import has_live_claude_chat_connector_oauth_access
from posthog.scopes.checks import scopes_not_covered

from products.alerts.backend.facade.api import insight_ids_with_enabled_alerts
from products.dashboards.backend.facade.api import home_dashboard_insights
from products.error_tracking.backend.facade.alerts import list_alerts, native_alerts_enabled
from products.error_tracking.backend.facade.api import issue_exists
from products.experiments.backend.facade.api import list_own_running_experiments
from products.experiments.backend.facade.contracts import RunningExperiment
from products.feature_flags.backend.facade.api import RollingOutFlag, flags_rolling_out_created_by
from products.product_analytics.backend.facade.api import recently_viewed_insights, viewable_insight_definitions
from products.signals.backend.facade.inbox_status import InboxSetupState, get_inbox_status

from ..facade.enums import SeasonalItemRule
from .pulse_pins import INSIGHT_PREFIX, get_choices

MAX_ITEMS = 4
MIN_ITEMS = 2
MAX_CHOICES = 3
INSIGHT_VIEW_DAYS = 30
RECENT_INSIGHTS_SCANNED = 20
HOME_TILES_SCANNED = 12
ISSUE_CREATED = "issue_created"
TRENDS_QUERY = "TrendsQuery"
UNTITLED_INSIGHT = "Untitled insight"

KeyInsightSource = Literal["pinned", "dashboard", "recent"]


@dataclass(frozen=True)
class InboxState:
    setup_state: InboxSetupState
    can_configure: bool


@dataclass(frozen=True)
class KeyInsight:
    id: int
    short_id: str
    name: str
    source: KeyInsightSource


class Facts:
    def __init__(self, team: Team, user: User, scopes: frozenset[str] | None = None) -> None:
        self.team = team
        self.user = user
        self.scopes = scopes

    @cached_property
    def uses_error_tracking(self) -> bool:
        return issue_exists(self.team.id)

    @cached_property
    def has_new_issue_alert(self) -> bool:
        alerts = list_alerts(self.team.id)
        return any(alert.enabled and ISSUE_CREATED in alert.triggers for alert in alerts) and native_alerts_enabled(
            self.team.id
        )

    @cached_property
    def key_trends_insights(self) -> list[KeyInsight]:
        candidates: dict[str, KeyInsightSource] = {}
        for short_id in self._pinned_insights():
            candidates.setdefault(short_id, "pinned")
        for short_id in self._home_dashboard_insights():
            candidates.setdefault(short_id, "dashboard")
        for short_id in self._recently_viewed_insights():
            candidates.setdefault(short_id, "recent")
        definitions = viewable_insight_definitions(team=self.team, user=self.user, short_ids=list(candidates))
        return [
            KeyInsight(id=definition.id, short_id=short_id, name=definition.name or UNTITLED_INSIGHT, source=source)
            for short_id, source in candidates.items()
            if (definition := definitions.get(short_id)) is not None
            and (definition.query.get("source") or {}).get("kind") == TRENDS_QUERY
        ][:MAX_CHOICES]

    def _pinned_insights(self) -> list[str]:
        pins = get_choices(team=self.team, user_id=self.user.id, scopes=self.scopes).pins
        return [pin.key.removeprefix(INSIGHT_PREFIX) for pin in pins if pin.key.startswith(INSIGHT_PREFIX)]

    def _home_dashboard_insights(self) -> list[str]:
        if self.scopes is not None and "*" not in self.scopes and scopes_not_covered(self.scopes, ("dashboard:read",)):
            return []
        home = home_dashboard_insights(team=self.team, user=self.user, limit=HOME_TILES_SCANNED)
        return [tile.insight_short_id for tile in home.tiles] if home is not None else []

    def _recently_viewed_insights(self) -> list[str]:
        since = timezone.now() - timedelta(days=INSIGHT_VIEW_DAYS)
        return [
            insight.short_id
            for insight in recently_viewed_insights(
                team_id=self.team.id, user_id=self.user.id, limit=RECENT_INSIGHTS_SCANNED
            )
            if (viewed_at := getattr(insight, "last_viewed_at", None)) is not None and viewed_at >= since
        ]

    @cached_property
    def alerted_insight_ids(self) -> set[int]:
        return insight_ids_with_enabled_alerts(
            team_id=self.team.id, insight_ids=[insight.id for insight in self.key_trends_insights]
        )

    @cached_property
    def inbox(self) -> InboxState:
        status = get_inbox_status(team_id=self.team.id, user_id=self.user.id)
        return InboxState(setup_state=status.setup_state, can_configure=status.can_configure)

    @cached_property
    def rolling_out_flags(self) -> list[RollingOutFlag]:
        return flags_rolling_out_created_by(
            team=self.team.parent_team or self.team, user_id=self.user.pk, limit=MAX_CHOICES
        )

    @cached_property
    def running_experiments(self) -> list[RunningExperiment]:
        return list_own_running_experiments(team_id=self.team.id, user_id=self.user.id, limit=MAX_CHOICES)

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
    reads_project_owner = True

    def evaluate(self, facts: Facts) -> RuleResult:
        if not facts.key_trends_insights:
            return HIDDEN
        return RuleResult(shown=True, done=bool(facts.alerted_insight_ids))


class _Scout(Rule):
    scopes = ("inbox:read",)
    reads_project_owner = True

    def evaluate(self, facts: Facts) -> RuleResult:
        if facts.inbox.setup_state == InboxSetupState.ACTIVE:
            return RuleResult(shown=True, done=True)
        if facts.inbox.setup_state == InboxSetupState.AI_DISABLED or not facts.inbox.can_configure:
            return HIDDEN
        return RuleResult(shown=True, done=False)


class _RollingOutFlags(Rule):
    scopes = ("feature_flag:read",)
    reads_project_owner = True

    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True) if facts.rolling_out_flags else HIDDEN


class _RunningExperiments(Rule):
    scopes = ("experiment:read",)
    reads_project_owner = True

    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True) if facts.running_experiments else HIDDEN


class _ChatConnector(Rule):
    scopes = ("user:read",)

    def evaluate(self, facts: Facts) -> RuleResult:
        return RuleResult(shown=True, done=facts.has_chat_connector)


RULES: dict[SeasonalItemRule, Rule] = {
    SeasonalItemRule.ALWAYS: _Always(),
    SeasonalItemRule.ERROR_ALERTS: _ErrorAlerts(),
    SeasonalItemRule.METRIC_ALERT: _MetricAlert(),
    SeasonalItemRule.SCOUT: _Scout(),
    SeasonalItemRule.ROLLING_OUT_FLAGS: _RollingOutFlags(),
    SeasonalItemRule.RUNNING_EXPERIMENTS: _RunningExperiments(),
    SeasonalItemRule.CHAT_CONNECTOR: _ChatConnector(),
}


def evaluate(rule: SeasonalItemRule, facts: Facts) -> RuleResult:
    return RULES[rule].evaluate(facts)


T = TypeVar("T")


def select(candidates: Sequence[tuple[T, bool | None]]) -> list[tuple[T, bool | None]] | None:
    open_items = [candidate for candidate in candidates if candidate[1] is not True]
    done_items = [candidate for candidate in candidates if candidate[1] is True]
    picked = (open_items + done_items)[:MAX_ITEMS]
    return picked if len(picked) >= MIN_ITEMS else None

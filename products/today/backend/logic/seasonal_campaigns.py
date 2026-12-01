from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlencode

from posthog.dataclasses import frozen

from ..facade.contracts import SeasonalAction
from ..facade.enums import HogAccessory, SeasonalActionKind, SeasonalItemIcon, SeasonalItemRule
from .seasonal_rules import Facts

ActionFor = Callable[[Facts], SeasonalAction]


@frozen
class CampaignItem:
    key: str
    title: str
    description: str
    icon: SeasonalItemIcon
    rule: SeasonalItemRule
    action: SeasonalAction | ActionFor


@frozen
class Campaign:
    key: str
    starts_at: datetime
    ends_at: datetime
    title: str
    description: str
    bubble: str
    done_title: str
    done_description: str
    items: tuple[CampaignItem, ...]
    reason: str | None = None
    badge: str | None = None
    accessories: tuple[HogAccessory, ...] = ()
    snow: bool = False
    lights: bool = False


def _ask_ai(prompt: str) -> SeasonalAction:
    return SeasonalAction(kind=SeasonalActionKind.ASK_AI, prompt=prompt)


def _open_page(path: str, button_text: str) -> SeasonalAction:
    return SeasonalAction(kind=SeasonalActionKind.OPEN_PAGE, path=path, button_text=button_text)


def _open_guide(url: str, button_text: str) -> SeasonalAction:
    return SeasonalAction(kind=SeasonalActionKind.OPEN_URL, url=url, button_text=button_text)


def _latest_trends_insight_alerts(facts: Facts) -> SeasonalAction:
    if not facts.recent_trends_insights:
        return _ask_ai("Add an alert to my most viewed trends insight.")
    return _open_page(f"/insights/{facts.recent_trends_insights[0].short_id}/alerts", "Add an alert")


def _own_running_experiments(facts: Facts) -> SeasonalAction:
    query = urlencode({"status": "running", "created_by_id": f"[{facts.user.pk}]"})
    return _open_page(f"/experiments?{query}", "Review experiments")


def _own_active_flags(facts: Facts) -> SeasonalAction:
    query = urlencode({"active": "true", "created_by_id": f"[{facts.user.pk}]"})
    return _open_page(f"/feature_flags?{query}", "Review your flags")


def resolve_action(item: "CampaignItem", facts: Facts) -> SeasonalAction:
    return item.action if isinstance(item.action, SeasonalAction) else item.action(facts)


CAMPAIGNS: tuple[Campaign, ...] = (
    Campaign(
        key="winter-2026",
        starts_at=datetime(2026, 12, 1, tzinfo=UTC),
        ends_at=datetime(2027, 1, 6, tzinfo=UTC),
        title="Before you log off",
        description="A few things to set up so you hear about problems while you're away.",
        badge="Seasonal",
        bubble="Before you log off",
        done_title="You're all set",
        done_description="Enjoy the break.",
        accessories=(HogAccessory.XMAS_HAT, HogAccessory.XMAS_SCARF),
        snow=True,
        lights=True,
        items=(
            CampaignItem(
                key="errors",
                title="Hear about new errors first",
                description="Get an alert when a new issue appears.",
                icon=SeasonalItemIcon.BUG,
                rule=SeasonalItemRule.ERROR_ALERTS,
                action=_open_page("/error_tracking/configuration/alerting?wizard_step=destination", "Set up alerts"),
            ),
            CampaignItem(
                key="phone",
                title="Ask PostHog from your phone",
                description="Connect PostHog to the Claude app.",
                icon=SeasonalItemIcon.MESSAGE,
                rule=SeasonalItemRule.CHAT_CONNECTOR,
                action=_open_guide("https://posthog.com/docs/model-context-protocol/claude-desktop", "Open the guide"),
            ),
            CampaignItem(
                key="metric",
                title="Get alerted when a key metric changes",
                description="Add an alert to the trends insight you viewed last.",
                icon=SeasonalItemIcon.BELL,
                rule=SeasonalItemRule.METRIC_ALERT,
                action=_latest_trends_insight_alerts,
            ),
            CampaignItem(
                key="scout",
                title="Let the Inbox watch your project",
                description="The Inbox reports problems it finds while you're away.",
                icon=SeasonalItemIcon.SPARKLES,
                rule=SeasonalItemRule.SCOUT,
                action=_open_page("/inbox/activate", "Turn on"),
            ),
            CampaignItem(
                key="flags",
                title="Review your flags before you go",
                description="Pause or schedule the flags you are still rolling out.",
                icon=SeasonalItemIcon.TOGGLE,
                rule=SeasonalItemRule.ACTIVE_FLAGS,
                action=_own_active_flags,
            ),
            CampaignItem(
                key="experiments",
                title="Decide on running experiments",
                description="Ship, stop, or let your running experiments continue.",
                icon=SeasonalItemIcon.ROCKET,
                rule=SeasonalItemRule.RUNNING_EXPERIMENTS,
                action=_own_running_experiments,
            ),
        ),
    ),
)


def active_campaign(now: datetime, campaigns: tuple[Campaign, ...] = CAMPAIGNS) -> Campaign | None:
    return next((c for c in campaigns if c.starts_at <= now < c.ends_at), None)

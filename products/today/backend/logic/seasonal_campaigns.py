from collections.abc import Callable
from datetime import UTC, datetime
from math import floor
from urllib.parse import urlencode

from django.utils import timezone

from posthog.dataclasses import frozen

from ..facade.contracts import SeasonalAction, SeasonalChoice
from ..facade.enums import HogAccessory, SeasonalActionKind, SeasonalItemIcon, SeasonalItemRule
from .seasonal_rules import MAX_CHOICES, Facts, KeyInsightSource

ActionFor = Callable[[Facts], SeasonalAction]
ChoicesFor = Callable[[Facts], list[SeasonalChoice]]

INSIGHT_SOURCE_DETAIL: dict[KeyInsightSource, str] = {
    "pinned": "Pinned",
    "dashboard": "On your dashboard",
    "recent": "Viewed recently",
}


@frozen
class CampaignItem:
    key: str
    title: str
    description: str
    icon: SeasonalItemIcon
    rule: SeasonalItemRule
    action: SeasonalAction | ActionFor
    choices: ChoicesFor | None = None
    choices_title: str | None = None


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


def _key_insight_alerts(facts: Facts) -> SeasonalAction:
    names = ", ".join(insight.name for insight in facts.key_trends_insights[:MAX_CHOICES])
    return _ask_ai(
        f"Help me add alerts to my key metrics: {names}. "
        "Suggest a threshold or anomaly detection for each, and check it against past data."
    )


def _key_insight_choices(facts: Facts) -> list[SeasonalChoice]:
    return [
        SeasonalChoice(
            key=f"insight:{insight.short_id}",
            title=insight.name,
            detail=INSIGHT_SOURCE_DETAIL[insight.source],
            path=f"/insights/{insight.short_id}/alerts?alert_id=new",
            button_text="Alert on" if insight.id in facts.alerted_insight_ids else "Add an alert",
            done=insight.id in facts.alerted_insight_ids,
        )
        for insight in facts.key_trends_insights[:MAX_CHOICES]
    ]


def _own_flags(facts: Facts) -> SeasonalAction:
    query = urlencode({"active": "true", "created_by_id": f"[{facts.user.pk}]"})
    return _open_page(f"/feature_flags?{query}", "See all your flags")


def _rollout_detail(percentage: int | float | None, targeted: bool) -> str:
    if percentage is not None and percentage < 100:
        return f"{floor(percentage) if percentage >= 1 else percentage}% rollout"
    return "Targeted release" if targeted else "Partial rollout"


def _rolling_out_flag_choices(facts: Facts) -> list[SeasonalChoice]:
    return [
        SeasonalChoice(
            key=f"flag:{flag.id}",
            title=flag.key,
            detail=_rollout_detail(flag.max_rollout_percentage, flag.has_targeting_conditions),
            path=f"/feature_flags/{flag.id}",
            button_text="Open",
            done=False,
        )
        for flag in facts.rolling_out_flags
    ]


def _own_running_experiments(facts: Facts) -> SeasonalAction:
    query = urlencode({"status": "running", "created_by_id": f"[{facts.user.pk}]"})
    return _open_page(f"/experiments?{query}", "See all your experiments")


def _running_for(days: int) -> str:
    return "Started today" if days < 1 else f"Running for {days} day{'' if days == 1 else 's'}"


def _running_experiment_choices(facts: Facts) -> list[SeasonalChoice]:
    now = timezone.now()
    return [
        SeasonalChoice(
            key=f"experiment:{experiment.id}",
            title=experiment.name,
            detail=_running_for((now - experiment.started_at).days),
            path=f"/experiments/{experiment.id}",
            button_text="Open",
            done=False,
        )
        for experiment in facts.running_experiments
    ]


def resolve_action(item: "CampaignItem", facts: Facts) -> SeasonalAction:
    return item.action if isinstance(item.action, SeasonalAction) else item.action(facts)


def resolve_choices(item: "CampaignItem", facts: Facts) -> list[SeasonalChoice]:
    return item.choices(facts)[:MAX_CHOICES] if item.choices is not None else []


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
                description="Pick the numbers you want to hear about while you're away.",
                icon=SeasonalItemIcon.BELL,
                rule=SeasonalItemRule.METRIC_ALERT,
                action=_key_insight_alerts,
                choices=_key_insight_choices,
                choices_title="Your key insights",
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
                title="Check your rollouts before you go",
                description="Finish or pause the flags you are still rolling out.",
                icon=SeasonalItemIcon.TOGGLE,
                rule=SeasonalItemRule.ROLLING_OUT_FLAGS,
                action=_own_flags,
                choices=_rolling_out_flag_choices,
                choices_title="Your rollouts",
            ),
            CampaignItem(
                key="experiments",
                title="Decide on running experiments",
                description="Ship, stop, or let your running experiments continue.",
                icon=SeasonalItemIcon.ROCKET,
                rule=SeasonalItemRule.RUNNING_EXPERIMENTS,
                action=_own_running_experiments,
                choices=_running_experiment_choices,
                choices_title="Your running experiments",
            ),
        ),
    ),
)


def active_campaign(now: datetime, campaigns: tuple[Campaign, ...] = CAMPAIGNS) -> Campaign | None:
    return next((c for c in campaigns if c.starts_at <= now < c.ends_at), None)

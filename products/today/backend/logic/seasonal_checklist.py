from abc import ABC, abstractmethod
from datetime import datetime
from typing import Annotated

from django.core.cache import cache
from django.db.models import F, Q

import structlog
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator

from posthog.models import Team, User
from posthog.scopes.checks import scopes_covered_by_legacy_fallback, scopes_not_covered

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType

from ..facade.contracts import SeasonalAction, SeasonalChecklist, SeasonalChecklistItem
from ..facade.enums import HogAccessory, SeasonalActionKind, SeasonalItemIcon, SeasonalItemRule
from ..models import SeasonalCampaign, SeasonalCampaignItem
from .seasonal_rules import HIDDEN, RULES, Facts, Rule, RuleResult, evaluate, select

logger = structlog.get_logger(__name__)


class ActionHandler(ABC):
    settings_model: type[BaseModel]

    @abstractmethod
    def action(self, settings: BaseModel) -> SeasonalAction: ...


class _AskAiSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class _AskAiHandler(ActionHandler):
    settings_model = _AskAiSettings

    def action(self, settings: BaseModel) -> SeasonalAction:
        assert isinstance(settings, _AskAiSettings)
        return SeasonalAction(kind=SeasonalActionKind.ASK_AI, prompt=settings.prompt)


class _OpenPageSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=500)]
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]

    @field_validator("path")
    @classmethod
    def _in_app_path(cls, path: str) -> str:
        if not path.startswith("/") or path.startswith("//") or "\\" in path:
            raise ValueError("must be a path inside PostHog, such as /error_tracking")
        return path


class _OpenPageHandler(ActionHandler):
    settings_model = _OpenPageSettings

    def action(self, settings: BaseModel) -> SeasonalAction:
        assert isinstance(settings, _OpenPageSettings)
        return SeasonalAction(kind=SeasonalActionKind.OPEN_PAGE, path=settings.path, button_text=settings.label)


HANDLERS: dict[SeasonalActionKind, ActionHandler] = {
    SeasonalActionKind.ASK_AI: _AskAiHandler(),
    SeasonalActionKind.OPEN_PAGE: _OpenPageHandler(),
}

RULE_RESULTS_CACHE_SECONDS = 600


class InvalidActionSettings(ValueError):
    pass


def parse_action_settings(kind: str, settings: object) -> BaseModel:
    handler = HANDLERS.get(SeasonalActionKind(kind)) if kind in SeasonalActionKind.values else None
    if handler is None:
        raise InvalidActionSettings(f"No handler for the action {kind!r}.")
    try:
        return handler.settings_model.model_validate(settings)
    except ValidationError as error:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'settings'}: {e['msg']}" for e in error.errors())
        raise InvalidActionSettings(problems) from error


def active_campaign(now: datetime) -> SeasonalCampaign | None:
    return (
        SeasonalCampaign.objects.filter(is_active=True)
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
        .order_by(F("starts_at").desc(nulls_last=True), "-created_at")
        .prefetch_related("items")
        .first()
    )


def _item(item: SeasonalCampaignItem, result: RuleResult) -> SeasonalChecklistItem | None:
    try:
        settings = parse_action_settings(item.action_kind, item.action_settings)
    except InvalidActionSettings:
        logger.warning("today_seasonal_item_skipped", item_id=str(item.id), action_kind=item.action_kind)
        return None
    return SeasonalChecklistItem(
        key=item.key,
        title=item.title,
        description=item.description,
        icon=SeasonalItemIcon(item.icon) if item.icon else None,
        action=HANDLERS[SeasonalActionKind(item.action_kind)].action(settings),
        done=result.done,
    )


def _allowed(team: Team, user: User, scopes: frozenset[str] | None, project_owner_access: bool, rule: Rule) -> bool:
    if rule.reads_project_owner and not project_owner_access:
        return False
    required = rule.scopes
    if scopes is not None and "*" not in scopes:
        missing = scopes_not_covered(scopes, required)
        if set(missing) - set(scopes_covered_by_legacy_fallback(scopes, missing)):
            return False
    if rule.filters_objects:
        return True
    teams = {team.pk, team.parent_team_id or team.pk}
    return all(
        authorization.check(
            resource=Resource(type=ResourceType(scope.split(":")[0]), project_id=team_id),
            action=Action.VIEW,
            subject=Subject(user_id=user.pk),
        )
        for scope in required
        for team_id in teams
    )


def _rule_results(
    team: Team, user: User, rules: set[str], scopes: frozenset[str] | None, project_owner_access: bool
) -> dict[str, RuleResult]:
    allowed = {
        rule
        for rule in rules
        if rule in SeasonalItemRule.values
        and _allowed(team, user, scopes, project_owner_access, RULES[SeasonalItemRule(rule)])
    }
    fresh = {rule for rule in allowed if RULES[SeasonalItemRule(rule)].filters_objects}
    cacheable = allowed - fresh
    facts = Facts(team, user)
    key = f"today:seasonal_rules:{team.id}:{user.id}:{','.join(sorted(cacheable))}"
    cached = cache.get(key)
    if isinstance(cached, dict):
        found = {rule: RuleResult(*value) for rule, value in cached.items()}
    else:
        found = {rule: evaluate(rule, facts) for rule in cacheable}
        cache.set(
            key, {rule: (result.shown, result.done) for rule, result in found.items()}, RULE_RESULTS_CACHE_SECONDS
        )
    found.update({rule: evaluate(rule, facts) for rule in fresh})
    return {rule: found.get(rule, HIDDEN) for rule in rules}


def seasonal_checklist(
    team: Team, user: User, now: datetime, scopes: frozenset[str] | None = None, project_owner_access: bool = True
) -> SeasonalChecklist | None:
    campaign = active_campaign(now)
    if campaign is None:
        return None
    campaign_items = list(campaign.items.all())
    results = _rule_results(team, user, {item.rule for item in campaign_items}, scopes, project_owner_access)
    candidates = [
        (found, found.done)
        for item in campaign_items
        if results[item.rule].shown and (found := _item(item, results[item.rule])) is not None
    ]
    picked = select(candidates)
    if picked is None:
        return None
    items = [item for item, _ in picked]
    return SeasonalChecklist(
        campaign=campaign.key,
        title=campaign.title,
        description=campaign.description,
        reason=campaign.reason or None,
        badge=campaign.badge or None,
        bubble=campaign.bubble,
        done_title=campaign.done_title,
        done_description=campaign.done_description,
        accessories=[HogAccessory(accessory) for accessory in campaign.accessories],
        snow=campaign.snow,
        lights=campaign.lights,
        items=items,
    )

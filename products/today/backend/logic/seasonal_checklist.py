from datetime import datetime

from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User
from posthog.scopes.checks import scopes_covered_by_legacy_fallback, scopes_not_covered

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType

from ..facade.contracts import SeasonalChecklist, SeasonalChecklistItem, SeasonalProgress
from ..facade.enums import SeasonalItemRule
from .seasonal_campaigns import Campaign, active_campaign, resolve_action, resolve_choices
from .seasonal_progress import EMPTY, Progress, get_progress, reset_progress, set_progress
from .seasonal_rules import HIDDEN, RULES, Facts, Rule, RuleResult, evaluate, select


def _allowed(team: Team, user: User, scopes: frozenset[str] | None, project_owner_access: bool, rule: Rule) -> bool:
    if rule.reads_project_owner and not project_owner_access:
        return False
    required = rule.scopes
    if scopes is not None and "*" not in scopes:
        missing = scopes_not_covered(scopes, required)
        if set(missing) - set(scopes_covered_by_legacy_fallback(scopes, missing)):
            return False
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
    team: Team,
    user: User,
    facts: Facts,
    rules: set[SeasonalItemRule],
    scopes: frozenset[str] | None,
    project_owner_access: bool,
) -> dict[SeasonalItemRule, RuleResult]:
    return {
        rule: _evaluate(rule, facts)
        for rule in rules
        if _allowed(team, user, scopes, project_owner_access, RULES[rule])
    }


def _evaluate(rule: SeasonalItemRule, facts: Facts) -> RuleResult:
    try:
        return evaluate(rule, facts)
    except Exception as error:
        capture_exception(error, {"seasonal_rule": rule.value})
        return HIDDEN


def seasonal_checklist(
    team: Team, user: User, now: datetime, *, scopes: frozenset[str] | None, project_owner_access: bool
) -> SeasonalChecklist | None:
    campaign = active_campaign(now)
    if campaign is None:
        return None
    facts = Facts(team, user, scopes)
    results = _rule_results(team, user, facts, {item.rule for item in campaign.items}, scopes, project_owner_access)
    candidates = [
        (
            SeasonalChecklistItem(
                key=item.key,
                title=item.title,
                description=item.description,
                icon=item.icon,
                action=resolve_action(item, facts),
                choices=(choices := resolve_choices(item, facts)),
                choices_title=item.choices_title if choices else None,
                done=result.done,
            ),
            result.done,
        )
        for item in campaign.items
        if (result := results.get(item.rule)) is not None and result.shown
    ]
    picked = select(candidates)
    if picked is None:
        return None
    progress = get_progress(team=team, user_id=user.pk, campaign=campaign.key) if project_owner_access else EMPTY
    return SeasonalChecklist(
        campaign=campaign.key,
        title=campaign.title,
        description=campaign.description,
        reason=campaign.reason,
        badge=campaign.badge,
        bubble=campaign.bubble,
        done_title=campaign.done_title,
        done_description=campaign.done_description,
        accessories=list(campaign.accessories),
        snow=campaign.snow,
        lights=campaign.lights,
        items=[item for item, _ in picked],
        completed_keys=progress.completed_keys,
        dismissed=progress.dismissed,
    )


def save_progress(
    team: Team, user: User, now: datetime, *, campaign: str, completed_keys: list[str], dismissed: bool
) -> SeasonalProgress | None:
    active = active_campaign(now)
    if active is None or active.key != campaign:
        return None
    saved = set_progress(
        team=team,
        user_id=user.pk,
        campaign=campaign,
        progress=Progress(completed_keys=_known_keys(active, completed_keys), dismissed=dismissed),
    )
    return SeasonalProgress(campaign=campaign, completed_keys=saved.completed_keys, dismissed=saved.dismissed)


def clear_progress(team: Team, user: User, now: datetime) -> bool:
    active = active_campaign(now)
    if active is None:
        return False
    reset_progress(team=team, user_id=user.pk, campaign=active.key)
    return True


def _known_keys(campaign: Campaign, keys: list[str]) -> list[str]:
    known = {item.key for item in campaign.items}
    return list(dict.fromkeys(key for key in keys if key in known))

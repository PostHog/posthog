from __future__ import annotations

from typing import Literal

from django.core.cache import cache

import structlog

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum
from posthog.models.organization import Organization
from posthog.models.team.team import Team
from posthog.models.user import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.signals.backend.daily_limit import daily_report_limit_gate
from products.signals.backend.github_disconnect import pending_github_disconnect
from products.signals.backend.github_optional import ResearchAccessPolicy
from products.signals.backend.quota import prepare_self_driving_admission, self_driving_limit_name
from products.signals.backend.trial.billing import trial_billing_status
from products.signals.backend.trial.policy import TrialPolicy, TrialRefused
from products.signals.backend.usage import trial_usage

logger = structlog.get_logger(__name__)

USAGE_LIMIT_CACHE_TTL_SECONDS = 30
USAGE_LIMIT_CACHE_KEY_PREFIX = "signals:self-driving-notice-usage:v1"

UsageLimitContinuation = Literal[
    "continue_paid",
    "add_payment_method",
    "increase_limit",
    "enable_self_driving",
    "unavailable",
]

_CONTINUATION_MAP: dict[str, UsageLimitContinuation] = {
    "continue_paid": "continue_paid",
    "add_payment_method": "add_payment_method",
    "increase_limit": "increase_limit",
    "enable_self_driving": "enable_self_driving",
    "unavailable": "unavailable",
}


class SelfDrivingNoticeCode(LabeledStrEnum):
    GITHUB_DISCONNECTED = "github_disconnected", "GitHub disconnected"
    USAGE_LIMIT_REACHED = "usage_limit_reached", "Usage limit reached"
    DAILY_REPORT_LIMIT_REACHED = "daily_report_limit_reached", "Daily report limit reached"
    AI_CONSENT_OFF = "ai_consent_off", "AI data processing off"


class SelfDrivingStoppedCapability(LabeledStrEnum):
    RESEARCH = "research", "Research"
    SCOUTS = "scouts", "Scouts"
    IMPLEMENTATION = "implementation", "Implementation"


ALL_STOPPED_CAPABILITIES: tuple[SelfDrivingStoppedCapability, ...] = (
    SelfDrivingStoppedCapability.RESEARCH,
    SelfDrivingStoppedCapability.SCOUTS,
    SelfDrivingStoppedCapability.IMPLEMENTATION,
)
DISCOVERY_STOPPED_CAPABILITIES: tuple[SelfDrivingStoppedCapability, ...] = (
    SelfDrivingStoppedCapability.RESEARCH,
    SelfDrivingStoppedCapability.SCOUTS,
)

GITHUB_INTEGRATION_SETTINGS_URL = "/settings/environment-integrations#integration-github"
INBOX_REPORTS_URL = "/inbox/reports"
BILLING_SETTINGS_URL = "/organization/billing"
INBOX_SETTINGS_URL = "/settings/environment-self-driving#self-driving-autonomy"
ORGANIZATION_AI_SETTINGS_URL = "/settings/organization-details#organization-ai-consent"


@frozen
class SelfDrivingNoticeAction:
    description: str
    url: str


@frozen
class SelfDrivingNotice:
    code: SelfDrivingNoticeCode
    message: str
    stopped: tuple[SelfDrivingStoppedCapability, ...]
    action: SelfDrivingNoticeAction
    can_act: bool


@frozen
class SelfDrivingBlockerState:
    ai_consent_approved: bool = True
    ai_consent_locked: bool = False
    github_disconnected: bool = False
    can_confirm_github_disconnect: bool = False
    usage_limit_reason: str | None = None
    usage_limit_name: str = "spending limit"
    usage_limit_continuation: UsageLimitContinuation | None = None
    daily_report_limit_reached: bool = False
    daily_report_limit: int | None = None
    can_connect_github: bool = False
    can_edit_inbox: bool = False
    can_edit_organization: bool = False
    can_manage_billing: bool = False


@frozen
class _UsageLimitSnapshot:
    reason: str | None
    limit_name: str = "spending limit"
    continuation: UsageLimitContinuation | None = None


@frozen
class _UsageLimitCopy:
    message: str
    action_description: str


def can_confirm_github_disconnect_for_user(team: Team, user: User) -> bool:
    project_id = team.parent_team_id or team.id
    subject = Subject(user_id=user.pk)
    requests = [
        CheckRequest(resource=Resource(type=resource, project_id=project_id), action=Action.EDIT, subject=subject)
        for resource in (ResourceType.INBOX, ResourceType.TASK, ResourceType.SIGNAL_SCOUT)
    ]
    if team.id != project_id:
        requests.append(
            CheckRequest(
                resource=Resource(type=ResourceType.INBOX, project_id=team.id), action=Action.EDIT, subject=subject
            )
        )
    return all(authorization.check(requests))


def _can_manage_billing(user: User, organization: Organization) -> bool:
    from ee.api.billing import user_has_billing_access  # noqa: PLC0415 - keep billing viewset off import path

    return user_has_billing_access(user, organization)


def _trial_continuation_action(continuation: UsageLimitContinuation | None) -> str:
    if continuation == "add_payment_method":
        return "Add a payment method and enable paid Self-driving in billing settings."
    if continuation == "increase_limit":
        return "Increase your Self-driving spending limit in billing settings."
    if continuation == "enable_self_driving":
        return "Enable paid Self-driving in billing settings."
    return "Check your Self-driving billing and trial status in billing settings."


def _usage_limit_copy(
    reason: str, limit_name: str, continuation: UsageLimitContinuation | None = None
) -> _UsageLimitCopy:
    if reason == "cost_limit":
        return _UsageLimitCopy(
            message="This project reached its Self-driving free trial allowance.",
            action_description=_trial_continuation_action(continuation),
        )
    if reason == "report_limit":
        return _UsageLimitCopy(
            message="This project reached its Self-driving free trial report limit.",
            action_description=_trial_continuation_action(continuation),
        )
    if reason == "billing_limit":
        return _UsageLimitCopy(
            message=f"This organization reached its Self-driving {limit_name}.",
            action_description="Raise your Self-driving limit in billing settings, or wait for the next billing period.",
        )
    if reason == "flag_unavailable":
        return _UsageLimitCopy(
            message="Self-driving trial status could not be checked, so new work is paused.",
            action_description="Check your Self-driving billing and trial status in billing settings.",
        )
    return _UsageLimitCopy(
        message="Self-driving is paused because a usage limit was reached.",
        action_description="Check your Self-driving billing and trial status in billing settings.",
    )


def _usage_limit_cache_key(team: Team) -> str:
    return f"{USAGE_LIMIT_CACHE_KEY_PREFIX}:{team.organization_id}:{team.id}"


def _resolve_usage_limit(team: Team) -> _UsageLimitSnapshot | None:
    billing_status = None
    try:
        grant = TrialPolicy(team).admission_grant()
        if grant is not None and trial_usage(grant).exhaustion_reason(grant):
            billing_status = trial_billing_status(team, use_cache=True)
        admission = prepare_self_driving_admission(team, billing_status=billing_status)
        if not admission.gate.enforced:
            return _UsageLimitSnapshot(reason=None)
        limit_name = self_driving_limit_name(team) if admission.reason == "billing_limit" else "spending limit"
        continuation: UsageLimitContinuation | None = (
            _CONTINUATION_MAP.get(billing_status.continuation.value)
            if billing_status is not None and admission.reason in ("cost_limit", "report_limit")
            else None
        )
        return _UsageLimitSnapshot(reason=admission.reason, limit_name=limit_name, continuation=continuation)
    except TrialRefused as exc:
        return _UsageLimitSnapshot(reason=exc.reason)
    except Exception:
        logger.warning("self_driving_notice_usage_limit_check_failed", team_id=team.id, exc_info=True)
        return None


def _cached_usage_limit(team: Team) -> _UsageLimitSnapshot:
    key = _usage_limit_cache_key(team)
    try:
        cached = cache.get(key)
        if isinstance(cached, dict):
            reason = cached.get("reason")
            limit_name = cached.get("limit_name")
            raw_continuation = cached.get("continuation")
            if (
                (reason is None or isinstance(reason, str))
                and isinstance(limit_name, str)
                and (
                    raw_continuation is None
                    or (isinstance(raw_continuation, str) and raw_continuation in _CONTINUATION_MAP)
                )
            ):
                return _UsageLimitSnapshot(
                    reason=reason,
                    limit_name=limit_name,
                    continuation=_CONTINUATION_MAP[raw_continuation] if isinstance(raw_continuation, str) else None,
                )
    except Exception:
        logger.warning("self_driving_notice_usage_cache_read_failed", team_id=team.id, exc_info=True)
    snapshot = _resolve_usage_limit(team)
    if snapshot is None:
        return _UsageLimitSnapshot(reason=None)
    try:
        cache.set(
            key,
            {
                "reason": snapshot.reason,
                "limit_name": snapshot.limit_name,
                "continuation": snapshot.continuation,
            },
            timeout=USAGE_LIMIT_CACHE_TTL_SECONDS,
        )
    except Exception:
        logger.warning("self_driving_notice_usage_cache_write_failed", team_id=team.id, exc_info=True)
    return snapshot


def build_self_driving_notices(state: SelfDrivingBlockerState) -> list[SelfDrivingNotice]:
    notices: list[SelfDrivingNotice] = []

    if not state.ai_consent_approved:
        notices.append(
            SelfDrivingNotice(
                code=SelfDrivingNoticeCode.AI_CONSENT_OFF,
                message="AI data processing is turned off for this organization.",
                stopped=ALL_STOPPED_CAPABILITIES,
                action=SelfDrivingNoticeAction(
                    description="Approve AI data processing in organization settings.",
                    url=ORGANIZATION_AI_SETTINGS_URL,
                ),
                can_act=state.can_edit_organization and not state.ai_consent_locked,
            )
        )

    if state.github_disconnected:
        if state.can_confirm_github_disconnect:
            action = SelfDrivingNoticeAction(
                description=(
                    "Reconnect GitHub in project integration settings, or confirm continuing without GitHub "
                    "in the Inbox reports feed."
                ),
                url=INBOX_REPORTS_URL,
            )
            can_act = True
        else:
            action = SelfDrivingNoticeAction(
                description="Reconnect GitHub in project integration settings.",
                url=GITHUB_INTEGRATION_SETTINGS_URL,
            )
            can_act = state.can_connect_github
        notices.append(
            SelfDrivingNotice(
                code=SelfDrivingNoticeCode.GITHUB_DISCONNECTED,
                message="GitHub was disconnected, so research, scouts, and pull request implementation are paused.",
                stopped=ALL_STOPPED_CAPABILITIES,
                action=action,
                can_act=can_act,
            )
        )

    if state.usage_limit_reason is not None:
        continuation = state.usage_limit_continuation if state.can_manage_billing else None
        copy = _usage_limit_copy(state.usage_limit_reason, state.usage_limit_name, continuation)
        notices.append(
            SelfDrivingNotice(
                code=SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                message=copy.message,
                stopped=ALL_STOPPED_CAPABILITIES,
                action=SelfDrivingNoticeAction(
                    description=copy.action_description,
                    url=BILLING_SETTINGS_URL,
                ),
                can_act=state.can_manage_billing,
            )
        )

    if state.daily_report_limit_reached:
        if state.daily_report_limit is not None:
            unit = "report" if state.daily_report_limit == 1 else "reports"
            daily_message = f"This project reached its daily limit of {state.daily_report_limit} {unit}."
        else:
            daily_message = "This project reached its daily report limit."
        notices.append(
            SelfDrivingNotice(
                code=SelfDrivingNoticeCode.DAILY_REPORT_LIMIT_REACHED,
                message=daily_message,
                stopped=DISCOVERY_STOPPED_CAPABILITIES,
                action=SelfDrivingNoticeAction(
                    description=(
                        "Raise or clear the daily report limit in Inbox settings, or wait until midnight "
                        "in your project timezone."
                    ),
                    url=INBOX_SETTINGS_URL,
                ),
                can_act=state.can_edit_inbox,
            )
        )

    return notices


def self_driving_notices(
    team: Team,
    user: User,
    *,
    github_disconnected: bool | None = None,
    can_confirm_github_disconnect: bool | None = None,
    include_billing_continuation: bool = True,
) -> list[SelfDrivingNotice]:
    ai_consent_approved = team.organization.is_ai_data_processing_approved is True
    ai_consent_locked = bool(team.organization.is_ai_data_processing_locked)

    if github_disconnected is None:
        github_disconnected = pending_github_disconnect(team.id) is not None
    if can_confirm_github_disconnect is None:
        can_confirm = (
            github_disconnected
            and ResearchAccessPolicy.enabled(team.id)
            and can_confirm_github_disconnect_for_user(team, user)
        )
    else:
        can_confirm = github_disconnected and can_confirm_github_disconnect

    usage = _cached_usage_limit(team)
    daily_gate = daily_report_limit_gate(team)

    # Check permissions only for blockers that fired so healthy projects pay zero extra authorization queries.
    project_id = team.parent_team_id or team.id
    subject = Subject(user_id=user.pk)
    check_keys: list[str] = []
    check_requests: list[CheckRequest] = []
    if github_disconnected and not can_confirm:
        check_keys.extend(("project_view", "connect_github"))
        check_requests.extend(
            (
                CheckRequest(resource=Resource.project(project_id), action=Action.VIEW, subject=subject),
                CheckRequest(
                    resource=Resource(type=ResourceType.INTEGRATION, project_id=project_id),
                    action=Action.EDIT,
                    subject=subject,
                ),
            )
        )
    if daily_gate.limited:
        check_keys.append("inbox")
        check_requests.append(
            CheckRequest(
                resource=Resource(type=ResourceType.INBOX, project_id=team.id), action=Action.EDIT, subject=subject
            )
        )
    if not ai_consent_approved:
        check_keys.append("organization")
        check_requests.append(
            CheckRequest(resource=Resource.organization(team.organization_id), action=Action.EDIT, subject=subject)
        )

    permissions: dict[str, bool] = {}
    if check_requests:
        permissions = dict(zip(check_keys, authorization.check(check_requests), strict=True))

    can_manage_billing = _can_manage_billing(user, team.organization) if usage.reason is not None else False

    return build_self_driving_notices(
        SelfDrivingBlockerState(
            ai_consent_approved=ai_consent_approved,
            ai_consent_locked=ai_consent_locked,
            github_disconnected=github_disconnected,
            can_confirm_github_disconnect=can_confirm,
            usage_limit_reason=usage.reason,
            usage_limit_name=usage.limit_name,
            usage_limit_continuation=usage.continuation if include_billing_continuation else None,
            daily_report_limit_reached=daily_gate.limited,
            daily_report_limit=daily_gate.limit,
            can_connect_github=permissions.get("project_view", False) and permissions.get("connect_github", False),
            can_edit_inbox=permissions.get("inbox", False),
            can_edit_organization=permissions.get("organization", False),
            can_manage_billing=can_manage_billing,
        )
    )

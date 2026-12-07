"""
Facade for security.

The ONLY module other products are allowed to import.
Accept frozen dataclasses, call logic/, return frozen
dataclasses. Never return ORM instances or import DRF.
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog

from ..logic.accounts import email_for_user
from ..logic.decisions import SURFACE_EFFECT, deciding_rule
from ..logic.enforcement import (
    is_enforced as _is_enforced,
    require_enforcement,
)
from ..logic.snapshot import current_snapshot
from ..logic.subjects import normalize_subject
from ..metrics import DECISION_ERRORS_COUNTER, DECISIONS_COUNTER, REFUSALS_COUNTER, WOULD_BLOCK_COUNTER
from . import contracts
from .enums import Outcome, Surface

logger = structlog.get_logger(__name__)

_OUTCOME_FOR_MATCH = {Surface.EMAIL_CODE: Outcome.EXEMPT, Surface.SIGNUP_RISK: Outcome.EXEMPT}

# The error code every refusal carries, so support can tell an access rule from any other 403
# without the response naming the rule that matched.
REFUSAL_CODE = "access_blocked"


def decide(subject: contracts.SubjectInput, surface: Surface, *, require_available: bool = False) -> contracts.Decision:
    # Without the email, a posthog.com user named only by ID would skip the protection.
    email = subject.email or (email_for_user(subject.user_uuid) if subject.user_uuid else None)
    normalized = normalize_subject(
        email=email,
        user_uuid=subject.user_uuid,
        organization_ids=subject.organization_ids,
        ip=subject.ip,
        preserve_domain_case=require_available and SURFACE_EFFECT[surface] == "block",
    )
    snapshot = current_snapshot(require_available=require_available, surface=surface)
    now = datetime.now(UTC)
    rule = deciding_rule(
        snapshot.strict_index if require_available else snapshot.index,
        normalized,
        surface,
        now,
        idna_matching=require_available,
    )
    if require_available and SURFACE_EFFECT[surface] == "block":
        legacy = normalize_subject(
            email=email,
            user_uuid=subject.user_uuid,
            organization_ids=subject.organization_ids,
            ip=subject.ip,
        )
        legacy_rule = deciding_rule(snapshot.index, legacy, surface, now)
        if legacy_rule is not None and (rule is None or legacy_rule.id < rule.id):
            rule = legacy_rule
    if rule is None:
        return contracts.Decision(surface=surface, outcome=Outcome.ALLOW)
    return contracts.Decision(
        surface=surface,
        outcome=_OUTCOME_FOR_MATCH.get(surface, Outcome.BLOCK),
        rule_id=rule.id,
        target_type=rule.target_type,
    )


def _counted(decision: contracts.Decision, call_site: str) -> contracts.Decision:
    """Records that a call site reached a decision, before anything branches on its outcome."""
    DECISIONS_COUNTER.labels(surface=decision.surface.value, call_site=call_site, outcome=decision.outcome.value).inc()
    return decision


def is_email_code_exempt(email: str) -> bool:
    """Whether a rule lets this address skip the emailed login code. Any failure keeps the code."""
    try:
        return (
            _counted(decide(contracts.SubjectInput(email=email), Surface.EMAIL_CODE), "email_code").outcome
            == Outcome.EXEMPT
        )
    except Exception:
        logger.exception("security_email_code_exemption_check_failed")
        DECISION_ERRORS_COUNTER.labels(call_site="email_code").inc()
        return False


def is_signup_risk_exempt(email: str) -> bool:
    """Whether a rule lets this address skip the Radar verdict. Any failure keeps the verdict."""
    try:
        return (
            _counted(decide(contracts.SubjectInput(email=email), Surface.SIGNUP_RISK), "signup_risk").outcome
            == Outcome.EXEMPT
        )
    except Exception:
        logger.exception("security_signup_risk_exemption_check_failed")
        DECISION_ERRORS_COUNTER.labels(call_site="signup_risk").inc()
        return False


def is_enforced(surface: Surface) -> bool:
    """Whether a block rule refuses requests on this surface, rather than only recording them."""
    return _is_enforced(surface)


def _record_block(
    decision: contracts.Decision, subject: contracts.SubjectInput, call_site: str, *, refused: bool
) -> None:
    counter = REFUSALS_COUNTER if refused else WOULD_BLOCK_COUNTER
    counter.labels(surface=decision.surface.value, call_site=call_site, target_type=decision.target_type or "").inc()
    logger.info(
        "security_access_refused" if refused else "security_access_would_block",
        surface=decision.surface.value,
        call_site=call_site,
        rule_id=decision.rule_id,
        target_type=decision.target_type,
        user_uuid=subject.user_uuid,
    )


def access_refused(subject: contracts.SubjectInput, surface: Surface, *, call_site: str, enforce: bool = True) -> bool:
    """Whether a block rule refuses this request.

    On a surface that is not enforced, a match only records a would-block and returns False.
    `enforce=False` does the same on an enforced surface, for a request that must get through,
    such as staff impersonating the account.
    Never raises: a failed decision refuses nobody, so a broken check turns the blocklist off
    instead of locking everyone out. The error counter is what shows that it happened.
    """
    try:
        decision = _counted(decide(subject, surface), call_site)
        if decision.outcome != Outcome.BLOCK:
            return False
        refused = enforce and _is_enforced(surface)
        _record_block(decision, subject, call_site, refused=refused)
        return refused
    except Exception:
        logger.exception("security_access_check_failed", call_site=call_site)
        DECISION_ERRORS_COUNTER.labels(call_site=call_site).inc()
        return False


def gateway_credentials_revoked(subject: contracts.SubjectInput) -> bool:
    """Whether a block rule takes away the AI gateway credentials this identity already holds.

    Always False while the AI gateway is not enforced, so a rule in shadow mode never revokes
    anything and the sweep adds nothing to the would-block count. Never raises.
    """
    if not _is_enforced(Surface.AI_GATEWAY):
        return False
    return access_refused(subject, Surface.AI_GATEWAY, call_site="revoke_sweep")


class AccessPolicyUnavailable(RuntimeError):
    pass


def access_refused_strict(subject: contracts.SubjectInput, surface: Surface, *, call_site: str) -> bool:
    decision: contracts.Decision | None = None
    try:
        decision = _counted(decide(subject, surface, require_available=True), call_site)
        if decision.outcome != Outcome.BLOCK:
            return False
        refused = require_enforcement(surface)
        _record_block(decision, subject, call_site, refused=refused)
        return refused
    except Exception:
        logger.exception(
            "security_access_check_unavailable",
            call_site=call_site,
            surface=surface.value,
            user_uuid=subject.user_uuid,
            rule_id=decision.rule_id if decision is not None else None,
        )
        DECISION_ERRORS_COUNTER.labels(call_site=call_site).inc()
        raise AccessPolicyUnavailable("Account policy is unavailable") from None

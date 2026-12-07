"""What a subject's matching rules mean for one surface."""

from datetime import datetime

from django.core.exceptions import ValidationError
from django.core.validators import validate_domain_name, validate_email

from ..facade.enums import Surface
from .matching import SUPPORTED_TARGET_TYPES, RuleIndex, candidates, rule_matches
from .rules import SnapshotRule
from .subjects import Subject, idna_subject_variants, normalize_subject, unicode_domain

SCOPE_SURFACES: dict[str, frozenset[Surface]] = {
    "all_access": frozenset({Surface.SIGNUP, Surface.APP, Surface.ACCOUNT, Surface.AI_GATEWAY}),
    "signup": frozenset({Surface.SIGNUP}),
    "ai_gateway": frozenset({Surface.AI_GATEWAY}),
    "email_code": frozenset({Surface.EMAIL_CODE}),
    "signup_risk": frozenset({Surface.SIGNUP_RISK}),
}

# The effect a rule needs to decide each surface.
SURFACE_EFFECT: dict[Surface, str] = {
    Surface.SIGNUP: "block",
    Surface.APP: "block",
    Surface.ACCOUNT: "block",
    Surface.AI_GATEWAY: "block",
    Surface.EMAIL_CODE: "exempt",
    Surface.SIGNUP_RISK: "exempt",
}

# Target types a surface accepts, where accepting every type would be too broad. The hub
# refuses these combinations when a rule is written; refusing them again here means a
# widening there cannot switch off a protection without a change on this side too. A
# surface absent from this map accepts any target type.
SURFACE_TARGET_TYPES: dict[Surface, frozenset[str]] = {
    Surface.SIGNUP_RISK: frozenset({"email", "email_domain"}),
    Surface.ACCOUNT: SUPPORTED_TARGET_TYPES - {"ip"},
}

PROTECTED_DOMAIN = "posthog.com"


def _email_validation_spelling(value: str) -> str:
    local, separator, domain = value.rpartition("@")
    if not separator:
        return value
    return f"{local}@{unicode_domain(domain)}".replace("i\u0307", "İ")


def is_supported_rule(rule: SnapshotRule) -> bool:
    if not rule.id or (rule.target_type != "everyone" and not rule.target_value):
        return False
    try:
        if rule.target_type in {"email", "email_root"}:
            validate_email(_email_validation_spelling(rule.target_value))
        elif rule.target_type == "email_domain":
            validate_domain_name(unicode_domain(rule.target_value))
    except ValidationError:
        return False
    if rule.target_type == "email" and normalize_subject(email=rule.target_value).email != rule.target_value:
        return False
    if rule.target_type == "email_root" and normalize_subject(email=rule.target_value).email_root != rule.target_value:
        return False
    if rule.target_type == "email_domain" and (
        "@" in rule.target_value or normalize_subject(domain=rule.target_value).domain != rule.target_value
    ):
        return False
    if rule.effect == "challenge":
        return rule.target_type == "ip" and rule.scope == "all_access"
    return (
        rule.target_type in SUPPORTED_TARGET_TYPES
        and (rule.target_type != "everyone" or rule.target_value == "")
        and any(
            SURFACE_EFFECT[surface] == rule.effect
            and rule.target_type in SURFACE_TARGET_TYPES.get(surface, SUPPORTED_TARGET_TYPES)
            for surface in SCOPE_SURFACES.get(rule.scope, ())
        )
    )


def is_protected_domain(domain: str | None) -> bool:
    return domain is not None and (
        domain.lower() == PROTECTED_DOMAIN or domain.lower().endswith(f".{PROTECTED_DOMAIN}")
    )


def _is_active(rule: SnapshotRule, now: datetime) -> bool:
    return rule.expires_at is None or rule.expires_at > now


def deciding_rule(
    index: RuleIndex, subject: Subject, surface: Surface, now: datetime, *, idna_matching: bool = False
) -> SnapshotRule | None:
    """The oldest active rule that decides this surface, or None when the subject is allowed."""
    effect = SURFACE_EFFECT[surface]
    # A rule written before the hub's save-time check still never blocks a posthog.com
    # account. Exemptions still apply to one.
    if effect == "block" and is_protected_domain(subject.domain):
        return None
    allowed_targets = SURFACE_TARGET_TYPES.get(surface)
    # Only blocks read the look-alike form: an exemption for one mailbox must not cover a different spelling.
    variants = [subject] if effect != "block" or subject.lookalike is None else [subject, subject.lookalike]
    if idna_matching and effect == "block":
        variants = [candidate for variant in variants for candidate in idna_subject_variants(variant)]
    matched = [
        rule
        for variant in variants
        for rule in candidates(index, variant)
        if rule.effect == effect
        and (allowed_targets is None or rule.target_type in allowed_targets)
        and surface in SCOPE_SURFACES.get(rule.scope, frozenset())
        and _is_active(rule, now)
        and rule_matches(rule, variant)
    ]
    return min(matched, key=lambda rule: rule.id, default=None)

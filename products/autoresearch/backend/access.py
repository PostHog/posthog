"""Feature-flag gates for the autoresearch product.

Access is controlled by the `autoresearch` feature flag. The `autoresearch-report-notebook`
flag gates the report notebook that a training run builds. Rollout is configured on each
flag in PostHog, so code only asks whether it's enabled for this user/team.

`training_refusal()` is the one gate for a training launch, from `/train` and from the daily sweep.
It adds the organization's AI data processing approval to `access_refusal()`, which alone gates
scoring and validation, because those run a trained model's saved code and call no model provider.
"""

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, AnonymousUser

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.models.organization import Organization
from posthog.models.team import Team
from posthog.permissions import posthog_feature_flag_value

from products.feature_flags.backend.facade import api as feature_flags_facade

AUTORESEARCH_FLAG = "autoresearch"
REPORT_NOTEBOOK_FLAG = "autoresearch-report-notebook"


@frozen
class AccessRefusal:
    code: str
    detail: str


def access_refusal(
    user: AbstractBaseUser | AnonymousUser | None, organization: Organization, *, team_id: int
) -> AccessRefusal | None:
    """Why autoresearch may not act for this user in this organization, or None.

    The sweep calls it before it scores or validates. A training launch calls `training_refusal()` instead.
    """
    # A null is_active counts as deactivated, as ActiveOrganizationPermission reads it.
    if not organization.is_active or organization.is_pending_deletion:
        return AccessRefusal(
            code="organization_deactivated", detail="This organization is deactivated or pending deletion."
        )
    if not has_autoresearch_access(user, team_id=team_id, organization_id=str(organization.id)):
        return AccessRefusal(code="autoresearch_not_enabled", detail="Autoresearch is not enabled for this team.")
    return None


def training_refusal(
    user: AbstractBaseUser | AnonymousUser | None, organization: Organization, *, team_id: int
) -> AccessRefusal | None:
    """Why autoresearch may not start a training run for this user in this organization, or None.

    `/train` and the sweep's kickoff call it before a training launch. The training agent sends project
    data to a model provider, so the organization must have approved AI data processing. The per-project
    limits in `limits.py` are checked after it, under the pipeline row lock.
    """
    if refusal := access_refusal(user, organization, team_id=team_id):
        return refusal
    # A null approval counts as not approved, as the other AI features read it.
    if organization.is_ai_data_processing_approved is not True:
        return AccessRefusal(
            code="ai_data_processing_not_approved",
            detail=(
                "Training sends project data to an AI model provider, so it needs AI data processing. "
                "Ask an organization admin to turn it on in organization settings."
            ),
        )
    return None


def has_autoresearch_access(
    user: AbstractBaseUser | AnonymousUser | None,
    *,
    team_id: int | None = None,
    organization_id: str | None = None,
) -> bool:
    return _flag_enabled(AUTORESEARCH_FLAG, user, team_id=team_id, organization_id=organization_id)


def has_report_notebook_access(
    user: AbstractBaseUser | AnonymousUser | None,
    *,
    team_id: int | None = None,
    organization_id: str | None = None,
) -> bool:
    return _flag_enabled(REPORT_NOTEBOOK_FLAG, user, team_id=team_id, organization_id=organization_id)


def _flag_enabled(
    flag: str,
    user: AbstractBaseUser | AnonymousUser | None,
    *,
    team_id: int | None,
    organization_id: str | None,
) -> bool:
    if not user or not user.is_authenticated:
        return False
    distinct_id = getattr(user, "distinct_id", None)
    if not distinct_id:
        return False

    # In local dev the analytics SDK is disabled; fall back to a direct ORM check.
    # DEBUG only: a production instance that disables the SDK (OPT_OUT_CAPTURE) must
    # fail closed rather than grant access on any active flag row.
    # Don't apply this in TEST mode, because tests mock feature_enabled directly.
    if settings.DEBUG and not getattr(settings, "TEST", False):
        return _local_flag_enabled(flag, team_id=team_id)

    if team_id is not None and organization_id is None:
        organization_id = _organization_id_for_team(team_id)

    # An organization-targeted rollout reaches the in-app flag evaluation, which sends the
    # organization group. The shared helper sends it too, or the product renders and every
    # request 403s. It also honors POSTHOG_FEATURE_FLAGS_FORCE_ENABLED, which a direct SDK
    # call would skip.
    if organization_id is not None:
        return bool(
            posthog_feature_flag_value(
                flag,
                distinct_id,
                organization_id=organization_id,
                team_id=team_id,
            )
        )

    # No resolvable organization: evaluate with whatever group context exists.
    groups: dict[str, str] = {}
    group_properties: dict[str, dict[str, str]] = {}
    if team_id is not None:
        groups["project"] = str(team_id)
        group_properties["project"] = {"id": str(team_id)}

    return bool(
        posthoganalytics.feature_enabled(
            flag,
            distinct_id,
            groups=groups,
            group_properties=group_properties,
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    )


def _organization_id_for_team(team_id: int) -> str | None:
    organization_id = Team.objects.filter(pk=team_id).values_list("organization_id", flat=True).first()
    return str(organization_id) if organization_id else None


def _local_flag_enabled(flag: str, *, team_id: int | None) -> bool:
    return feature_flags_facade.flag_is_active(flag, team_id=team_id)

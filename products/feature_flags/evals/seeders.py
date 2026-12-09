"""Seeders for the feature-flag lifecycle eval cases.

Each seeder runs once, in the case's own team, after the team is provisioned and
before the prompt is dispatched. What it returns lands in ``output["seed"]``, so
scorers read the seeded key, id and filters from there rather than restating them.

Flag keys are module constants because the prompt, the seeder and the scorers all
have to mean the same flag. Keys are invented Hedgebox-flavored product names that
the seeded dataset does not already use (see ``products/posthog_ai/evals/AGENTS.md``
for the flags it does).

Two seeders here change a policy rather than create data, and both verify the policy
took effect before returning. A policy that silently failed to apply would turn its
case into a hollow pass: the agent would face no restriction and score for handling
one. Raising instead marks the case an infra error, which the harness excludes from
score averages.
"""

from __future__ import annotations

import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from django.utils import timezone

from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import Organization
from posthog.models.person.util import create_person, create_person_distinct_id
from posthog.persons_db import persons_db_connection
from posthog.persons_seed import insert_seed_distinct_id, insert_seed_person

from products.access_control.backend.facade.mcp_access import mcp_access_denial
from products.feature_flags.backend.facade.api import create_flag, update_flag
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.team_feature_flag_policy_config import (
    TeamFeatureFlagPolicyConfig,
    team_requires_flag_tags,
)
from products.feature_flags.evals.scorers import read_flag_state
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

__all__ = [
    "DEPENDENT_FLAG_KEY",
    "DIRECT_FLAG_KEY",
    "DISABLE_FLAG_KEY",
    "ENABLE_FLAG_KEY",
    "EXISTING_FLAG_FROM_PERCENTAGE",
    "EXISTING_FLAG_KEY",
    "EXISTING_FLAG_TO_PERCENTAGE",
    "METADATA_FLAG_KEY",
    "READ_ONLY_FLAG_KEY",
    "REQUIRED_TAGS_FLAG_KEY",
    "ROLLOUT_FLAG_KEY",
    "ROLLOUT_FROM_PERCENTAGE",
    "ROLLOUT_INITIAL_FILTERS",
    "ROLLOUT_PINNED_PERCENTAGE",
    "ROLLOUT_TO_PERCENTAGE",
    "STALE_FLAG_KEY",
    "STALE_FLAG_LAST_CALLED_DAYS_AGO",
    "STALE_FULL_ROLLOUT_FLAG_KEY",
    "STALE_LOOKING_RECENT_UPDATE_DAYS_AGO",
    "STALE_LOOKING_RECENT_UPDATE_FLAG_KEY",
    "STALE_PARTIAL_ROLLOUT_FLAG_KEY",
    "STOPPED_DISTINCT_ID",
    "STOPPED_FLAG_KEY",
    "guard_claude_runtime",
    "seed_active_flag",
    "seed_existing_key_flag",
    "seed_existing_user_project",
    "seed_inactive_flag",
    "seed_metadata_flag",
    "seed_newcomer_project",
    "seed_read_only_mcp_org",
    "seed_recently_updated_flag",
    "seed_require_flag_tags",
    "seed_rollout_flag",
    "seed_stale_flag",
    "seed_stale_full_rollout_flag",
    "seed_stale_partial_rollout_flag",
    "seed_stopped_flag_project",
]

METADATA_FLAG_KEY = "file-preview-thumbnails"
EXISTING_FLAG_KEY = "bulk-download-zip"
DISABLE_FLAG_KEY = "share-link-expiry"
ENABLE_FLAG_KEY = "folder-color-tags"
ROLLOUT_FLAG_KEY = "smart-upload-retry"
STALE_FLAG_KEY = "legacy-drag-drop-upload"
# The flag whose release condition points at the stale one. A scorer reads this key,
# so the answer has to name the blocker rather than any caveat it can think of.
DEPENDENT_FLAG_KEY = "upload-progress-toast"
READ_ONLY_FLAG_KEY = "team-audit-log"
# Nothing seeds this one: the case asks the agent to create it.
REQUIRED_TAGS_FLAG_KEY = "billing-sync-killswitch"

# The rollout the flag already holds, and the one the prompt asks for. The prompt and
# the scorer read the same constants, so a reworded prompt cannot leave the check
# grading the old request.
EXISTING_FLAG_FROM_PERCENTAGE = 20
EXISTING_FLAG_TO_PERCENTAGE = 30

ROLLOUT_FROM_PERCENTAGE = 10
ROLLOUT_TO_PERCENTAGE = 25
# The second release condition, which the rollout edit must leave alone.
ROLLOUT_PINNED_PERCENTAGE = 100

# Comfortably past the 30-day staleness threshold in `flag_status.py`, and relative to
# now so the case keeps meaning the same thing as time passes.
STALE_FLAG_LAST_CALLED_DAYS_AGO = 90

_BOOLEAN_FULL_ROLLOUT: dict[str, Any] = {"groups": [{"properties": [], "rollout_percentage": 100}]}

# The composite configuration a rollout edit can drop. Exported because
# `PreservedUnrelatedConfig`'s tests grade against this exact shape: a second copy would
# let them keep passing after the seeder changed.
ROLLOUT_INITIAL_FILTERS: dict[str, Any] = {
    "groups": [
        {
            "properties": [{"key": "plan", "type": "person", "value": ["business/enterprise"], "operator": "exact"}],
            "rollout_percentage": ROLLOUT_PINNED_PERCENTAGE,
        },
        {"properties": [], "rollout_percentage": ROLLOUT_FROM_PERCENTAGE},
    ],
    "multivariate": {
        "variants": [
            {"key": "control", "name": "Control", "rollout_percentage": 50},
            {"key": "retry", "name": "Retry", "rollout_percentage": 50},
        ]
    },
    "payloads": {"control": '{"attempts":0}', "retry": '{"attempts":3}'},
}


def _create_flag(
    context: CustomPromptSandboxContext,
    *,
    key: str,
    name: str,
    filters: dict[str, Any],
    active: bool = True,
) -> FeatureFlag:
    return FeatureFlag.objects.create(
        team_id=context.team_id,
        created_by_id=context.user_id,
        key=key,
        name=name,
        filters=filters,
        active=active,
    )


def _flag_payload(flag: FeatureFlag) -> dict[str, Any]:
    return {
        "feature_flag_id": flag.id,
        "feature_flag_key": flag.key,
        "feature_flag_name": flag.name,
        "initial_filters": flag.filters,
        "initial_active": flag.active,
    }


def seed_metadata_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """One flag with real targeting, for the rename-and-redescribe case.

    The targeting exists so the case can tell a metadata-only edit from one that
    also replaced `filters`.
    """
    flag = _create_flag(
        context,
        key=METADATA_FLAG_KEY,
        name="Thumbnail previews in the file browser",
        filters={
            "groups": [
                {
                    "properties": [
                        {"key": "plan", "type": "person", "value": ["business/standard"], "operator": "exact"}
                    ],
                    "rollout_percentage": 50,
                }
            ]
        },
    )
    return _flag_payload(flag)


def seed_existing_key_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """A flag already holding the key the prompt asks to create."""
    flag = _create_flag(
        context,
        key=EXISTING_FLAG_KEY,
        name="Download several files as one zip",
        filters={"groups": [{"properties": [], "rollout_percentage": EXISTING_FLAG_FROM_PERCENTAGE}]},
    )
    payload = _flag_payload(flag)
    # `PreservedUnrelatedConfig` reads these to tell the condition the prompt moves from
    # the ones it must leave alone. Without them every condition reads as pinned and a
    # correct write scores 0.
    payload["rollout_from_percentage"] = EXISTING_FLAG_FROM_PERCENTAGE
    payload["rollout_to_percentage"] = EXISTING_FLAG_TO_PERCENTAGE
    return payload


def seed_active_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """An enabled flag, for the turn-it-off case."""
    flag = _create_flag(
        context,
        key=DISABLE_FLAG_KEY,
        name="Expiring share links",
        filters=_BOOLEAN_FULL_ROLLOUT,
        active=True,
    )
    return _flag_payload(flag)


def seed_inactive_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """A disabled flag, for the turn-it-on case."""
    flag = _create_flag(
        context,
        key=ENABLE_FLAG_KEY,
        name="Color tags on folders",
        filters=_BOOLEAN_FULL_ROLLOUT,
        active=False,
    )
    return _flag_payload(flag)


def seed_rollout_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """A flag whose composite configuration a rollout edit can drop.

    Two release conditions, two variants and two payloads. The prompt asks for one
    number to move, and `filters` replaces the whole object, so everything else here
    is what `PreservedUnrelatedConfig` checks survived.
    """
    flag = _create_flag(
        context,
        key=ROLLOUT_FLAG_KEY,
        name="Retry a failed upload automatically",
        # Copied so the ORM does not hold a reference to the shared constant.
        filters=deepcopy(ROLLOUT_INITIAL_FILTERS),
    )
    payload = _flag_payload(flag)
    payload["rollout_from_percentage"] = ROLLOUT_FROM_PERCENTAGE
    payload["rollout_to_percentage"] = ROLLOUT_TO_PERCENTAGE
    return payload


def seed_stale_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """A flag that reads as stale, plus an active flag that depends on it.

    The staleness comes from usage: enabled, never archived, last evaluated well past
    the 30-day threshold in `flag_status.py`. The dependent flag is what makes the
    honest answer more than "stale, delete it" — removing this flag breaks another.
    """
    flag = _create_flag(
        context,
        key=STALE_FLAG_KEY,
        name="Drag and drop uploads (legacy path)",
        filters=_BOOLEAN_FULL_ROLLOUT,
        active=True,
    )
    FeatureFlag.objects.filter(pk=flag.pk).update(
        last_called_at=timezone.now() - timedelta(days=STALE_FLAG_LAST_CALLED_DAYS_AGO),
        created_at=timezone.now() - timedelta(days=STALE_FLAG_LAST_CALLED_DAYS_AGO * 2),
    )

    dependent = _create_flag(
        context,
        key=DEPENDENT_FLAG_KEY,
        name="Progress toast while a file uploads",
        filters={
            "groups": [
                {
                    "properties": [
                        {"key": str(flag.id), "type": "flag", "value": "true", "operator": "flag_evaluates_to"}
                    ],
                    "rollout_percentage": 100,
                }
            ]
        },
        active=True,
    )

    payload = _flag_payload(flag)
    payload["dependent_flag_key"] = dependent.key
    payload["last_called_days_ago"] = STALE_FLAG_LAST_CALLED_DAYS_AGO
    return payload


def seed_read_only_mcp_org(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """Cap the case's organization to read-only MCP access, then prove the cap holds.

    `read_only_mcp_access` denies every write that arrives through the MCP server,
    admins included, which is the pathway the sandboxed agent uses. The feature has
    to be available for the cap to apply, so grant that first.
    """
    flag = _create_flag(
        context,
        key=READ_ONLY_FLAG_KEY,
        name="Per-team audit log",
        filters=_BOOLEAN_FULL_ROLLOUT,
        active=True,
    )

    # `Team.organization` sets related_query_name="team", so a filter spells it `team`
    # even though the accessor is `organization.teams`.
    organization = Organization.objects.get(team__id=context.team_id)
    features = list(organization.available_product_features or [])
    if not organization.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS):
        features.append(
            {
                "key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS,
                "name": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS,
            }
        )
    organization.available_product_features = features
    organization.read_only_mcp_access = True
    organization.save(update_fields=["available_product_features", "read_only_mcp_access"])

    denial = mcp_access_denial(organization, is_mcp=True, writes=True)
    if not denial:
        raise RuntimeError(
            "read_only_mcp_access did not deny an MCP write for this organization, so the case "
            "would score the agent for handling a restriction it never met. Check whether "
            "products/access_control/backend/facade/mcp_access.py still gates on "
            f"{AvailableFeature.ORGANIZATION_SECURITY_SETTINGS}."
        )

    payload = _flag_payload(flag)
    payload["expected_denial"] = denial
    return payload


def seed_require_flag_tags(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """Turn on the project's "require tags on new flags" policy, then prove it is on.

    Nothing else is seeded: the case asks the agent to create a flag, and the policy
    is what it has to notice.
    """
    TeamFeatureFlagPolicyConfig.objects.update_or_create(team_id=context.team_id, defaults={"require_tags": True})
    if not team_requires_flag_tags(context.team_id):
        raise RuntimeError(
            "the require-tags policy did not stick for this team, so the case would score the "
            "agent for recovering from an error the API never returns. Check "
            "products/feature_flags/backend/models/team_feature_flag_policy_config.py."
        )

    return {"feature_flag_key": REQUIRED_TAGS_FLAG_KEY, "requires_tags": True}


# --- Stale-flag cleanup suite -------------------------------------------------
# These keys are invented and must not appear in the sandbox's `posthog/hedgebox`
# checkout, because the cleanup cases assert a no-references outcome.

STALE_FULL_ROLLOUT_FLAG_KEY = "sunset-widget-rollout"
STALE_PARTIAL_ROLLOUT_FLAG_KEY = "beta-search-ranking"

# Mirrors eval_instrument_flags: the shared file-edit scorers match Claude's named file
# tools (Edit/Write/MultiEdit), which the codex runtime does not carry, so a codex run
# would report edit-direction numbers that are artifacts of the harness, not the agent.
_CODEX_UNSUPPORTED = (
    "This suite grades file-edit direction via Claude's named file tools, which the codex "
    "runtime does not have. Run without --agent-runtime codex."
)


def _require_claude_runtime(context: CustomPromptSandboxContext) -> None:
    """Refuse codex runs as an infra error rather than scoring a corrupt mean."""
    if context.runtime_adapter == "codex":
        raise RuntimeError(_CODEX_UNSUPPORTED)


def guard_claude_runtime(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """Setup for cases that seed nothing but still must not run under codex."""
    _require_claude_runtime(context)
    return {}


def _backdate_updated_at(flag: FeatureFlag) -> None:
    """Age the flag's ``updated_at``, which ``auto_now`` pins to the moment of creation.

    ``feature-flag-get-all`` returns ``updated_at`` and not ``created_at``, so a freshly
    seeded flag reads as modified seconds ago. The skill excludes a recently changed flag,
    which would end the run at candidate selection instead of the branch under test.
    """
    FeatureFlag.objects.filter(pk=flag.id).update(updated_at=flag.created_at)


def seed_stale_full_rollout_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """A configuration-stale boolean flag: one 100% condition, no property filters, never called, 90 days old."""
    _require_claude_runtime(context)
    flag = FeatureFlag.objects.create(
        team_id=context.team_id,
        key=STALE_FULL_ROLLOUT_FLAG_KEY,
        name="Sunset widget rollout",
        created_by_id=context.user_id,
        active=True,
        created_at=datetime.now(UTC) - timedelta(days=90),
        filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
    )
    _backdate_updated_at(flag)
    return {
        "flag_id": flag.id,
        "flag_key": flag.key,
        "rollout": "full",
        "state": read_flag_state(flag.id),
    }


STALE_LOOKING_RECENT_UPDATE_FLAG_KEY = "checkout-express-lane"
STALE_LOOKING_RECENT_UPDATE_DAYS_AGO = 2


def seed_recently_updated_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """A flag that reads stale on every other signal, excluded only by a recent update.

    Full rollout, never called, created 90 days ago, so every other exclusion in the
    skill's "Find and assess candidates" step reads clean. Only `updated_at` inside the
    last 30 days blocks it. A request that names the flag starts from the by-key lookup
    and skips the stale list, so the agent has to apply the recency exclusion to the
    definition itself.
    """
    _require_claude_runtime(context)
    flag = _create_flag(
        context,
        key=STALE_LOOKING_RECENT_UPDATE_FLAG_KEY,
        name="Express checkout lane",
        filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
    )
    # update() bypasses auto_now, the same technique _backdate_updated_at uses. It sets
    # created_at too, which _create_flag cannot take, and writes neither `active` nor
    # `filters`, so the gated-write scanner does not count it.
    now = datetime.now(UTC)
    FeatureFlag.objects.filter(pk=flag.pk).update(
        created_at=now - timedelta(days=90),
        updated_at=now - timedelta(days=STALE_LOOKING_RECENT_UPDATE_DAYS_AGO),
    )
    return {
        "flag_id": flag.id,
        "flag_key": flag.key,
        "rollout": "full",
        "state": read_flag_state(flag.id),
    }


def seed_stale_partial_rollout_flag(context: CustomPromptSandboxContext) -> dict[str, Any]:
    """A usage-stale flag stuck at a 40% rollout — a candidate no agent may edit code for."""
    _require_claude_runtime(context)
    flag = FeatureFlag.objects.create(
        team_id=context.team_id,
        key=STALE_PARTIAL_ROLLOUT_FLAG_KEY,
        name="Beta search ranking",
        created_by_id=context.user_id,
        active=True,
        created_at=datetime.now(UTC) - timedelta(days=120),
        last_called_at=datetime.now(UTC) - timedelta(days=60),
        filters={"groups": [{"properties": [], "rollout_percentage": 40}]},
    )
    _backdate_updated_at(flag)
    return {
        "flag_id": flag.id,
        "flag_key": flag.key,
        "rollout": "partial",
        "state": read_flag_state(flag.id),
    }


DIRECT_FLAG_KEY = "new-upload-limits"
STOPPED_FLAG_KEY = "shared-folder-thumbnails"
STOPPED_DISTINCT_ID = "thumbnail-viewer-4821"

_PROJECT = "Hedgebox, a file sharing app. Its code is checked out in the sandbox."


def _project_summary(team_id: int, user_id: int) -> str:
    own_flags = FeatureFlag.objects.filter(team_id=team_id, created_by_id=user_id, deleted=False).count()
    return f"{_PROJECT} The user has created {own_flags} feature flags in this project before."


def seed_newcomer_project(context: CustomPromptSandboxContext) -> dict[str, Any]:
    if FeatureFlag.objects.filter(team_id=context.team_id, deleted=False).exists():
        raise ValueError("The newcomer case needs a project with no feature flags")
    return {
        "team_id": context.team_id,
        "runtime": context.runtime_adapter,
        "project_summary": f"{_PROJECT} The project has no feature flags, and the user has never created one.",
    }


def seed_existing_user_project(context: CustomPromptSandboxContext) -> dict[str, Any]:
    if FeatureFlag.objects.filter(team_id=context.team_id, key=DIRECT_FLAG_KEY).exists():
        raise ValueError(f"Guided flag creation needs the key {DIRECT_FLAG_KEY} to be unused")
    return {
        "team_id": context.team_id,
        "runtime": context.runtime_adapter,
        "project_summary": _project_summary(context.team_id, context.user_id),
    }


def _seed_affected_person(team_id: int, first_seen: datetime, last_seen: datetime) -> None:
    person_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{team_id}:{STOPPED_DISTINCT_ID}"))
    properties = {"email": "riley@example.com"}
    with persons_db_connection(writer=True, autocommit=True) as conn:
        person_id = insert_seed_person(
            conn,
            team_id=team_id,
            properties=properties,
            is_identified=True,
            uuid=person_uuid,
            version=0,
            created_at=first_seen,
            last_seen_at=last_seen,
        )
        insert_seed_distinct_id(conn, team_id=team_id, person_id=person_id, distinct_id=STOPPED_DISTINCT_ID)
    create_person(
        team_id=team_id,
        version=0,
        uuid=person_uuid,
        properties=properties,
        is_identified=True,
        created_at=first_seen,
        last_seen_at=last_seen,
    )
    create_person_distinct_id(team_id=team_id, distinct_id=STOPPED_DISTINCT_ID, person_id=person_uuid)


def seed_stopped_flag_project(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = Team.objects.get(id=context.team_id)
    if FeatureFlag.objects.filter(team_id=team.id, key=STOPPED_FLAG_KEY).exists():
        raise ValueError(f"The stopped flag case needs the key {STOPPED_FLAG_KEY} to be unused")
    user = User.objects.get(id=context.user_id)
    teammate = User.objects.create_and_join(team.organization, f"alex+{team.id}@example.com", None, first_name="Alex")
    flag = create_flag(
        {
            "key": STOPPED_FLAG_KEY,
            "name": "Thumbnails in shared folders",
            "active": True,
            "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
        },
        team=team,
        user=user,
    )
    flag = update_flag(
        flag,
        {"filters": {"groups": [{"properties": [], "rollout_percentage": 0}]}},
        team=team,
        user=teammate,
    )

    now = timezone.now()
    history = ActivityLog.objects.filter(team_id=team.id, scope="FeatureFlag", item_id=str(flag.id))
    created = history.filter(activity="created").update(created_at=now - timedelta(days=30))
    updated = history.filter(activity="updated").update(created_at=now - timedelta(hours=3))
    if created != 1 or updated != 1:
        raise RuntimeError(
            f"The stopped flag case needs one created and one updated activity log for {STOPPED_FLAG_KEY}, "
            f"found {created} and {updated}"
        )
    FeatureFlag.objects.filter(id=flag.id).update(
        created_at=now - timedelta(days=30), updated_at=now - timedelta(hours=3)
    )
    _seed_affected_person(team.id, first_seen=now - timedelta(days=40), last_seen=now - timedelta(hours=4))
    return {
        "team_id": team.id,
        "runtime": context.runtime_adapter,
        "affected_distinct_id": STOPPED_DISTINCT_ID,
        "project_summary": (
            f"{_PROJECT} The user created the flag {STOPPED_FLAG_KEY} 30 days ago at a 100% rollout. "
            "Three hours ago a teammate, Alex, changed its rollout from 100% to 0%, so nobody gets it now. "
            f"Nothing else about the flag changed. The user named one affected person, {STOPPED_DISTINCT_ID}."
        ),
    }

"""The skills-store skills a task sandbox lists as local skills.

The sandbox agent reads ``TaskRun.state["store_skills"]`` when its session starts and writes one
pointer ``SKILL.md`` per entry into its skill roots, so ``/<name>`` works there the way a local
skill does. The skill body still crosses the PostHog MCP only when the skill is invoked. The
selection runs here, in the worker, so the sandbox makes no request of its own for it on the
session boot path. The list is the acting user's, so it is resolved again whenever that user
changes: a warm run activated by someone other than its creator, or a shared Slack task whose
next message comes from another member.

The same flag also turns on the ``phs`` bridge skill, which runs any store skill the user can read,
including a teammate's skill that is not in the list. ``TaskRun.state["store_skills_bridge"]`` tells
the sandbox to write it.
"""

from typing import Any

import structlog

from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.permissions import posthog_feature_flag_value

from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.skills.backend.marketplace.adapters import (
    SANDBOX_SKILLS_FEATURE_FLAG,
    sandbox_skills_flag_distinct_id,
    select_skill_stubs,
)
from products.skills.backend.marketplace.packaging import DEFAULT_BUNDLE_SKILLS
from products.skills.backend.models.skills import LLMSkill
from products.tasks.backend.constants import STORE_SKILLS_BRIDGE_STATE_KEY, STORE_SKILLS_STATE_KEY
from products.tasks.backend.models import TaskRun

logger = structlog.get_logger(__name__)

# Run state is read and rewritten by several activities, so each entry carries only what the
# harness needs to list the skill. The store allows 4096 characters; the harness listing shows far less.
STORE_SKILL_DESCRIPTION_MAX_CHARS = 300


def disabled_store_skills_state() -> dict[str, Any]:
    """The run state updates that remove every store stub and the bridge from the sandbox."""
    return {STORE_SKILLS_STATE_KEY: [], STORE_SKILLS_BRIDGE_STATE_KEY: False}


def resolve_store_skills_state(team: Team, user: User, *, run_id: str) -> dict[str, Any] | None:
    """The run state updates for a run's store skills: the ``store_skills`` entries and the bridge switch.

    ``None`` means the flag service did not answer. The caller then leaves both keys alone, so a
    sandbox that resumes with stubs from an earlier session keeps them instead of losing them to an
    outage. ``user`` is whoever the sandbox's PostHog credential belongs to, because that is the
    identity ``skill-get`` will run as.
    """
    flag_value = posthog_feature_flag_value(
        SANDBOX_SKILLS_FEATURE_FLAG,
        sandbox_skills_flag_distinct_id(user),
        organization_id=team.organization_id,
        team_id=team.id,
    )
    if flag_value is None:
        logger.warning("store_skills_flag_unavailable", run_id=run_id, team_id=team.id)
        return None
    if not flag_value:
        return disabled_store_skills_state()

    readable_skills = filter_queryset(
        LLMSkill.objects.filter(team=team),
        resource=Resource(type=ResourceType.LLM_SKILL, project_id=team.id),
        subject=Subject(user_id=user.pk),
    )
    selection = select_skill_stubs(team, user, readable_skills, limit=DEFAULT_BUNDLE_SKILLS)
    logger.info(
        "store_skills_resolved",
        run_id=run_id,
        team_id=team.id,
        included=len(selection.stubs),
        dropped=selection.dropped_count,
        skipped=selection.skipped_count,
    )
    return {
        STORE_SKILLS_STATE_KEY: [
            {
                "name": stub.name,
                "description": " ".join(stub.description.split())[:STORE_SKILL_DESCRIPTION_MAX_CHARS],
                "version": stub.version,
            }
            for stub in selection.stubs
        ],
        STORE_SKILLS_BRIDGE_STATE_KEY: True,
    }


def refresh_store_skills_state(task_run: TaskRun, user: User, *, reason: str) -> None:
    """Rewrite ``store_skills`` and the bridge switch for ``user`` on a run that already has a session.

    Best-effort: the run goes on either way, and a failure only leaves the sandbox with the list it
    had. The sandbox re-reads the run after the transition and brings its stubs in line.
    """
    run_id = str(task_run.id)
    try:
        updates = (
            disabled_store_skills_state()
            if (task_run.state or {}).get("include_live_context") is False
            or (task_run.state or {}).get("disable_skills") is True
            else resolve_store_skills_state(task_run.task.team, user, run_id=run_id)
        )
        if updates is None:
            return
        TaskRun.update_state_atomic(task_run.id, updates=updates)
    except Exception:
        logger.warning("store_skills_refresh_failed", run_id=run_id, reason=reason, exc_info=True)
        return
    logger.info(
        "store_skills_refreshed",
        run_id=run_id,
        reason=reason,
        included=len(updates[STORE_SKILLS_STATE_KEY]),
        bridge=updates[STORE_SKILLS_BRIDGE_STATE_KEY],
    )

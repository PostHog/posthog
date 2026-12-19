"""Which scout run may read the treatment text of a skill body experiment.

The skills API serves the stored skill row to every caller except the sandbox of a scout run that
an experiment exposed to a treatment variant. This module decides that one exception.
"""

from __future__ import annotations

from uuid import UUID

from posthog.dataclasses import frozen

from products.signals.backend.models import SignalScoutRun
from products.signals.backend.scout_experiments import EXPERIMENTS_PROPERTY, exposed_skill_variant, skill_variant_scouts
from products.signals.backend.scout_skill_variants import SkillVariant
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.access import is_sandbox_run_request


@frozen
class RunSkillVariant:
    skill_version: int
    variant: SkillVariant


def skill_variant_for_run(*, team_id: int, task_id: UUID, token_id: UUID, skill_name: str) -> RunSkillVariant | None:
    """The treatment text one scout run's sandbox token may read for `skill_name`, or None.

    None means the caller reads the stored row. Every check must pass: a skill body experiment
    names this scout, the newest run of the token's task is a live run of this scout, the token is
    registered on that run, the run loaded a canonical row, and its stamped `experiments` map
    exposed it to a treatment variant. A private trial run reads its trial body instead, so it
    never takes part. The caller must still serve the variant only on the row at `skill_version`.
    """
    if skill_name not in skill_variant_scouts():
        return None
    # A retried dispatch can leave several runs on one task, and the token belongs to the newest.
    run = (
        SignalScoutRun.objects.for_team(team_id)
        .filter(
            task_run__task_id=task_id,
            task_run__team_id=team_id,
            task_run__task__team_id=team_id,
            task_run__task__deleted=False,
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if run is None or run.task_run_id is None or run.skill_name != skill_name:
        return None
    # A sandbox token outlives its run, so a finished run must not keep reading its treatment arm.
    latest = tasks_facade.get_latest_run_by_task([task_id]).get(str(task_id))
    if latest is None or str(latest.id) != str(run.task_run_id) or latest.is_terminal:
        return None
    metadata = run.metadata or {}
    if "scout_trial" in metadata or metadata.get("skill_origin") != "canonical":
        return None
    if not is_sandbox_run_request(
        team_id=team_id, task_id=str(task_id), run_id=str(run.task_run_id), token_id=token_id
    ):
        return None
    variant = exposed_skill_variant(metadata.get(EXPERIMENTS_PROPERTY), skill_name)
    if variant is None:
        return None
    return RunSkillVariant(skill_version=run.skill_version, variant=variant)

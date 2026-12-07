"""Registry and resolver for scout harness experiments.

Each experiment is one feature flag in the Experiments product, evaluated on the project group.
The flag assigns the arm. This module only declares what each experiment varies and resolves the
arms that apply to one scout run. The runner sends the exposure, not this module, because an
exposure must go out only when a run really starts.

The withheld scout release experiments (`scout_harness/withheld_release_exposure.py`) assign by a
hash bucket and are not in this registry.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import TYPE_CHECKING

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

if TYPE_CHECKING:
    from posthog.models.team.team import Team

CONTROL_VARIANT = "control"


class ExperimentUnit(StrEnum):
    # A project unit suits a change that leaves state later runs or readers share: the scratchpad,
    # the inbox, self-improvement. A run unit needs a run-id mode, which does not exist yet.
    PROJECT = "project"


class ExperimentVaries(StrEnum):
    PROMPT_SECTION = "prompt_section"
    RUNNER_BEHAVIOR = "runner_behavior"
    MODEL_RUNTIME = "model_runtime"
    SKILL_BODY = "skill_body"


@frozen
class ScoutExperiment:
    flag_key: str
    variants: tuple[str, ...]
    unit: ExperimentUnit
    varies: ExperimentVaries
    description: str
    # Empty means every scout in the fleet.
    scouts: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not self.flag_key:
            raise ValueError("A scout experiment needs a flag key")
        if CONTROL_VARIANT not in self.variants:
            raise ValueError(f"Scout experiment {self.flag_key} has no {CONTROL_VARIANT!r} variant")
        if len(self.variants) < 2:
            raise ValueError(f"Scout experiment {self.flag_key} needs a variant other than {CONTROL_VARIANT!r}")
        if len(set(self.variants)) != len(self.variants):
            raise ValueError(f"Scout experiment {self.flag_key} repeats a variant")

    def applies_to(self, skill_name: str) -> bool:
        return not self.scouts or skill_name in self.scouts


@frozen
class ScoutExperimentAssignment:
    flag_key: str
    variant: str
    # False when the project is not in the rollout or the flag could not be read. The run then
    # behaves as control, and no exposure goes out, so the Experiments product does not count it.
    exposed: bool


@frozen
class ScoutExperimentResolution:
    assignments: tuple[ScoutExperimentAssignment, ...] = ()

    def variant_for(self, experiment: ScoutExperiment) -> str:
        for assignment in self.assignments:
            if assignment.flag_key == experiment.flag_key:
                return assignment.variant
        return CONTROL_VARIANT

    @property
    def exposed(self) -> tuple[ScoutExperimentAssignment, ...]:
        return tuple(assignment for assignment in self.assignments if assignment.exposed)


def validated_registry(*experiments: ScoutExperiment) -> tuple[ScoutExperiment, ...]:
    flag_keys = [experiment.flag_key for experiment in experiments]
    duplicates = sorted({flag_key for flag_key in flag_keys if flag_keys.count(flag_key) > 1})
    if duplicates:
        raise ValueError(f"Scout experiments share a flag key: {', '.join(duplicates)}")
    return experiments


SCOUT_EXPERIMENTS: tuple[ScoutExperiment, ...] = validated_registry()


def assignment_from_flag_response(experiment: ScoutExperiment, response: object) -> ScoutExperimentAssignment:
    if isinstance(response, str) and response in experiment.variants:
        return ScoutExperimentAssignment(flag_key=experiment.flag_key, variant=response, exposed=True)
    return ScoutExperimentAssignment(flag_key=experiment.flag_key, variant=CONTROL_VARIANT, exposed=False)


def resolve_scout_experiments(
    team: Team,
    *,
    skill_name: str,
    experiments: Sequence[ScoutExperiment] = SCOUT_EXPERIMENTS,
) -> ScoutExperimentResolution:
    """Resolve the arm of each experiment that applies to one run of `skill_name`.

    This never raises. An experiment whose flag cannot be read resolves to control with no exposure.
    """
    return ScoutExperimentResolution(
        assignments=tuple(
            _resolve_assignment(team, experiment) for experiment in experiments if experiment.applies_to(skill_name)
        )
    )


def _resolve_assignment(team: Team, experiment: ScoutExperiment) -> ScoutExperimentAssignment:
    try:
        response = posthoganalytics.get_feature_flag(
            experiment.flag_key,
            str(team.uuid),
            groups={"project": str(team.uuid)},
            group_properties={"project": {"id": team.id, "uuid": str(team.uuid)}},
            # The runner sends `$experiment_exposure` itself when a run starts, so a run that is
            # resolved and then skipped does not count as exposed.
            send_feature_flag_events=False,
        )
    except Exception as error:
        capture_exception(error)
        response = None
    return assignment_from_flag_response(experiment, response)

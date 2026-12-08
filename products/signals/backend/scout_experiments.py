"""Registry and resolver for scout harness experiments.

Each experiment is one feature flag in the Experiments product, evaluated on the project group.
The flag assigns the arm. This module only declares what each experiment varies and resolves the
arms that apply to one scout run. The runner sends the exposure, not this module, because an
exposure must go out only when a run really starts.

The withheld scout release experiments (`scout_harness/withheld_release_exposure.py`) assign by a
hash bucket and are not in this registry.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

if TYPE_CHECKING:
    from posthog.models.team.team import Team

CONTROL_VARIANT = "control"
# The run metadata and event key that maps each flag key to the variant the run was exposed to.
EXPERIMENTS_PROPERTY = "experiments"
FEATURE_PROPERTY_PREFIX = "$feature/"


class ExperimentUnit(StrEnum):
    # A project unit suits a change that leaves state later runs or readers share: the scratchpad,
    # the inbox, self-improvement. A run unit needs a run-id mode, which does not exist yet.
    PROJECT = "project"


class ExperimentVaries(StrEnum):
    PROMPT_SECTION = "prompt_section"
    RUNNER_BEHAVIOR = "runner_behavior"
    MODEL_RUNTIME = "model_runtime"
    SKILL_BODY = "skill_body"


class ScoutPromptSection(StrEnum):
    REPORT_WRITING_STYLE = "report_writing_style"
    RESEARCH_WRITING_STYLE = "research_writing_style"
    IMPLEMENTATION_WRITING_STYLE = "implementation_writing_style"


@frozen
class ScoutExperiment:
    flag_key: str
    variants: tuple[str, ...]
    unit: ExperimentUnit
    varies: ExperimentVaries
    description: str
    # Empty means every scout in the fleet.
    scouts: frozenset[str] = frozenset()
    prompt_sections: Mapping[ScoutPromptSection, Mapping[str, str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.flag_key:
            raise ValueError("A scout experiment needs a flag key")
        if CONTROL_VARIANT not in self.variants:
            raise ValueError(f"Scout experiment {self.flag_key} has no {CONTROL_VARIANT!r} variant")
        if len(self.variants) < 2:
            raise ValueError(f"Scout experiment {self.flag_key} needs a variant other than {CONTROL_VARIANT!r}")
        if len(set(self.variants)) != len(self.variants):
            raise ValueError(f"Scout experiment {self.flag_key} repeats a variant")
        if any(variants.keys() - self.variants for variants in self.prompt_sections.values()):
            raise ValueError(f"Scout experiment {self.flag_key} has prompt text for an undeclared variant")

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

    def run_properties(self) -> dict[str, Any]:
        """The keys a run stamps on its metadata and on both lifecycle events.

        Only exposed arms are stamped. A project outside the rollout behaves as control but is not in
        the experiment, so stamping it as control would mix it into the control arm of a readout.
        Empty when no experiment exposed the run.
        """
        variants = {assignment.flag_key: assignment.variant for assignment in self.exposed}
        if not variants:
            return {}
        return {
            **{f"{FEATURE_PROPERTY_PREFIX}{flag_key}": variant for flag_key, variant in variants.items()},
            EXPERIMENTS_PROPERTY: variants,
        }


def validated_registry(*experiments: ScoutExperiment) -> tuple[ScoutExperiment, ...]:
    flag_keys = [experiment.flag_key for experiment in experiments]
    duplicates = sorted({flag_key for flag_key in flag_keys if flag_keys.count(flag_key) > 1})
    if duplicates:
        raise ValueError(f"Scout experiments share a flag key: {', '.join(duplicates)}")
    sections = [section for experiment in experiments for section in experiment.prompt_sections]
    if len(sections) != len(set(sections)):
        raise ValueError("Scout experiments share a prompt section")
    return experiments


_PLAIN_WRITING_STYLE = "Write everything you produce in plain, direct language."
_POSTHOG_VOICE_WRITING_STYLE = (
    "Write everything you produce the way a PostHog engineer tells a colleague what they found: direct, friendly, "
    "plain words. Say what happened and what to do next. No jargon, no hype, no clever phrasing. Use sentence case "
    "and no em-dashes."
)

SCOUT_EXPERIMENTS: tuple[ScoutExperiment, ...] = validated_registry(
    ScoutExperiment(
        flag_key="scout-report-writing-style",
        variants=(CONTROL_VARIANT, "plain", "posthog-voice"),
        unit=ExperimentUnit.PROJECT,
        varies=ExperimentVaries.PROMPT_SECTION,
        description="Simplified Technical English against plain language in reports, research and implementation",
        prompt_sections={
            ScoutPromptSection.REPORT_WRITING_STYLE: {
                "plain": "- **Style:** write the title and summary in plain, direct language.",
                "posthog-voice": (
                    "- **Style:** write the title and summary the way a PostHog engineer tells a colleague what they "
                    "found: direct, friendly, plain words. Say what happened and what to do next. No jargon, no hype, "
                    "no clever phrasing. Use sentence case and no em-dashes."
                ),
            },
            ScoutPromptSection.RESEARCH_WRITING_STYLE: {
                "plain": _PLAIN_WRITING_STYLE,
                "posthog-voice": _POSTHOG_VOICE_WRITING_STYLE,
            },
            ScoutPromptSection.IMPLEMENTATION_WRITING_STYLE: {
                "plain": _PLAIN_WRITING_STYLE,
                "posthog-voice": _POSTHOG_VOICE_WRITING_STYLE,
            },
        },
    ),
)


def experiment_prompt_text(
    resolution: ScoutExperimentResolution | None,
    section: ScoutPromptSection,
    *,
    default: str,
) -> str | None:
    """Return late text for an exposed arm, or None to keep the default in place."""
    if resolution is None:
        return None

    exposed_variants = {assignment.flag_key: assignment.variant for assignment in resolution.exposed}
    for experiment in SCOUT_EXPERIMENTS:
        if section in experiment.prompt_sections and experiment.flag_key in exposed_variants:
            return experiment.prompt_sections[section].get(exposed_variants[experiment.flag_key], default)
    return None


def assignment_from_flag_response(experiment: ScoutExperiment, response: object) -> ScoutExperimentAssignment:
    if isinstance(response, str) and response in experiment.variants:
        return ScoutExperimentAssignment(flag_key=experiment.flag_key, variant=response, exposed=True)
    return ScoutExperimentAssignment(flag_key=experiment.flag_key, variant=CONTROL_VARIANT, exposed=False)


def resolve_scout_experiments(
    team: Team,
    *,
    skill_name: str,
    experiments: Sequence[ScoutExperiment] | None = None,
) -> ScoutExperimentResolution:
    """Resolve the arm of each experiment that applies to one run of `skill_name`.

    `experiments` defaults to `SCOUT_EXPERIMENTS`, read at call time. This never raises. An experiment
    whose flag cannot be read resolves to control with no exposure.
    """
    registry = SCOUT_EXPERIMENTS if experiments is None else experiments
    return ScoutExperimentResolution(
        assignments=tuple(
            _resolve_assignment(team, experiment) for experiment in registry if experiment.applies_to(skill_name)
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

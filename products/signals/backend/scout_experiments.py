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
from pathlib import Path
from typing import TYPE_CHECKING, Any

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

from products.signals.backend.scout_skill_variants import (
    SkillVariant,
    SkillVariantKey,
    load_skill_variant,
    validate_skill_variant_dirs,
)

if TYPE_CHECKING:
    from posthog.models.team.team import Team

CONTROL_VARIANT = "control"
# The run metadata and event key that maps each flag key to the variant the run was exposed to.
EXPERIMENTS_PROPERTY = "experiments"
FEATURE_PROPERTY_PREFIX = "$feature/"
# The run metadata and event key for the digest of the skill text a skill body experiment served.
SERVED_SKILL_SHA256_PROPERTY = "served_skill_sha256"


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
    SPEND = "spend"
    SPEND_SELF_IMPROVEMENT = "spend_self_improvement"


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
        if self.varies == ExperimentVaries.SKILL_BODY and (len(self.scouts) != 1 or self.prompt_sections):
            # The variant text lives under one scout's skill directory, and a run reads only its own skill.
            raise ValueError(f"Skill body experiment {self.flag_key} must name exactly one scout and no prompt text")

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
    # Set by the runner when a skill body experiment exposed the run, in either arm.
    served_skill_sha256: str | None = None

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
        variants = self.exposed_variants()
        if not variants:
            return {}
        properties: dict[str, Any] = {
            **{f"{FEATURE_PROPERTY_PREFIX}{flag_key}": variant for flag_key, variant in variants.items()},
            EXPERIMENTS_PROPERTY: variants,
        }
        if self.served_skill_sha256 is not None:
            properties[SERVED_SKILL_SHA256_PROPERTY] = self.served_skill_sha256
        return properties

    def exposed_variants(self) -> dict[str, str]:
        return {assignment.flag_key: assignment.variant for assignment in self.exposed}

    def exposes_skill_body_experiment(self) -> bool:
        skill_body_flags = {e.flag_key for e in SCOUT_EXPERIMENTS if e.varies == ExperimentVaries.SKILL_BODY}
        return any(assignment.flag_key in skill_body_flags for assignment in self.exposed)


def validated_registry(*experiments: ScoutExperiment, skills_dir: Path | None = None) -> tuple[ScoutExperiment, ...]:
    flag_keys = [experiment.flag_key for experiment in experiments]
    duplicates = sorted({flag_key for flag_key in flag_keys if flag_keys.count(flag_key) > 1})
    if duplicates:
        raise ValueError(f"Scout experiments share a flag key: {', '.join(duplicates)}")
    sections = [section for experiment in experiments for section in experiment.prompt_sections]
    if len(sections) != len(set(sections)):
        raise ValueError("Scout experiments share a prompt section")
    skill_body = [experiment for experiment in experiments if experiment.varies == ExperimentVaries.SKILL_BODY]
    skill_body_scouts = [scout for experiment in skill_body for scout in experiment.scouts]
    if len(skill_body_scouts) != len(set(skill_body_scouts)):
        # A run reads one skill, so two treatments of one scout would leave the served text undefined.
        raise ValueError("Skill body experiments share a scout")
    validate_skill_variant_dirs(
        {
            SkillVariantKey(skill_name=scout, flag_key=experiment.flag_key): frozenset(experiment.variants)
            - {CONTROL_VARIANT}
            for experiment in skill_body
            for scout in experiment.scouts
        },
        skills_dir=skills_dir,
    )
    return experiments


_PLAIN_WRITING_STYLE = "Write everything you produce in plain, direct language."
_POSTHOG_VOICE_WRITING_STYLE = (
    "Write everything you produce the way a PostHog engineer tells a colleague what they found: direct, friendly, "
    "plain words. Say what happened and what to do next. No jargon, no hype, no clever phrasing. Use sentence case "
    "and no em-dashes."
)

SPEND_AWARE_VARIANT = "spend-aware"

_SPEND = """# Spend

Every run is metered: it costs this project AI credits, and a run that finds nothing costs credits too. Work economically:

- When nothing your skill watches has changed since your last run, close out early with a short summary instead of repeating its reads.
- Do not re-read what this run already holds, and prefer narrow reads: `keys_only` or a short `content_max_chars` on scratchpad searches, a `limit` and only the columns you need on queries.
- Your skill body and any note for this run come first. Exploration your skill asks for is work, not waste: never skip a check it requires or drop a finding to save credits.

*Your spend*, at the end of this prompt, gives this scout's recent recorded usage on this project. It is absent when the scout is not billed or has too few runs to read."""

# A config change is suggested, never applied: the owner decides, and a scout run holds no scope to
# change its own config.
_SPEND_SELF_IMPROVEMENT = """# Suggest changes that cut spend

This adds to *Suggest improvements to your own skill*, and the same bar, escalation and upkeep apply. Spending for no result is a reason to suggest a change too. When this run shows that the scout spends credits without producing anything (a step that has paid off on none of the recent runs, a read that returns far more than the run uses, a run that could only repeat the last one because its input had not changed), suggest the cheapest fix. Prefer removing or narrowing a step to adding a rule, because a longer skill body costs every later run. This is the one case where an `improve:` entry can suggest a change to your config instead of your skill body: a pre-check query that skips runs with nothing new, a slower or cron schedule, a workflow trigger with a backstop schedule, or a spend limit. Name the `managing-self-driving-spend` skill, which explains these controls to the owner. Key the entry `improve:<your-skill-name>:spend`. In it, and in any report, give the figures from *Your spend* (credits with their USD value), what the change would save in rough terms, and what the owner would give up. A report about a config change uses the same fields, with the setting in place of the skill change, and its suggested prompt names the scout and the setting. Never change your own config, and suggest nothing about spend when *Your spend* is absent."""

SPEND_AWARENESS_EXPERIMENT = ScoutExperiment(
    flag_key="scout-spend-awareness",
    variants=(CONTROL_VARIANT, SPEND_AWARE_VARIANT),
    unit=ExperimentUnit.PROJECT,
    varies=ExperimentVaries.PROMPT_SECTION,
    description="Scouts are told that runs cost credits, shown their own recent spend, and may suggest a cheaper config",
    prompt_sections={
        ScoutPromptSection.SPEND: {SPEND_AWARE_VARIANT: _SPEND},
        ScoutPromptSection.SPEND_SELF_IMPROVEMENT: {SPEND_AWARE_VARIANT: _SPEND_SELF_IMPROVEMENT},
    },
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
    SPEND_AWARENESS_EXPERIMENT,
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


def exposed_skill_variant(variants: object, skill_name: str) -> SkillVariant | None:
    """The treatment text that a run's `experiments` map exposes it to for `skill_name`, if any.

    `variants` comes from stored run metadata, so its shape is checked rather than trusted.
    """
    if not isinstance(variants, dict):
        return None
    for experiment in SCOUT_EXPERIMENTS:
        if experiment.varies != ExperimentVaries.SKILL_BODY or skill_name not in experiment.scouts:
            continue
        variant = variants.get(experiment.flag_key)
        if isinstance(variant, str) and variant != CONTROL_VARIANT and variant in experiment.variants:
            return load_skill_variant(skill_name, experiment.flag_key, variant)
    return None


def skill_variant_scouts() -> frozenset[str]:
    return frozenset(
        scout
        for experiment in SCOUT_EXPERIMENTS
        if experiment.varies == ExperimentVaries.SKILL_BODY
        for scout in experiment.scouts
    )


def assignment_from_flag_response(experiment: ScoutExperiment, response: object) -> ScoutExperimentAssignment:
    if isinstance(response, str) and response in experiment.variants:
        return ScoutExperimentAssignment(flag_key=experiment.flag_key, variant=response, exposed=True)
    return ScoutExperimentAssignment(flag_key=experiment.flag_key, variant=CONTROL_VARIANT, exposed=False)


def resolve_scout_experiments(
    team: Team,
    *,
    skill_name: str,
    canonical_skill: bool = True,
    experiments: Sequence[ScoutExperiment] | None = None,
) -> ScoutExperimentResolution:
    """Resolve the arm of each experiment that applies to one run of `skill_name`.

    `experiments` defaults to `SCOUT_EXPERIMENTS`, read at call time. This never raises. An experiment
    whose flag cannot be read resolves to control with no exposure. A skill body experiment does not
    apply to a run that loaded a project's own edit of the scout (`canonical_skill=False`), because
    that run reads the project's text in every arm.
    """
    registry = SCOUT_EXPERIMENTS if experiments is None else experiments
    return ScoutExperimentResolution(
        assignments=tuple(
            _resolve_assignment(team, experiment)
            for experiment in registry
            if experiment.applies_to(skill_name)
            and (canonical_skill or experiment.varies != ExperimentVaries.SKILL_BODY)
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

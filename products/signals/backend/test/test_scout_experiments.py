from datetime import UTC, datetime

from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.signals.backend.auto_start import _build_autostart_task_description
from products.signals.backend.models import SignalScoutRun
from products.signals.backend.report_generation.research import build_initial_research_prompt
from products.signals.backend.scout_experiments import (
    CONTROL_VARIANT,
    ExperimentUnit,
    ExperimentVaries,
    ScoutExperiment,
    ScoutExperimentAssignment,
    ScoutExperimentResolution,
    ScoutPromptSection,
    assignment_from_flag_response,
    resolve_scout_experiments,
    validated_registry,
)
from products.signals.backend.scout_harness.prompt import build_run_prompt
from products.signals.backend.scout_harness.skill_loader import LoadedSkill
from products.signals.backend.scout_harness.tools.report_author import ScoutRunReportAuthor
from products.signals.backend.temporal.types import SignalData

_FLAG_PATH = "products.signals.backend.scout_experiments.posthoganalytics.get_feature_flag"


def _experiment(
    flag_key: str = "scout-writing-style",
    variants: tuple[str, ...] = (CONTROL_VARIANT, "plain"),
    scouts: frozenset[str] = frozenset(),
) -> ScoutExperiment:
    return ScoutExperiment(
        flag_key=flag_key,
        variants=variants,
        unit=ExperimentUnit.PROJECT,
        varies=ExperimentVaries.PROMPT_SECTION,
        description="Report writing style",
        scouts=scouts,
    )


class TestScoutExperimentRegistry(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_flag_key", "", (CONTROL_VARIANT, "plain")),
            ("no_control", "scout-writing-style", ("plain", "posthog-voice")),
            ("control_only", "scout-writing-style", (CONTROL_VARIANT,)),
            ("repeated_variant", "scout-writing-style", (CONTROL_VARIANT, "plain", "plain")),
        ]
    )
    def test_rejects_an_entry_that_cannot_run_as_an_experiment(
        self, _name: str, flag_key: str, variants: tuple[str, ...]
    ) -> None:
        with self.assertRaises(ValueError):
            _experiment(flag_key=flag_key, variants=variants)

    def test_rejects_two_entries_on_one_flag(self) -> None:
        with self.assertRaisesRegex(ValueError, "scout-writing-style"):
            validated_registry(_experiment(), _experiment(variants=(CONTROL_VARIANT, "posthog-voice")))


class TestScoutExperimentResolver(SimpleTestCase):
    @parameterized.expand(
        [
            ("test_arm", "plain", "plain", True),
            ("control_arm", CONTROL_VARIANT, CONTROL_VARIANT, True),
            ("not_in_rollout", None, CONTROL_VARIANT, False),
            ("flag_off", False, CONTROL_VARIANT, False),
            ("boolean_flag", True, CONTROL_VARIANT, False),
            ("undeclared_arm", "posthog-voice", CONTROL_VARIANT, False),
        ]
    )
    def test_only_a_declared_arm_is_exposed(self, _name: str, response: object, variant: str, exposed: bool) -> None:
        assert assignment_from_flag_response(_experiment(), response) == ScoutExperimentAssignment(
            flag_key="scout-writing-style", variant=variant, exposed=exposed
        )

    def test_resolves_in_scope_experiments_and_a_flag_outage_falls_back_to_control(self) -> None:
        fleet_wide = _experiment(flag_key="scout-fleet-wide")
        general_only = _experiment(flag_key="scout-general-only", scouts=frozenset({"signals-scout-general"}))
        broken = _experiment(flag_key="scout-broken")

        def flag_response(flag_key: str, *_args: object, **_kwargs: object) -> str:
            if flag_key == "scout-broken":
                raise RuntimeError("flags unavailable")
            return "plain"

        with (
            patch(_FLAG_PATH, side_effect=flag_response) as flag,
            patch("products.signals.backend.scout_experiments.capture_exception"),
        ):
            resolution = resolve_scout_experiments(
                Mock(id=123, uuid="project-uuid"),
                skill_name="signals-scout-error-tracking",
                experiments=(fleet_wide, general_only, broken),
            )

        assert resolution.variant_for(fleet_wide) == "plain"
        assert resolution.variant_for(general_only) == CONTROL_VARIANT
        assert resolution.variant_for(broken) == CONTROL_VARIANT
        assert [assignment.flag_key for assignment in resolution.exposed] == ["scout-fleet-wide"]
        assert resolution.run_properties() == {
            "$feature/scout-fleet-wide": "plain",
            "experiments": {"scout-fleet-wide": "plain"},
        }
        assert [call.args[0] for call in flag.call_args_list] == ["scout-fleet-wide", "scout-broken"]
        assert flag.call_args.kwargs["groups"] == {"project": "project-uuid"}
        assert flag.call_args.kwargs["send_feature_flag_events"] is False


class TestReportCarriesRunExperiments(SimpleTestCase):
    def test_report_events_copy_every_experiment_the_run_was_stamped_with(self) -> None:
        run = SignalScoutRun(
            skill_name="signals-scout-general",
            skill_version=3,
            metadata={
                "$feature/self-driving-first-report-model": "test-terra",
                "experiment_variant": "test-terra",
                "$feature/scout-writing-style": "plain",
                "experiments": {"scout-writing-style": "plain"},
                "runtime": "acp",
                "harness_prompt_version": "v9",
            },
        )

        properties = ScoutRunReportAuthor(run=run).event_properties()

        assert {key: properties.get(key) for key in run.metadata or {}} == {
            "$feature/self-driving-first-report-model": "test-terra",
            "experiment_variant": "test-terra",
            "$feature/scout-writing-style": "plain",
            "experiments": {"scout-writing-style": "plain"},
            "runtime": "acp",
            "harness_prompt_version": None,
        }


def _render_writing_style_prompts(resolution: ScoutExperimentResolution) -> tuple[str, str, str]:
    signal = SignalData(
        signal_id="signal-1",
        content="The settings panel takes two clicks to open.",
        source_product="conversations",
        source_type="ticket",
        source_id="ticket-1",
        weight=1,
        timestamp=datetime(2026, 12, 1, tzinfo=UTC),
    )
    report = build_run_prompt(
        LoadedSkill(
            name="example-scout",
            version=1,
            body="Watch settings.",
            description="Example",
            files=[],
            skill_id="skill-1",
            origin="canonical",
            authors=[],
            allowed_tools=["emit_report"],
        ),
        run_id="run-1",
        team_id=1,
        started_at=signal.timestamp,
        scout_experiments=resolution,
    )
    research = build_initial_research_prompt(signal, 1, scout_experiments=resolution)
    implementation = _build_autostart_task_description(
        report_id="report-1",
        team_id=1,
        summary="The settings panel takes two clicks to open.",
        repository="example/app",
        priority=None,
        scout_experiments=resolution,
    )
    return report, research, implementation


class TestPromptVariants(SimpleTestCase):
    @parameterized.expand(
        [
            ("control", "control", True),
            ("outside_rollout", "control", False),
            ("variant", "short", True),
            ("remove_style", "omit", True),
        ]
    )
    def test_exposed_arms_render_their_writing_style_at_the_end(self, _name: str, variant: str, exposed: bool) -> None:
        report_style = "Use concrete examples in the report."
        research_style = "State the evidence in {count} sentences."
        implementation_style = "Give one example in the pull request."
        experiment = ScoutExperiment(
            flag_key="example-writing-style",
            variants=("control", "short", "omit"),
            unit=ExperimentUnit.PROJECT,
            varies=ExperimentVaries.PROMPT_SECTION,
            description="Example prompt section override",
            prompt_sections={
                ScoutPromptSection.REPORT_WRITING_STYLE: {"short": report_style, "omit": ""},
                ScoutPromptSection.RESEARCH_WRITING_STYLE: {"short": research_style, "omit": ""},
                ScoutPromptSection.IMPLEMENTATION_WRITING_STYLE: {"short": implementation_style, "omit": ""},
            },
        )
        resolution = ScoutExperimentResolution(
            assignments=(ScoutExperimentAssignment(flag_key=experiment.flag_key, variant=variant, exposed=exposed),)
        )

        with patch("products.signals.backend.scout_experiments.SCOUT_EXPERIMENTS", (experiment,)):
            report, research, implementation = _render_writing_style_prompts(resolution)

        for prompt, style in (
            (report, report_style),
            (research, research_style),
            (implementation, implementation_style),
        ):
            prefix, last_section = prompt.rsplit("\n\n", 1)
            assert ("Simplified Technical English" in prefix) == (variant == "control" and not exposed)
            assert ("Simplified Technical English" in last_section) == (variant == "control" and exposed)
            assert prompt.endswith(style) == (variant == "short")
            for other_style in {report_style, research_style, implementation_style} - {style}:
                assert other_style not in prompt

    @parameterized.expand(
        [
            ("plain", "plain", True),
            ("posthog_voice", "posthog-voice", True),
            ("plain_outside_rollout", "plain", False),
            ("posthog_voice_outside_rollout", "posthog-voice", False),
        ]
    )
    def test_report_writing_style_experiment_switches_every_writing_instruction(
        self, _name: str, variant: str, exposed: bool
    ) -> None:
        resolution = ScoutExperimentResolution(
            assignments=(
                ScoutExperimentAssignment(
                    flag_key="scout-report-writing-style",
                    variant=variant if exposed else CONTROL_VARIANT,
                    exposed=exposed,
                ),
            )
        )
        posthog_voice = (
            "the way a PostHog engineer tells a colleague what they found: direct, friendly, plain words. "
            "Say what happened and what to do next. No jargon, no hype, no clever phrasing. "
            "Use sentence case and no em-dashes."
        )
        styles = {
            "plain": (
                "- **Style:** write the title and summary in plain, direct language.",
                "Write everything you produce in plain, direct language.",
            ),
            "posthog-voice": (
                f"- **Style:** write the title and summary {posthog_voice}",
                f"Write everything you produce {posthog_voice}",
            ),
        }
        report_style, task_style = styles[variant]

        report, research, implementation = _render_writing_style_prompts(resolution)

        for prompt, style in ((report, report_style), (research, task_style), (implementation, task_style)):
            assert prompt.endswith(style) == exposed
            assert ("Simplified Technical English" in prompt) == (not exposed)

import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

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
from products.signals.backend.scout_harness.lazy_seed import _compute_canonical_hash, _parse_canonical_skill
from products.signals.backend.scout_harness.prompt import build_run_prompt
from products.signals.backend.scout_harness.skill_loader import LoadedSkill
from products.signals.backend.scout_harness.tools.report_author import ScoutRunReportAuthor
from products.signals.backend.scout_skill_variants import SkillVariantFile, read_skill_variant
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


_SCOUT = "signals-scout-example"
_SKILL_FLAG = "scout-example-skill"


def _skill_experiment(variants: tuple[str, ...] = (CONTROL_VARIANT, "lean"), flag_key: str = _SKILL_FLAG):
    return ScoutExperiment(
        flag_key=flag_key,
        variants=variants,
        unit=ExperimentUnit.PROJECT,
        varies=ExperimentVaries.SKILL_BODY,
        description="Leaner example scout",
        scouts=frozenset({_SCOUT}),
    )


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _symlink_outside(variant_dir: Path) -> None:
    outside = variant_dir.parents[3] / "outside.txt"
    _write(outside, "not part of the skill")
    (variant_dir / "references").mkdir(parents=True, exist_ok=True)
    (variant_dir / "references" / "outside.txt").symlink_to(outside)


def _fill_past_the_total_cap(variant_dir: Path) -> None:
    for index in range(17):
        _write(variant_dir / "references" / f"part-{index}.md", "x" * 999_999)


class TestSkillBodyExperimentRegistry(SimpleTestCase):
    def setUp(self) -> None:
        self.skills_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.skill_dir = self.skills_dir / _SCOUT
        _write(
            self.skill_dir / "SKILL.md",
            f"---\nname: {_SCOUT}\ndescription: Example scout\n---\nCanonical body\n",
        )
        _write(self.skill_dir / "references" / "guide.md", "canonical guide")
        self.variant_dir = self.skill_dir / "variants" / _SKILL_FLAG / "lean"

    def test_variant_replaces_and_adds_text_without_changing_the_synced_skill(self) -> None:
        synced_hash = _compute_canonical_hash(_parse_canonical_skill(self.skill_dir))
        _write(self.variant_dir / "SKILL.md", "---\nallowed-tools: [emit_report]\n---\nLean body\n")
        _write(self.variant_dir / "references" / "guide.md", "lean guide")
        _write(self.variant_dir / "scripts" / "check.py", "print('lean')")

        validated_registry(_skill_experiment(), skills_dir=self.skills_dir)
        variant = read_skill_variant(_SCOUT, _SKILL_FLAG, "lean", skills_dir=self.skills_dir)

        assert variant.body == "Lean body\n"
        assert variant.files == (
            SkillVariantFile.from_content(path="references/guide.md", content="lean guide"),
            SkillVariantFile.from_content(path="scripts/check.py", content="print('lean')"),
        )
        assert _compute_canonical_hash(_parse_canonical_skill(self.skill_dir)) == synced_hash

    @parameterized.expand(
        [
            ("missing_variant", False, lambda d: None),
            ("empty_variant", False, lambda d: d.mkdir(parents=True)),
            ("control_has_a_directory", True, lambda d: _write(d.parent / CONTROL_VARIANT / "SKILL.md", "x")),
            ("undeclared_variant", True, lambda d: _write(d.parent / "verbose" / "SKILL.md", "x")),
            ("undeclared_flag", True, lambda d: _write(d.parent.parent / "other-flag" / "lean" / "SKILL.md", "x")),
            ("file_outside_the_bundle", True, lambda d: _write(d / "assets" / "logo.svg", "<svg/>")),
            ("loose_file", True, lambda d: _write(d / "notes.md", "x")),
            ("file_over_the_sync_cap", True, lambda d: _write(d / "references" / "big.md", "x" * 1_000_001)),
            ("variant_over_the_total_cap", True, _fill_past_the_total_cap),
            ("symlink_out_of_the_repo", True, _symlink_outside),
        ]
    )
    def test_registry_rejects_variant_directories_that_disagree_with_the_experiment(
        self, _name: str, writes_body: bool, arrange: Callable[[Path], None]
    ) -> None:
        if writes_body:
            _write(self.variant_dir / "SKILL.md", "Lean body")
        arrange(self.variant_dir)

        with self.assertRaises(ValueError):
            validated_registry(_skill_experiment(), skills_dir=self.skills_dir)

    @parameterized.expand(
        [
            ("no_scout", frozenset()),
            ("two_scouts", frozenset({_SCOUT, "signals-scout-general"})),
        ]
    )
    def test_a_skill_body_experiment_names_exactly_one_scout(self, _name: str, scouts: frozenset[str]) -> None:
        with self.assertRaises(ValueError):
            ScoutExperiment(
                flag_key=_SKILL_FLAG,
                variants=(CONTROL_VARIANT, "lean"),
                unit=ExperimentUnit.PROJECT,
                varies=ExperimentVaries.SKILL_BODY,
                description="Leaner example scout",
                scouts=scouts,
            )

    def test_two_skill_body_experiments_cannot_share_a_scout(self) -> None:
        with self.assertRaisesRegex(ValueError, "share a scout"):
            validated_registry(
                _skill_experiment(), _skill_experiment(flag_key="scout-example-other"), skills_dir=self.skills_dir
            )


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

    @parameterized.expand(
        [("canonical_row", True, ["scout-example-skill", "scout-prompt"]), ("edited_row", False, ["scout-prompt"])]
    )
    def test_a_project_edit_of_the_scout_takes_no_part_in_a_skill_body_experiment(
        self, _name: str, canonical_skill: bool, resolved: list[str]
    ) -> None:
        skill_body = _skill_experiment()
        prompt = _experiment(flag_key="scout-prompt")

        with patch(_FLAG_PATH, return_value="lean") as flag:
            resolution = resolve_scout_experiments(
                Mock(id=123, uuid="project-uuid"),
                skill_name=_SCOUT,
                canonical_skill=canonical_skill,
                experiments=(skill_body, prompt),
            )

        assert [call.args[0] for call in flag.call_args_list] == resolved
        assert [assignment.flag_key for assignment in resolution.assignments] == resolved

    def test_run_properties_carry_the_served_skill_digest_only_for_an_exposed_run(self) -> None:
        exposed = ScoutExperimentResolution(
            assignments=(ScoutExperimentAssignment(flag_key=_SKILL_FLAG, variant="lean", exposed=True),),
            served_skill_sha256="abc123",
        )
        outside_rollout = ScoutExperimentResolution(
            assignments=(ScoutExperimentAssignment(flag_key=_SKILL_FLAG, variant=CONTROL_VARIANT, exposed=False),),
            served_skill_sha256="abc123",
        )

        assert exposed.run_properties() == {
            f"$feature/{_SKILL_FLAG}": "lean",
            "experiments": {_SKILL_FLAG: "lean"},
            "served_skill_sha256": "abc123",
        }
        assert outside_rollout.run_properties() == {}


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

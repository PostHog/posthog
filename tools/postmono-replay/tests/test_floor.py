import json
from pathlib import Path
from typing import Any

import pytest

from floor import SafetyFloor

HERE = Path(__file__).parent
CASES = HERE.parent / "cases"
STAGES = ["draft", "ready", "recovery", "unnarrowed", "queue", "master", "forced"]
FULL_DJANGO = {"verdict": "run", "variants": {v: {"run": "full"} for v in ("core", "temporal", "poe", "compat")}}
CORE_CHANGE = ["M\tposthog/models/team.py"]
TRUSTED_SELECTOR = {"format": 1, "status": "ok", "reason": "", "sees_cascades": True, "subset": {"core": ["a.py"]}}


def plan(targets: dict[str, Any]) -> dict[str, Any]:
    return {"targets": targets, "admission": {"started": True, "uncertain": []}}


UNITS = json.loads((CASES / "model_file.json").read_text())["units"]
EVERYTHING = {**{unit: {"verdict": "run"} for unit in UNITS}, "django": FULL_DJANGO}
RUNS_NOTHING_UNTIL_MASTER = {stage: plan({}) for stage in ("draft", "ready", "recovery", "queue", "unnarrowed")}


def floor_violations(
    diff: list[str],
    plans: dict[str, Any],
    stages: list[str] = STAGES,
    skips: dict[str, str] | None = None,
    selector: dict[str, Any] | None = None,
) -> list[str]:
    case = json.loads((CASES / "model_file.json").read_text())
    case["diff"] = diff
    case["facts"]["skips"] = skips or {}
    case["evidence"]["selection.postmono.json"] = selector
    by_stage = {**{"*": plan(EVERYTHING)}, **plans}
    planned = {
        (stage, full_pass): by_stage.get(stage, by_stage["*"]) for stage in stages for full_pass in (False, True)
    }
    return SafetyFloor().check(case, planned)


@pytest.mark.parametrize(
    "diff,plans,options,expected",
    [
        (
            ["M\tproducts/llm_analytics/backend/models.py"],
            {"queue": plan({**EVERYTHING, "signals": {"verdict": "deferred", "later": ["ready"]}})},
            {},
            "queue full_pass=false: the full plan defers signals",
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {
                "ready": plan({**EVERYTHING, "posthog_ai": {"verdict": "deferred", "later": ["queue"]}}),
                "queue": plan({**EVERYTHING, "posthog_ai": {"verdict": "unaffected"}}),
            },
            {},
            "posthog_ai is deferred to 'queue', where it is unaffected",
        ),
        (
            ["M\tpostmono.toml"],
            {"queue": plan({"surveys": {"verdict": "run"}, "django": FULL_DJANGO})},
            {},
            "policy and evidence producers (postmono.toml): unit signals does not run",
        ),
        (
            ["M\ttools/postmono/postmono/planner.py"],
            {"ready": plan({"surveys": {"verdict": "run"}, "django": FULL_DJANGO})},
            {},
            "policy and evidence producers (tools/postmono/postmono/planner.py): unit signals does not run",
        ),
        (
            ["M\t.github/scripts/postmono_links.py"],
            {"ready": plan({"surveys": {"verdict": "run"}, "django": FULL_DJANGO})},
            {},
            "policy and evidence producers (.github/scripts/postmono_links.py): unit signals does not run",
        ),
        (
            ["M\t.github/scripts/schema_usage_scan.py"],
            {"ready": plan({"surveys": {"verdict": "run"}, "django": FULL_DJANGO})},
            {},
            "policy and evidence producers (.github/scripts/schema_usage_scan.py): unit signals does not run",
        ),
        (
            ["M\tposthog/templates/llms_txt.md"],
            {
                "ready": plan(
                    {
                        **EVERYTHING,
                        "django": {"verdict": "run", "variants": {"core": {"run": "subset", "files": []}}},
                    }
                )
            },
            {},
            "ready full_pass=false: llms.txt template (posthog/templates/llms_txt.md): django does not run",
        ),
        (
            ["M\tproducts/replay_vision/skills/exploring-replay-vision-observations/SKILL.md"],
            {
                "ready": plan(
                    {"replay_vision": {"verdict": "run"}, "tasks": {"verdict": "run"}, "skills": {"verdict": "run"}}
                )
            },
            {},
            "ready full_pass=true: the replay_vision skill signals seeds",
        ),
        (
            CORE_CHANGE,
            {"*": plan({**EVERYTHING, "surveys": {"verdict": "unaffected"}})},
            {"stages": [stage if stage != "queue" else "merge_queue" for stage in STAGES]},
            "the floor names stage 'queue', which no plan exists for",
        ),
        (
            CORE_CHANGE,
            {"queue": plan({**EVERYTHING, "django": {"verdict": "run", "variants": {}}})},
            {},
            "queue full_pass=false: core Python (posthog/models/team.py): django does not run in full",
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {"ready": plan({**EVERYTHING, "django": {"verdict": "deferred", "later": []}})},
            {},
            "django is deferred to no stage",
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {
                "ready": plan(
                    {**EVERYTHING, "django": {"verdict": "run", "variants": {"core": {"run": "deferred", "later": []}}}}
                ),
            },
            {},
            "django:core is deferred to no stage",
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {
                "ready": plan({**EVERYTHING, "django": {"verdict": "deferred", "later": ["recovery"]}}),
                "recovery": plan(
                    {
                        **EVERYTHING,
                        "django": {
                            "verdict": "run",
                            "variants": {"core": {"run": "subset", "files": ["a.py"], "rest_later": []}},
                        },
                    }
                ),
            },
            {},
            "django:core is deferred to 'recovery', which runs it as subset and defers nothing",
        ),
        (
            CORE_CHANGE,
            {"queue": plan({**EVERYTHING, "surveys": {"verdict": "skipped", "reason": "a planner bug"}})},
            {},
            "queue full_pass=false: core Python (posthog/models/team.py): unit surveys does not run",
        ),
        (
            ["A\tcommon/hogql_parser/new_module.py"],
            {"queue": plan({"django": FULL_DJANGO})},
            {},
            "admitted file common/hogql_parser/new_module.py, which no floor rule claims, does not run unit surveys",
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {
                "ready": plan({**EVERYTHING, "llm_analytics": {"verdict": "deferred", "later": ["recovery"]}}),
                "recovery": plan({**EVERYTHING, "llm_analytics": {"verdict": "skipped", "reason": "a planner bug"}}),
            },
            {},
            "llm_analytics is deferred to 'recovery', where it is skipped",
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {
                "ready": plan(
                    {
                        **EVERYTHING,
                        "django": {
                            "verdict": "run",
                            "variants": {**FULL_DJANGO["variants"], "poe": {"run": "deferred", "later": ["recovery"]}},
                        },
                    }
                ),
                "recovery": plan({**EVERYTHING, "django": {"verdict": "skipped", "reason": "a planner bug"}}),
            },
            {},
            "django:poe is deferred to 'recovery', where it is skipped",
        ),
        (
            ["M\tproducts/surveys/package.json"],
            {"*": plan({**EVERYTHING, "surveys": {"verdict": "unaffected"}})},
            {},
            "ready full_pass=false: product files (products/surveys/package.json): unit surveys does not run",
        ),
        (
            ["M\tproducts/surveys/mcp/tools.py"],
            {"*": plan({**EVERYTHING, "surveys": {"verdict": "unaffected"}})},
            {},
            "queue full_pass=false: product files (products/surveys/mcp/tools.py): unit surveys does not run",
        ),
        (
            [
                "D\tproducts/warehouse_sources/backend/billing.py",
                "D\tproducts/warehouse_sources/sources/healthie/source.py",
            ],
            {"queue": plan({"warehouse_sources": {"verdict": "run"}, "django": FULL_DJANGO})},
            {},
            "deleted product module (products/warehouse_sources/backend/billing.py): unit surveys does not run",
        ),
        (
            [
                "M\tproducts/actions/backend/logic/references.py",
                "D\tproducts/warehouse_sources/sources/healthie/source.py",
            ],
            {"queue": plan({"actions": {"verdict": "run"}, "django": FULL_DJANGO})},
            {},
            "deleted product module beside a backend change (products/warehouse_sources/sources/healthie/source.py): "
            "unit surveys does not run",
        ),
        (
            ["M\ttools/hogli/scripts/release_notes.py", "D\tproducts/warehouse_sources/sources/healthie/source.py"],
            {"queue": plan({})},
            {},
            "deleted product module beside a backend change (products/warehouse_sources/sources/healthie/source.py): "
            "unit surveys does not run",
        ),
        (
            ["M\tposthog/admin/owners.yaml", "D\tproducts/warehouse_sources/sources/healthie/source.py"],
            {"queue": plan({})},
            {},
            "deleted product module beside a backend change (products/warehouse_sources/sources/healthie/source.py): "
            "unit surveys does not run",
        ),
    ],
    ids=[
        "full-plan-defers",
        "deferral-lands-nowhere",
        "policy-change-runs-a-subset",
        "planner-change-runs-a-subset",
        "links-reader-change-runs-a-subset",
        "schema-scanner-change-runs-a-subset",
        "runtime-template-runs-an-empty-subset",
        "seeded-skill-skips-its-reader",
        "floor-stage-missing-from-the-plans",
        "suite-with-no-variants",
        "target-deferred-to-no-stage",
        "variant-deferred-to-no-stage-without-a-trusted-selector",
        "whole-suite-deferral-lands-as-a-subset",
        "skip-no-operator-listed",
        "admitted-file-no-floor-rule-claims",
        "deferral-lands-on-a-skip-no-operator-listed",
        "variant-deferral-lands-on-a-suite-skip-no-operator-listed",
        "product-file-outside-backend-skips-its-owner",
        "product-python-outside-backend-skips-its-owner",
        "deleted-admitted-module-beside-a-vendor-deletion-runs-a-subset",
        "vendor-deletion-beside-an-admitted-file-runs-a-subset",
        "vendor-deletion-beside-a-start-only-hogli-script-runs-nothing",
        "vendor-deletion-beside-a-start-only-owners-file-runs-nothing",
    ],
)
def test_floor_flags_plans_that_agreement_with_the_old_planner_would_not(
    diff: list[str], plans: dict[str, Any], options: dict[str, Any], expected: str
) -> None:
    violations = floor_violations(diff, plans, **options)
    assert any(expected in violation for violation in violations), violations


def test_floor_flags_a_unit_with_the_id_of_a_suite() -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    case["units"].append("django")
    plans = {(stage, full_pass): plan(EVERYTHING) for stage in STAGES for full_pass in (False, True)}

    assert "unit django has the id of a suite" in SafetyFloor().check(case, plans)


@pytest.mark.parametrize(
    "diff,plans,options",
    [
        (["M\tpostmono.toml"], {}, {}),
        (
            CORE_CHANGE,
            {"queue": plan({**EVERYTHING, "surveys": {"verdict": "skipped", "reason": "quarantined"}})},
            {"skips": {"surveys": "quarantined"}},
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {
                "ready": plan(
                    {
                        **EVERYTHING,
                        "django": {
                            "verdict": "run",
                            "variants": {
                                "core": {"run": "subset", "files": ["a.py"], "rest_later": []},
                                "temporal": {"run": "deferred", "later": []},
                            },
                        },
                    }
                ),
            },
            {"selector": TRUSTED_SELECTOR},
        ),
        (
            ["M\tproducts/surveys/backend/facade/api.py"],
            {
                "ready": plan({**EVERYTHING, "llm_analytics": {"verdict": "deferred", "later": ["recovery"]}}),
                "recovery": plan({**EVERYTHING, "llm_analytics": {"verdict": "skipped", "reason": "quarantined"}}),
            },
            {"skips": {"llm_analytics": "quarantined"}},
        ),
        (
            ["M\tproducts/surveys/frontend/Survey.tsx"],
            {
                stage: plan({**EVERYTHING, "surveys": {"verdict": "unaffected"}})
                for stage in ("ready", "recovery", "queue", "unnarrowed")
            },
            {},
        ),
        (["D\tproducts/warehouse_sources/sources/healthie/source.py"], RUNS_NOTHING_UNTIL_MASTER, {}),
        (["A\tproducts/warehouse_sources/sources/healthie/models.py"], RUNS_NOTHING_UNTIL_MASTER, {}),
        (["A\tee/frontend/build_helper.py"], RUNS_NOTHING_UNTIL_MASTER, {}),
        (
            [
                "M\ttools/hogli-commands/hogli_commands/agent_usage.py",
                "D\tproducts/warehouse_sources/sources/healthie/source.py",
            ],
            RUNS_NOTHING_UNTIL_MASTER,
            {},
        ),
        (
            ["M\ttools/hogli/AGENTS.md", "D\tproducts/warehouse_sources/sources/healthie/source.py"],
            RUNS_NOTHING_UNTIL_MASTER,
            {},
        ),
        (
            [
                "M\tproducts/data_warehouse/backend/hogql.py",
                "D\tproducts/warehouse_sources/sources/healthie/tests/conftest.py",
            ],
            {
                **RUNS_NOTHING_UNTIL_MASTER,
                **{
                    stage: plan({"data_warehouse": {"verdict": "run"}})
                    for stage in ("ready", "recovery", "queue", "unnarrowed")
                },
            },
            {},
        ),
        (["M\ttools/postmono/owners.yaml"], RUNS_NOTHING_UNTIL_MASTER, {}),
        (
            ["M\tproducts/data_warehouse/backend/models/test/test_table.py"],
            {
                **RUNS_NOTHING_UNTIL_MASTER,
                **{
                    stage: plan({"data_warehouse": {"verdict": "run"}})
                    for stage in ("ready", "recovery", "queue", "unnarrowed")
                },
            },
            {},
        ),
    ],
    ids=[
        "runs-everything",
        "operator-skip-in-the-facts",
        "trusted-selector-chose-no-file-for-a-variant",
        "deferral-lands-on-an-operator-skip",
        "product-file-the-backend-jobs-do-not-admit",
        "deleted-vendor-module-the-backend-jobs-do-not-admit",
        "vendor-model-the-backend-jobs-do-not-admit",
        "ee-frontend-python-the-backend-jobs-do-not-admit",
        "vendor-deletion-beside-a-hogli-command-that-starts-no-backend-job",
        "vendor-deletion-beside-hogli-markdown",
        "vendor-test-helper-deletion-beside-an-admitted-file-runs-its-owner",
        "postmono-owners-file-no-producer-reads",
        "test-inside-a-models-package-runs-its-owner",
    ],
)
def test_floor_accepts_plans_the_design_allows(diff: list[str], plans: dict[str, Any], options: dict[str, Any]) -> None:
    assert floor_violations(diff, plans, **options) == []

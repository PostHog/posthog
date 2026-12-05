import statistics
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from case_paths import UnsafeOutput
from oracle import Mutation
from simulate import (
    BaseTree,
    Companions,
    DiffSpec,
    FileStrata,
    MixedDiffs,
    RealisticDiffs,
    Shrinker,
    SimulationReport,
    SimulationRunner,
    StartRule,
    companion_kind,
    is_backend_product_python,
    unit_of,
)

FILES = [
    "posthog/api/team.py",
    "posthog/api/test/test_team.py",
    "posthog/settings/web.py",
    "pyproject.toml",
    *(f"products/alpha/backend/module_{index}.py" for index in range(200)),
    *(f"products/alpha/backend/test/test_module_{index}.py" for index in range(20)),
    *(f"products/alpha/backend/test/__snapshots__/test_module_{index}.ambr" for index in range(20)),
    "products/alpha/backend/facade/api.py",
    "products/beta/backend/logic.py",
    "products/beta/backend/test/test_logic.py",
    "products/alpha/README.md",
    "products/alpha/owners.yaml",
    "products/alpha/frontend/Alpha.tsx",
    "products/alpha/backend/prompts/system.md",
    "products/alpha/backend/migrations/0001_initial.py",
    "products/alpha/backend/test/fixtures/events.json",
    "products/alpha/skills/using-alpha/SKILL.md",
    "products/mobile/ios/App.swift",
    "products/warehouse_sources/sources/stripe/settings.py",
    "posthog/migrations/0001_initial.py",
    "frontend/src/App.tsx",
    "rust/capture/src/main.rs",
    "nodejs/src/index.ts",
    ".github/workflows/ci.yml",
    "package.json",
    "pnpm-lock.yaml",
    ".depot/actions/pnpm-install/action.yml",
    ".github/scripts/helper.js",
    "bin/start",
    "docker/clickhouse/config.xml",
    "tools/helper.py",
    "hogli.yaml",
    "products/alpha/mcp/tools.yaml",
    "common/fixtures/record_fixture.py",
    "products/signals/backend/emission/emitter.py",
    "products/signals/backend/emission/test_emitter.py",
    "products/signals/backend/test/test_api.py",
]
ANSWER = {
    "isolated": ["alpha"],
    "watched": {"alpha": ["products/alpha/backend/facade/api.py"], "beta": []},
    "imports": {"beta": ["alpha"], "alpha": ["beta"]},
}
# A policy in the shape of postmono.toml's [admit]: the `start_only` files start the plan and ask for nothing,
# and the `joins` and `joins_always` files outside admission count only once another file started it.
ADMIT = {
    "paths": [
        "posthog/**",
        "products/**/backend/**",
        "products/**/*.py",
        ".depot/actions/**",
        "hogli.yaml",
        "!**/*.md",
        "!products/warehouse_sources/sources/**",
    ],
    "start_only": [".depot/actions/**", "hogli.yaml"],
    "joins": [
        "products/*/**",
        "!products/*/**/frontend/**",
        "!products/*/**/test/**",
        "!**/*.md",
        "!products/mobile/**",
    ],
    "joins_always": ["common/**/*.py"],
}
STARTERS = {".depot/actions/pnpm-install/action.yml", "hogli.yaml"}
JOINERS = {
    "products/alpha/owners.yaml",
    "products/alpha/mcp/tools.yaml",
    "products/warehouse_sources/sources/stripe/settings.py",
}
ALWAYS_JOINERS = {"common/fixtures/record_fixture.py"}
TEAM = Mutation("modify", "posthog/api/team.py")
FACADE = Mutation("delete", "products/alpha/backend/facade/api.py")
SETTINGS = Mutation("modify", "posthog/settings/web.py")
PYPROJECT = Mutation("modify", "pyproject.toml")


def result_of(missing: list[str], floor: list[str]) -> dict[str, Any]:
    run = {"stage": "ready", "full_pass": False, "compared": True, "fallback": False, "missing": missing}
    return {"clean": not missing and not floor, "compared_runs": 1, "runs": [run], "floor": floor}


class FakeRunner:
    """Answers each diff from a rule over the set of mutations it holds."""

    def __init__(self, rule: Callable[[set[Mutation]], tuple[list[str], list[str]]]) -> None:
        self.rule = rule

    def build(self, spec: DiffSpec) -> dict[str, Any]:
        return {"id": spec.id, "source": {}, "mutations": list(spec.mutations)}

    def check(self, case: dict[str, Any]) -> dict[str, Any]:
        return result_of(*self.rule(set(case["mutations"])))


def culprit_alone(mutations: set[Mutation]) -> tuple[list[str], list[str]]:
    return (["alpha"], []) if FACADE in mutations else ([], [])


def interaction_or_other_failure(mutations: set[Mutation]) -> tuple[list[str], list[str]]:
    if {TEAM, FACADE} <= mutations:
        return ["alpha"], []
    if TEAM in mutations:
        return [], ["something else"]
    return [], []


@pytest.mark.parametrize(
    "rule,expected",
    [
        (culprit_alone, [FACADE]),
        (interaction_or_other_failure, [TEAM, FACADE]),
    ],
    ids=["keeps-only-the-failing-mutation", "does-not-drift-to-a-different-failure"],
)
def test_shrinking_keeps_the_original_failure(
    rule: Callable[[set[Mutation]], tuple[list[str], list[str]]], expected: list[Mutation]
) -> None:
    spec = DiffSpec("mix-1-4", (TEAM, FACADE, SETTINGS, PYPROJECT), seed=1, index=4)
    runner = FakeRunner(rule)
    case = runner.build(spec)
    shrunk = Shrinker(runner).shrink(spec, case, runner.check(case))  # type: ignore[arg-type]
    assert shrunk is not None
    assert shrunk["mutations"] == expected
    assert shrunk["id"] == "shrunk-mix-1-4"
    assert shrunk["source"]["shrunk_from"]["problems"] == ["ready/full_pass=false: MISSING alpha"]


def realistic(tree: BaseTree, seed: int) -> RealisticDiffs:
    return RealisticDiffs(tree, FileStrata(tree), seed, StartRule(ADMIT))


def strata(tree: BaseTree, seed: int) -> MixedDiffs:
    return MixedDiffs(tree, FileStrata(tree), seed)


@pytest.mark.parametrize("shape", [strata, realistic])
def test_a_seed_and_index_always_give_the_same_diff_and_large_units_do_not_dominate(
    shape: Callable[[BaseTree, int], MixedDiffs | RealisticDiffs],
) -> None:
    tree = BaseTree(FILES, ANSWER)
    first = shape(tree, 3)
    again = shape(tree, 3)
    specs = [first.spec(index) for index in range(300)]
    assert specs == [again.spec(index) for index in range(300)]
    assert (specs[4].seed, specs[4].index) == (3, 4)
    picked = [mutation.path for spec in specs for mutation in spec.mutations]
    alpha_modules = sum(path.startswith("products/alpha/backend/module_") for path in picked)
    assert alpha_modules < len(picked) / 2


def test_realistic_diffs_change_a_products_code_with_its_tests() -> None:
    tree = BaseTree(FILES, ANSWER)
    diffs = realistic(tree, 1)
    specs = [diffs.spec(index) for index in range(300)]

    def code_with_tests(spec: DiffSpec) -> bool:
        kinds: dict[str, set[str]] = {}
        for mutation in spec.mutations:
            unit = unit_of(mutation.path)
            if unit is not None:
                kinds.setdefault(unit, set()).add("test" if "/test/" in mutation.path else "code")
        return any(found == {"code", "test"} for found in kinds.values())

    assert statistics.median(len(spec.mutations) for spec in specs) >= 4
    assert any(len(spec.mutations) > 15 for spec in specs)
    assert sum(map(code_with_tests, specs)) > len(specs) / 2
    import_changes = [sum(m.kind in ("add_import", "drop_import") for m in spec.mutations) for spec in specs]
    assert max(import_changes) == 1
    assert sum(import_changes) < len(specs) / 4


def test_realistic_diffs_carry_the_files_that_decide_test_only_trust() -> None:
    tree = BaseTree(FILES, ANSWER)
    diffs = realistic(tree, 1)
    specs = [diffs.spec(index) for index in range(500)]

    def product_files_are_tests(spec: DiffSpec) -> bool:
        product = [m.path for m in spec.mutations if is_backend_product_python(m.path) or m.path.endswith(".ambr")]
        return bool(product) and all("/test/" in path for path in product)

    carried = {
        companion_kind(mutation.path)
        for spec in specs
        if any(is_backend_product_python(mutation.path) for mutation in spec.mutations)
        for mutation in spec.mutations
    }
    assert carried - {None} == {kind.name for kind in Companions.KINDS}
    tests_only = [spec for spec in specs if product_files_are_tests(spec)]
    assert len(tests_only) >= len(specs) * 0.03
    assert any(unit_of(m.path) is None for spec in tests_only for m in spec.mutations)

    strata = FileStrata(tree)
    core_strata_files = {file for name in RealisticDiffs.CORE_STRATA for file in strata.core.get(name, [])}

    def outside_files_beyond_core_strata(spec: DiffSpec) -> bool:
        outside = [m.path for m in spec.mutations if unit_of(m.path) is None]
        return bool(outside) and not core_strata_files.intersection(outside)

    snapshots_only = [spec for spec in tests_only if not any(is_backend_product_python(m.path) for m in spec.mutations)]
    assert len(snapshots_only) >= len(specs) * 0.01
    assert any(map(outside_files_beyond_core_strata, snapshots_only))
    assert any(
        unit_of(m.path) is not None and companion_kind(m.path) for spec in snapshots_only for m in spec.mutations
    )


def test_report_counts_every_diff_toward_its_template_oracle_errors_included() -> None:
    report = SimulationReport()
    report.add(DiffSpec("mix-1-0", (TEAM,), template="one_product"), result_of([], []))
    report.add(DiffSpec("mix-1-1", (FACADE,), template="one_product"), result_of(["alpha"], []))
    report.add(DiffSpec("mix-1-2", (SETTINGS,), template="product_tests"), result_of([], []))
    report.add_error(DiffSpec("mix-1-3", (PYPROJECT,), template="structural"), "RuntimeError: no tree")

    lines = report.lines()
    table = lines[lines.index("diffs by template:") + 1 :]
    assert [line.strip() for line in table[:4]] == [
        "2  one_product (1 clean, 1 failed, 0 oracle errors)",
        "1  product_tests (1 clean, 0 failed, 0 oracle errors)",
        "1  structural (0 clean, 0 failed, 1 oracle errors)",
        "4  total",
    ]


@pytest.mark.parametrize(
    "template,required,allowed",
    [
        ("start_only_join", JOINERS, JOINERS),
        ("start_only_join_always", ALWAYS_JOINERS, JOINERS | ALWAYS_JOINERS),
    ],
    ids=["joins", "joins-always"],
)
def test_realistic_diffs_start_the_plan_with_a_start_only_file_beside_joining_inputs(
    template: str, required: set[str], allowed: set[str]
) -> None:
    tree = BaseTree(FILES, ANSWER)
    diffs = realistic(tree, 1)
    specs = [diffs.spec(index) for index in range(1000)]
    shaped = [{m.path for m in spec.mutations} for spec in specs if spec.template == template]

    assert len(shaped) >= len(specs) * 0.01
    assert all(len(paths & STARTERS) == 1 and paths & required and paths - STARTERS <= allowed for paths in shaped)
    assert set().union(*shaped) == STARTERS | allowed


def test_realistic_diffs_draw_the_shapes_the_selector_answers_with_a_full_run() -> None:
    core = [f"posthog/api/module_{index}.py" for index in range(2000)]
    tree = BaseTree([*FILES, *core, "posthog/celery.py"], ANSWER)
    diffs = realistic(tree, 1)
    specs = [diffs.spec(index) for index in range(1000)]
    paths = [m.path for spec in specs for m in spec.mutations]
    many = [spec for spec in specs if spec.template == "many_files"]

    def changed_code(spec: DiffSpec) -> int:
        return sum(m.path.endswith(".py") and not m.path.rsplit("/", 1)[-1].startswith("test_") for m in spec.mutations)

    assert any(Mutation("modify", "posthog/settings/web.py", "append:import os") in spec.mutations for spec in specs)
    assert "posthog/celery.py" in paths
    assert len(many) >= len(specs) * 0.01
    assert all(changed_code(spec) > 50 for spec in many)


def test_realistic_diffs_name_product_tests_the_selector_runs_in_a_django_segment() -> None:
    tree = BaseTree(FILES, ANSWER)
    diffs = realistic(tree, 1)
    specs = [diffs.spec(index) for index in range(1000)]
    shaped = [spec for spec in specs if spec.template == "django_product_tests"]

    assert len(shaped) >= len(specs) * 0.01
    tests = {m.path for spec in shaped for m in spec.mutations if is_backend_product_python(m.path)}
    assert tests == {"products/signals/backend/emission/test_emitter.py"}


def test_a_failure_case_is_not_written_through_a_symlink(tmp_path: Path) -> None:
    failures = tmp_path / "failures"
    failures.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("the operator's file\n")
    (failures / "case.json").symlink_to(outside)
    runner = SimulationRunner(None, None, failures, tmp_path, shrink=False)

    with pytest.raises(UnsafeOutput, match="is a symlink"):
        runner.write_failure({"id": "case"})
    assert outside.read_text() == "the operator's file\n"

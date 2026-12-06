import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from oracle import (
    REPO_ROOT,
    UV_SHIM,
    CaseBuilder,
    ChangedFilters,
    LibImporters,
    Mutation,
    ScratchTree,
    SelectorRules,
    SelectorScenario,
    StageRun,
    WorkflowGuards,
)
from record import RecordError

MATRIX = [
    {"group": "a", "legs": [{"filters": "--filter=@posthog/products-feature-flags --filter=@posthog/products-demo"}]}
]
PACKAGE_DIRS = {"feature-flags": "feature_flags", "demo": "demo"}
SELECTED = {
    "mode": "selected",
    "core_files": "posthog/test/test_a.py",
    "poe_files": "posthog/test/test_a.py",
    "temporal_files": "",
    "compat_files": "",
    "run_poe": True,
}
PRODUCT_ONLY = ChangedFilters(backend=True, legacy=False, schema=False)
LEGACY = ChangedFilters(backend=True, legacy=True, schema=False)


@pytest.mark.parametrize(
    "stage,changed,result,compat,expected",
    [
        (
            "draft",
            LEGACY,
            {"matrix": MATRIX, "run_legacy": True, "selection": SELECTED},
            False,
            {"units": [], "suites": {"django": {"core": ["posthog/test/test_a.py"]}}},
        ),
        (
            "draft",
            PRODUCT_ONLY,
            {"matrix": MATRIX, "run_legacy": True, "selection": {"mode": ""}},
            False,
            {"units": []},
        ),
        (
            "queue",
            PRODUCT_ONLY,
            {"matrix": MATRIX, "run_legacy": True, "selection": {"mode": ""}},
            True,
            {
                "units": ["demo", "feature_flags"],
                "suites": {"django": {"core": "full", "temporal": "full", "compat": "full"}},
            },
        ),
        (
            "ready",
            PRODUCT_ONLY,
            {"matrix": MATRIX, "run_legacy": False, "selection": {"mode": ""}},
            False,
            {"units": ["demo", "feature_flags"]},
        ),
        (
            "master",
            ChangedFilters(True, True, True),
            {"matrix": MATRIX, "run_legacy": True, "selection": {"mode": ""}},
            False,
            {
                "units": ["demo", "feature_flags"],
                "suites": {"django": {"core": "full", "temporal": "full", "poe": "full"}},
            },
        ),
    ],
    ids=[
        "draft-runs-the-selected-subset-without-poe-or-products",
        "draft-with-no-selection-skips-django",
        "queue-draft-flag-still-runs-everything-it-discovered",
        "product-only-diff-without-legacy-skips-django",
        "master-adds-the-legacy-mode-leg",
    ],
)
def test_guards_start_the_jobs_ci_backend_starts(
    stage: str, changed: ChangedFilters, result: dict[str, Any], compat: bool, expected: dict[str, Any]
) -> None:
    guards = WorkflowGuards(StageRun.of(stage, False), changed, compat_versions=compat)
    assert guards.old_side(result, PACKAGE_DIRS) == expected


@pytest.mark.parametrize(
    "stage,filters,expected",
    [
        ("ready", {"product_prompts_read_at_runtime": True}, ChangedFilters(True, False, False)),
        ("ready", {"core_markdown_read_at_runtime": True}, ChangedFilters(True, True, False)),
        ("forced", {}, ChangedFilters(True, True, False)),
        ("master", {}, ChangedFilters(True, True, True)),
    ],
    ids=["runtime-prompt-starts-backend", "llms-txt-is-legacy", "force-label-is-legacy", "cron-defaults-to-true"],
)
def test_changes_outputs_follow_the_workflow(stage: str, filters: dict[str, bool], expected: ChangedFilters) -> None:
    names = ("backend", "legacy", "schema", "product_skills_read_at_runtime", "product_prompts_read_at_runtime")
    complete = dict.fromkeys((*names, "core_markdown_read_at_runtime"), False) | filters
    assert ChangedFilters.of(StageRun.of(stage, False), complete) == expected


SCHEMA = {"definitions": {"Kept": {"type": "string"}, "Used": {"type": "object"}}}
QUARANTINE = {"version": 1, "entries": []}
MODULE = "import os\nfrom products.beta.backend import logic\nfrom products.beta.backend.models import Thing\n"


def git(directory: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=directory, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def scratch(tmp_path: Path) -> ScratchTree:
    tree = ScratchTree(tmp_path, "")
    tree.path.mkdir()
    files = {
        "frontend/src/queries/schema.json": json.dumps(SCHEMA, indent=4) + "\n",
        ".test_quarantine.json": json.dumps(QUARANTINE, indent=4) + "\n",
        "products/alpha/backend/logic.py": MODULE,
        "products/alpha/AGENTS.md": "# Alpha\n",
    }
    for path, text in files.items():
        (tree.path / path).parent.mkdir(parents=True, exist_ok=True)
        (tree.path / path).write_text(text)
    (tree.path / "products/alpha/CLAUDE.md").symlink_to("AGENTS.md")
    git(tree.path, "init", "--quiet")
    git(tree.path, "add", "--all")
    git(
        tree.path,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "base",
    )
    tree.base = git(tree.path, "rev-parse", "HEAD").strip()
    return tree


def test_scratch_tree_refuses_to_reuse_a_directory_inside_another_repo(scratch: ScratchTree, tmp_path: Path) -> None:
    (scratch.path / "products/alpha/backend/logic.py").write_text("an edit of the enclosing repo\n")
    (scratch.path / "products/alpha/keep.py").write_text("an untracked file of the enclosing repo\n")
    (scratch.path / "nested" / "wt").mkdir(parents=True)
    tree = ScratchTree(scratch.path / "nested", scratch.base)

    with pytest.raises(RecordError, match="is not a worktree this tool added to"):
        tree.ensure()
    assert (scratch.path / "products/alpha/backend/logic.py").read_text() == "an edit of the enclosing repo\n"
    assert (scratch.path / "products/alpha/keep.py").exists()


def test_case_builder_refuses_an_unreviewed_base_before_any_checkout(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    commit = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "commit", "-qm"]
    git(upstream, "init", "--quiet", "-b", "master")
    git(upstream, *commit, "master", "--allow-empty")
    git(upstream, "checkout", "--quiet", "-b", "pr")
    git(upstream, *commit, "pr", "--allow-empty")
    unreviewed = git(upstream, "rev-parse", "HEAD").strip()

    with pytest.raises(RecordError, match=f"revision {unreviewed} is not on the first-parent line"):
        CaseBuilder(tmp_path / "work", unreviewed, ["ready"], [], repo_root=upstream, upstream_url=str(upstream))
    assert not (tmp_path / "work" / "wt").exists()


def test_tracked_files_leave_out_symlinks(scratch: ScratchTree) -> None:
    assert "products/alpha/CLAUDE.md" not in scratch.tracked()
    assert "products/alpha/AGENTS.md" in scratch.tracked()


@pytest.mark.parametrize(
    "mutation,path,expected",
    [
        (
            Mutation("drop_import", "products/alpha/backend/logic.py", "products.beta.backend"),
            "products/alpha/backend/logic.py",
            "import os\n\nfrom products.beta.backend.models import Thing\n",
        ),
        (
            Mutation("modify", "frontend/src/queries/schema.json", "change:Used"),
            "frontend/src/queries/schema.json",
            {
                "Kept": {"type": "string"},
                "Used": {"type": "object", "description": "Changed by the postmono simulation."},
            },
        ),
        (
            Mutation("modify", "frontend/src/queries/schema.json", "rename:Used"),
            "frontend/src/queries/schema.json",
            {"Kept": {"type": "string"}, "UsedRenamed": {"type": "object"}},
        ),
        (
            Mutation("modify", ".test_quarantine.json", "add:skip:product:alpha"),
            ".test_quarantine.json",
            ["product:alpha", "skip"],
        ),
        (
            Mutation("modify", "products/alpha/backend/logic.py", "append:import sys"),
            "products/alpha/backend/logic.py",
            f"{MODULE}\nimport sys\n",
        ),
    ],
    ids=[
        "drop-import-of-one-module",
        "schema-definition-changed",
        "schema-definition-renamed",
        "quarantine-entry",
        "line-appended",
    ],
)
def test_changes_reach_what_the_file_says(scratch: ScratchTree, mutation: Mutation, path: str, expected: Any) -> None:
    head = scratch.apply([mutation])
    text = git(scratch.path, "show", f"{head}:{path}")
    if path.endswith("schema.json"):
        assert json.loads(text)["definitions"] == expected
    elif path.endswith("quarantine.json"):
        entry = json.loads(text)["entries"][0]
        assert [entry["id"], entry["mode"]] == expected
    else:
        assert text == expected


@pytest.mark.parametrize(
    "mutation",
    [
        Mutation("drop_import", "products/alpha/backend/logic.py", "products.gamma"),
        Mutation("modify", "products/alpha/CLAUDE.md"),
    ],
    ids=["missing-import", "symlink"],
)
def test_a_change_that_would_not_show_in_the_diff_is_refused(scratch: ScratchTree, mutation: Mutation) -> None:
    with pytest.raises(ValueError):
        scratch.apply([mutation])


def test_the_same_tree_gives_the_same_head(scratch: ScratchTree, monkeypatch: pytest.MonkeyPatch) -> None:
    mutation = Mutation("modify", "products/alpha/backend/logic.py")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-01T00:00:00Z")
    first = scratch.apply([mutation])
    scratch.restore(first)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2021-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "someone else")
    assert scratch.apply([mutation]) == first


@pytest.fixture
def selector_rules(tmp_path: Path) -> SelectorRules:
    files = {
        SelectorRules.MODULE: "",
        "products/signals/backend/emission/tests/test_emitter.py": "",
        "products/alpha/backend/test/test_api.py": "",
        "ee/clickhouse/test/test_queries.py": "",
        "posthog/api/test/test_batch_exports.py": "from temporalio.client import Client\n",
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    shutil.copy(REPO_ROOT / SelectorRules.MODULE, tmp_path / SelectorRules.MODULE)
    return SelectorRules(tmp_path)


ALPHA_IMPORTERS = {"products/alpha/backend/logic.py": ["products/beta/backend/api.py", "posthog/urls.py"]}


@pytest.mark.parametrize(
    "scenario,changed,segments,products,full_run",
    [
        (
            "ok",
            ["products/signals/backend/emission/tests/test_emitter.py"],
            {"temporal": ["products/signals/backend/emission/tests/test_emitter.py"]},
            ["signals"],
            [],
        ),
        ("ok", ["products/alpha/backend/test/__snapshots__/test_api.ambr"], {}, ["alpha"], []),
        (
            "ok",
            ["ee/clickhouse/test/__snapshots__/test_queries.ambr"],
            {"core": ["ee/clickhouse/test/test_queries.py"], "poe": ["ee/clickhouse/test/test_queries.py"]},
            [],
            [],
        ),
        (
            "ok",
            ["products/signals/backend/emission/tests/test_emitter.py", "uv.lock"],
            {"temporal": ["products/signals/backend/emission/tests/test_emitter.py"]},
            ["signals"],
            ["uv.lock"],
        ),
        (
            "ok",
            ["products/conftest.py", "products/signals/backend/emission/tests/test_emitter.py"],
            {"temporal": ["products/signals/backend/emission/tests/test_emitter.py"]},
            ["signals"],
            ["products/conftest.py"],
        ),
        ("ok", ["posthog/temporal/schedules.yaml"], {"core": ["posthog/api/test/test_batch_exports.py"]}, [], []),
        ("ok", ["products/alpha/backend/logic.py"], {}, ["alpha"], []),
        ("ok_importers", ["products/alpha/backend/logic.py"], {}, ["alpha", "beta"], []),
    ],
    ids=[
        "product-test-in-temporal-segment",
        "product-snapshot-names-its-test",
        "core-snapshot-names-its-test",
        "full-run-pattern-beside-a-test",
        "conftest-above-the-temporal-leg-beside-a-test",
        "non-python-temporal-file-names-the-tests-that-use-temporal",
        "ok-names-only-the-changed-product",
        "ok-importers-names-the-importing-products",
    ],
)
def test_ok_selection_answers_as_the_real_selector_does(
    selector_rules: SelectorRules,
    scenario: str,
    changed: list[str],
    segments: dict[str, list[str]],
    products: list[str],
    full_run: list[str],
) -> None:
    selection = SelectorScenario(scenario).selection(changed, selector_rules, None, ALPHA_IMPORTERS)
    combined = selection["combined"]
    assert {name: files for name, files in combined["segments"].items() if files} == segments
    assert combined["products"] == products
    assert [reason.split(" ", 1)[0] for reason in selection["ast"]["full_run_reasons"]] == full_run


# Turbo's two answers for a tree with one lib package and three products, which the turbo shim prints by subcommand.
TURBO_TASKS = {
    "tasks": [
        {"package": "@posthog/libx", "directory": "packages/libx", "command": "pytest tests"},
        *(
            {"package": f"@posthog/products-{name}", "directory": f"products/{name}", "command": "pytest backend/"}
            for name in ("alpha", "beta", "gamma")
        ),
    ]
}
TURBO_AFFECTED = {
    "data": {"affectedTasks": {"items": [{"name": "backend:test", "package": {"name": "@posthog/libx"}}]}}
}
FAKE_TURBO = """#!/bin/bash
if [[ "$1" == "run" ]]; then cat "$(dirname "$0")/tasks.json"; else cat "$(dirname "$0")/affected.json"; fi
"""


def lib_tree(tmp_path: Path, core_imports: bool) -> tuple[Path, str]:
    tree = tmp_path / "tree"
    files = {
        "packages/libx/package.json": json.dumps({"name": "@posthog/libx", "pythonImportName": "libx"}),
        "packages/libx/libx/__init__.py": "",
        "products/alpha/backend/logic.py": "import libx\n",
        "products/beta/backend/logic.py": "from products.alpha.backend import logic\n",
        "products/gamma/backend/logic.py": "import os\n",
        "posthog/ownership.py": "from libx import resolve\n" if core_imports else "import os\n",
    }
    for path, text in files.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text)
    for script in ("turbo-discover.js", "schema-impact.js", "hoglint-evidence.js"):
        (tree / ".github/scripts").mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / ".github/scripts" / script, tree / ".github/scripts" / script)
    git(tree, "init", "--quiet")
    git(tree, "add", "--all")
    git(tree, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "commit", "-qm", "b")
    return tree, git(tree, "rev-parse", "HEAD").strip()


def hoglint_answer(directory: Path, isolated: set[str]) -> Path:
    directory.mkdir()
    groups = {name: {"passes": name in isolated, "watched": {}, "closure": []} for name in ("alpha", "beta", "gamma")}
    graph = {"alpha": [], "beta": ["alpha"], "gamma": []}
    answer = {"format": 2, "complete": True, "groups": groups, "graph": graph}
    (directory / "watched.json").write_text(json.dumps(answer))
    return directory


@pytest.mark.parametrize(
    "changed,isolated,core_imports,expected",
    [
        (["packages/libx/libx/__init__.py"], {"alpha", "beta", "gamma"}, False, ["alpha", "beta"]),
        (["packages/libx/libx/__init__.py"], {"alpha", "gamma"}, False, ["alpha", "beta", "django"]),
        (["packages/libx/libx/__init__.py"], {"alpha", "beta", "gamma"}, True, ["alpha", "beta", "django"]),
        (["products/gamma/backend/logic.py"], {"alpha", "beta", "gamma"}, True, None),
    ],
    ids=[
        "importer-and-its-dependent",
        "non-isolated-dependent-runs-django",
        "core-importer-runs-django",
        "no-lib-file-changed-writes-nothing",
    ],
)
def test_lib_importers_reach_what_turbo_discover_cascades_to(
    tmp_path: Path, changed: list[str], isolated: set[str], core_imports: bool, expected: list[str] | None
) -> None:
    tree, head = lib_tree(tmp_path, core_imports)
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "tasks.json").write_text(json.dumps(TURBO_TASKS))
    (shims / "affected.json").write_text(json.dumps(TURBO_AFFECTED))
    for name, text in (("turbo", FAKE_TURBO), ("uv", UV_SHIM)):
        (shims / name).write_text(text)
        (shims / name).chmod(0o755)
    hoglint = hoglint_answer(tmp_path / "hoglint", isolated)

    evidence = LibImporters(tree, shims, tmp_path).evidence(head, head, hoglint, changed, lambda name: name)

    if expected is None:
        assert evidence is None
    else:
        assert evidence == {"format": 1, "complete": True, "targets": expected}
